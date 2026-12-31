"""Service-bound E2E, replay, probe, and negative tests for PERSONA-TOOL-P2-C-20261201."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import pytest
import uvicorn

from services.research.experiment_orchestrator.authority import (
    ResearchAuthorityError,
    ResearchAuthorityHttpClient,
)
from services.research.experiment_orchestrator.persona_research_workflow import (
    DEFERRED_RESEARCH_WORKERS,
    QUANTLIB_ACTIVATION_PROOF_REF,
    STUB_RESEARCH_WORKERS,
    PersonaResearchWorkflowError,
    check_worker_activation_policy,
    probe_p2c_research_workflow,
    run_exploratory_hypothesis_workflow,
    run_formal_experiment_workflow,
    run_governed_quantlib_analytics,
    verify_formal_experiment_replay,
)
from services.research.strategy_spec.models import (
    ApprovedStrategySpecVerificationError,
    StrategySpec,
    strategy_spec_checksum,
    verify_approved_immutable_strategy_spec,
)
from services.source_ingestion.strategy_seed_builder import (
    StrategySpecSeedError,
    build_exploratory_research_seed,
)
from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_MAIN_PATH = REPO_ROOT / "services" / "research" / "main.py"
VECTORBT_WORKER_PATH = REPO_ROOT / "services" / "research" / "vectorbt" / "worker.py"
WORKFLOW_CLI_PATH = REPO_ROOT / "services" / "research" / "experiment_orchestrator" / "persona_research_workflow.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _governed_tw_dataset(
    *,
    dataset_id: str = "dataset:twse-governed-daily-2026q4",
    strategy_id: str = "strat-tw-momentum-p2c",
    source_dataset_refs: tuple[str, ...] = ("daily_bars:twse:2330,2317",),
    num_bars: int = 80,
) -> dict:
    start = date(2025, 1, 2)
    records = []
    for inst, base, step_up, step_down in (
        ("2330.TWSE", 950.0, 0.008, -0.005),
        ("2317.TWSE", 180.0, 0.006, -0.004),
    ):
        price = base
        for i in range(num_bars):
            if i > 0:
                cycle = step_up if (i % 7) in (1, 2, 3, 4) else step_down
                price = round(max(10.0, price * (1.0 + cycle)), 4)
            records.append(
                {
                    "instrument": inst,
                    "date": (start + timedelta(days=i)).isoformat(),
                    "open": round(price * 0.998, 4),
                    "high": round(price * 1.005, 4),
                    "low": round(price * 0.994, 4),
                    "close": price,
                    "volume": 3_000_000 + (i % 15) * 25_000,
                }
            )
    return {
        "dataset_id": dataset_id,
        "strategy_id": strategy_id,
        "source_dataset_refs": list(source_dataset_refs),
        "data_frequency": "daily",
        "records": records,
    }


def _strategy_spec_dict(
    *,
    lifecycle_state: str = "approved",
    tenant_id: str = "tenant-alpha",
    approval_decision_id: str = "dec-spec-approve-001",
    asset_classes: list[str] | None = None,
    venues: list[str] | None = None,
    symbols: list[str] | None = None,
) -> dict:
    return {
        "spec_version": "1.0",
        "strategy_id": "strat-tw-momentum-p2c",
        "title": "Taiwan Large-Cap Momentum StrategySpec",
        "hypothesis": "Governed TWSE large-cap momentum persists net of statutory Taiwan fill costs.",
        "objective": "Validate net-of-cost OOS Sharpe on governed TWSE daily bars.",
        "lifecycle_state": lifecycle_state,
        "market_scope": {
            "symbols": symbols or ["2330.TW", "2317.TW"],
            "asset_classes": asset_classes or ["equity"],
            "venues": venues or ["TWSE"],
            "frequency": "1d",
        },
        "data_dependencies": [
            {"ref": "daily_bars:twse:2330,2317", "kind": "dataset"},
        ],
        "execution_profile": {
            "signal_schema_version": "research-signal-v1",
            "quantity_type": "SHARES",
            "rebalance_cadence": "daily",
            "execution_mode_hint": "research",
        },
        "evaluation_plan": {
            "metrics": ["sharpe_ratio", "total_return", "max_drawdown"],
            "candidate_gate": "seed-review-gate",
            "paper_gate": "paper-admission-gate",
            "live_gate": "live-risk-gate",
        },
        "governance": {
            "approval_required": True,
            "policy_id": "research-experiment-authority-v1",
            "risk_profile": "research_only",
        },
        "provenance": {
            "source_kind": "workflow",
            "created_at": "2026-12-01T00:00:00Z",
            "source_refs": ["seed:seed-tw-momentum-001"],
            "created_by": "persona-alpha",
        },
        "metadata": {
            "tenant_id": tenant_id,
            "strategy_spec_id": "reg-strategy-spec-tw-momentum-p2c",
            "approval_decision_id": approval_decision_id,
        },
    }


def _start_real_research_server(tmp_path: Path):
    port = _free_port()
    env = {
        "RESEARCH_ORCHESTRATOR_DATA_DIR": str(tmp_path / "research-orch"),
        "RESEARCH_ORCHESTRATOR_MAX_ACTIVE_RUNS": "8",
        "RESEARCH_ORCHESTRATOR_ENABLE_PRODUCTION_ADAPTERS": "false",
        "PANTHEON_OFFLINE_GATE_ENABLED": "false",
    }
    mod_name = f"p2c_research_main_{port}"
    research_dir = str(REPO_ROOT / "services" / "research")
    with mock.patch.dict(os.environ, env):
        sys.modules.pop("store", None)
        sys.path.insert(0, research_dir)
        try:
            spec = importlib.util.spec_from_file_location(mod_name, RESEARCH_MAIN_PATH)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop("store", None)
            try:
                sys.path.remove(research_dir)
            except ValueError:
                pass

    config = uvicorn.Config(module.app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    import urllib.request

    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=3.0)
        raise RuntimeError("research-orchestrator uvicorn failed to start")
    return module, server, thread, base_url


# --- Pure-Python CI-safe contract & security tests ---


def test_strategy_spec_approval_verifier_enforces_immutability_scope_and_approval() -> None:
    approved = _strategy_spec_dict(lifecycle_state="approved")
    digest = strategy_spec_checksum(approved)
    assert digest.startswith("sha256:")

    proof = verify_approved_immutable_strategy_spec(
        approved,
        expected_checksum=digest,
        approval_decision_id="dec-spec-approve-001",
        approver="Human/Ops",
        approved_at="2026-12-01T08:00:00Z",
        expected_tenant_id="tenant-alpha",
        allowed_asset_classes=("equity", "etf"),
        allowed_venues=("TWSE", "TPEX"),
        allowed_symbols=("2330.TWSE", "2317.TWSE"),
    )
    assert proof.checksum == digest
    assert proof.strategy_spec_id == "reg-strategy-spec-tw-momentum-p2c"

    # Unapproved lifecycle states must fail closed.
    for bad_state in ("draft", "candidate", "review", "rejected", "archived", "superseded"):
        bad = _strategy_spec_dict(lifecycle_state=bad_state)
        with pytest.raises(ApprovedStrategySpecVerificationError) as exc_info:
            verify_approved_immutable_strategy_spec(
                bad,
                expected_checksum=strategy_spec_checksum(bad),
                approval_decision_id="dec-spec-approve-001",
                approver="Human/Ops",
                approved_at="2026-12-01T08:00:00Z",
            )
        assert exc_info.value.reason == "strategy_spec_not_approved"

    # Tampered immutable spec must fail checksum check.
    tampered = copy.deepcopy(approved)
    tampered["hypothesis"] = "Tampered hypothesis after approval"
    with pytest.raises(ApprovedStrategySpecVerificationError) as exc_info:
        verify_approved_immutable_strategy_spec(
            tampered,
            expected_checksum=digest,
            approval_decision_id="dec-spec-approve-001",
            approver="Human/Ops",
            approved_at="2026-12-01T08:00:00Z",
        )
    assert exc_info.value.reason == "strategy_spec_checksum_mismatch"

    # Wrong tenant, wrong asset class, and wrong venue must fail closed.
    with pytest.raises(ApprovedStrategySpecVerificationError) as exc_info:
        verify_approved_immutable_strategy_spec(
            approved,
            expected_checksum=digest,
            approval_decision_id="dec-spec-approve-001",
            approver="Human/Ops",
            approved_at="2026-12-01T08:00:00Z",
            expected_tenant_id="tenant-beta",
        )
    assert exc_info.value.reason == "strategy_spec_tenant_mismatch"

    crypto_spec = _strategy_spec_dict(asset_classes=["crypto"], venues=["BINANCE"])
    with pytest.raises(ApprovedStrategySpecVerificationError) as exc_info:
        verify_approved_immutable_strategy_spec(
            crypto_spec,
            expected_checksum=strategy_spec_checksum(crypto_spec),
            approval_decision_id="dec-spec-approve-001",
            approver="Human/Ops",
            approved_at="2026-12-01T08:00:00Z",
            allowed_asset_classes=("equity", "etf"),
        )
    assert exc_info.value.reason == "asset_scope_denied"


def test_worker_activation_policy_keeps_unactivated_deferred_and_blocks_stubs() -> None:
    for deferred in sorted(DEFERRED_RESEARCH_WORKERS):
        with pytest.raises(PersonaResearchWorkflowError) as exc_info:
            check_worker_activation_policy(deferred)
        assert exc_info.value.reason == "activation_deferred"
        assert exc_info.value.status_code == 403

    for stub in sorted(STUB_RESEARCH_WORKERS):
        with pytest.raises(PersonaResearchWorkflowError) as exc_info:
            check_worker_activation_policy(stub)
        assert exc_info.value.reason == "stub_worker_forbidden"
        assert exc_info.value.status_code == 403

    assert check_worker_activation_policy("vectorbt") == "vectorbt"
    assert check_worker_activation_policy("statsmodels") == "statsmodels"
    assert check_worker_activation_policy("quantlib") == "quantlib"


def test_exploratory_seed_builder_refuses_stub_and_sample_evidence() -> None:
    valid_bt = {
        "backtest_run_id": "vbt-real-abc123",
        "real_backend": True,
        "stub": False,
        "backend": "vectorbt_portfolio",
        "result_digest": "sha256:" + "a" * 64,
        "dataset_id": "dataset:twse-governed-daily-2026q4",
        "source_dataset_refs": ["daily_bars:twse:2330,2317"],
        "snapshot_id": "gmd-twse-20261201-01",
        "dataset_manifest_digest": "sha256:" + "b" * 64,
    }
    bundle, seed = build_exploratory_research_seed(
        hypothesis="TWSE momentum persists net of costs.",
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        backtest_evidence=valid_bt,
    )
    assert seed.status.value == "draft"
    assert seed.metadata["research_mode"] == "exploratory"
    assert seed.metadata["formal_experiment_allowed"] is False
    assert seed.metadata["review_inbox_target"] == "strategy_seed_review_inbox"
    assert "seed_review_inbox" in seed.lineage["promotion_requires"]
    assert bundle.evidence_bundle_id == seed.evidence_bundle_id

    # Stub evidence refused.
    stub_bt = {**valid_bt, "real_backend": False, "stub": True}
    with pytest.raises(StrategySpecSeedError, match="stub_evidence_forbidden"):
        build_exploratory_research_seed(
            hypothesis="Stub hypothesis",
            tenant_id="tenant-alpha",
            persona_id="persona-alpha",
            backtest_evidence=stub_bt,
        )

    # Sample dataset refused.
    sample_bt = {**valid_bt, "dataset_id": "dataset:strategy_dataset_sample"}
    with pytest.raises(StrategySpecSeedError, match="sample_dataset_forbidden"):
        build_exploratory_research_seed(
            hypothesis="Sample hypothesis",
            tenant_id="tenant-alpha",
            persona_id="persona-alpha",
            backtest_evidence=sample_bt,
        )


# --- Real vectorbt + real research-orchestrator HTTP service integration tests ---


def test_cold_start_setting_is_local_to_research_http_command() -> None:
    # The replication and gateway workers share the image but override CMD.
    lines = (REPO_ROOT / "services/research/Dockerfile").read_text().splitlines()
    cmd = json.loads(next(line[4:] for line in lines if line.startswith("CMD ")))
    assert cmd[:2] == ["sh", "-c"]
    launcher = "/opt/research-http/uvicorn"
    assert cmd[2].startswith(f"exec {launcher} main:app --app-dir services/research ")
    start = lines.index(f"COPY --chmod=755 <<'SH' {launcher}")
    assert lines[start + 1:start + 5] == [
        "#!/bin/sh", "export NUMBA_DISABLE_JIT=1", 'exec uvicorn "$@"', "SH",
    ]
    assert not any("NUMBA_DISABLE_JIT" in line for line in lines[:start] + lines[start + 5:])


def test_vectorbt_worker_strict_mode_refuses_sample_stub_and_reproduces_real_backtest(tmp_path: Path) -> None:
    pytest.importorskip("vectorbt")
    dataset = _governed_tw_dataset()
    dataset["snapshot_id"] = "gmd-twse-20261201-strict"
    dataset["dataset_manifest_digest"] = "sha256:" + "1" * 64
    ds_file = tmp_path / "governed_tw_daily.json"
    ds_file.write_text(json.dumps(dataset), encoding="utf-8")

    # 1. Missing dataset path -> refused (never falls back to sample dataset).
    env_no_path = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(REPO_ROOT)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
        ),
        "VECTORBT_STRICT_GOVERNED_INPUT": "1",
        "PANTHEON_VECTORBT_BACKEND": "real",
    }
    env_no_path.pop("VECTORBT_DATASET_PATH", None)
    r_missing = subprocess.run(
        [sys.executable, str(VECTORBT_WORKER_PATH)],
        env=env_no_path,
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert r_missing.returncode == 2
    assert "sample_dataset_forbidden" in r_missing.stderr

    # 2. Sample dataset path -> refused.
    r_sample = subprocess.run(
        [sys.executable, str(VECTORBT_WORKER_PATH)],
        env={
            **env_no_path,
            "VECTORBT_DATASET_PATH": str(REPO_ROOT / "services/research/vectorbt/examples/strategy_dataset_sample.json"),
        },
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert r_sample.returncode == 2
    assert "sample_dataset_forbidden" in r_sample.stderr

    # 3. Stub backend -> refused.
    r_stub = subprocess.run(
        [sys.executable, str(VECTORBT_WORKER_PATH)],
        env={
            **env_no_path,
            "VECTORBT_DATASET_PATH": str(ds_file),
            "PANTHEON_VECTORBT_BACKEND": "stub",
        },
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert r_stub.returncode == 2
    assert "stub_worker_forbidden" in r_stub.stderr

    # 4. Reproduce the HTTP process settings in two cold interpreters.
    # Short windows force actual buys and sells on the weekly price cycle.
    run_env = {
        **env_no_path,
        "VECTORBT_DATASET_PATH": str(ds_file),
        "PANTHEON_VECTORBT_BACKEND": "real",
        "NUMBA_DISABLE_JIT": "1",
        "VECTORBT_SEED": "7",
        "VECTORBT_SHORT_WINDOW": "2",
        "VECTORBT_LONG_WINDOW": "5",
    }
    r1, r2 = [
        subprocess.run(
            [sys.executable, str(VECTORBT_WORKER_PATH)],
            env=run_env, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=45,
        )
        for _ in range(2)
    ]
    assert r1.returncode == 0, r1.stderr
    assert r2.returncode == 0, r2.stderr
    out1 = json.loads(r1.stdout)
    out2 = json.loads(r2.stdout)
    assert out1["real_backend"] is True and out1["stub"] is False
    assert out1["backend"] == "vectorbt_portfolio"
    assert out1["artifact_state"] == "draft" and out1["deployment_stage"] == "none"
    assert out1["governance"]["direct_live_influence"] is False
    assert out1["result_digest"] == out2["result_digest"]
    assert out1["input_digest"] == out2["input_digest"]
    assert out2["dataset_manifest_digest"] == dataset["dataset_manifest_digest"]
    assert out2["protocol"]["fill_rule"] == "next_open"
    # Reference from the JIT-enabled vectorbt 1.1.1 run on the same bars.
    metrics = out2["full"]["aggregate_metrics"]
    assert metrics["total_round_trips"] == 20
    assert metrics["total_commission_paid"] == pytest.approx(5475.647545, abs=1e-6)
    assert metrics["total_transaction_tax_paid"] == pytest.approx(5756.599395, abs=1e-6)
    assert out1["backtest_run_id"] != out2["backtest_run_id"]


_OWNER_DIGEST = "sha256:" + "c" * 64


def _owner_ok(_snapshot_id: str):
    """Stub Source owner: confirms the manifest digest used by these tests."""
    return _OWNER_DIGEST


def _registry_for(spec: dict, *, state: str = "approved", tenant_id: str = "tenant-alpha"):
    """Stub canonical StrategySpec registry entry (the only source of approval)."""
    spec_id = spec["metadata"]["strategy_spec_id"]

    def fetch(strategy_spec_id: str):
        assert strategy_spec_id == spec_id
        return {
            "registry_id": spec_id,
            "artifact_type": "strategy_spec",
            "artifact_state": state,
            "strategy_id": spec["strategy_id"],
            "version": spec["spec_version"],
            "checksum": strategy_spec_checksum(spec),
            "approval_decision_id": "dec-spec-approve-001",
            "approver": "Human/Ops",
            "approved_at": "2026-12-01T08:00:00Z",
            "metadata": {"tenant_id": tenant_id, "strategy_spec": spec},
        }

    return fetch


def test_p2c_exploratory_seed_review_vs_formal_experiment_authority_http_replay_and_probe(tmp_path: Path) -> None:
    pytest.importorskip("vectorbt")
    module, server, thread, base_url = _start_real_research_server(tmp_path)
    try:
        authority = ResearchAuthorityHttpClient(
            base_url,
            actor_id="persona:persona-alpha",
            auth_token="persona-alpha-test:service",
            tenant_id="tenant-alpha",
        )
        as_of_ok = "2026-12-03T00:00:00Z"
        seed_store = StrategySpecSeedStore(path=tmp_path / "seeds.jsonl")
        dataset = _governed_tw_dataset()

        with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
            # --- P2C-04: Exploratory hypothesis -> Seed Review only, zero formal Experiment ---
            exp_res = run_exploratory_hypothesis_workflow(
                hypothesis="TWSE 2330/2317 short-horizon momentum beats costs out-of-sample.",
                tenant_id="tenant-alpha",
                persona_id="persona-alpha",
                dataset=dataset,
                strategy_params={"short_window": 5, "long_window": 18},
                snapshot_id="gmd-twse-20261201-exp",
                dataset_manifest_digest="sha256:" + "c" * 64,
                as_of=as_of_ok,
                snapshot_verifier=_owner_ok,
                seed_store=seed_store,
                seed=42,
            )
            assert exp_res["research_path"] == "exploratory_seed_review"
            assert exp_res["formal_experiment_created"] is False
            assert exp_res["seed_review_inbox_status"] == "persisted_draft"
            assert exp_res["seed_readback"]["status"] == "draft"
            assert exp_res["governance"]["mutates_strategy_approval"] is False
            assert exp_res["governance"]["mutates_paper_pool"] is False
            assert exp_res["governance"]["mutates_runtime_binding"] is False
            assert exp_res["governance"]["mutates_orders"] is False
            # Confirm zero formal tasks/runs were created in real research-orchestrator.
            assert module.store.list_tasks() == []
            assert module.store.list_runs() == []

            # Unapproved draft StrategySpec MUST be refused by formal Experiment Authority.
            draft_spec = _strategy_spec_dict(lifecycle_state="draft")
            with pytest.raises(PersonaResearchWorkflowError) as exc_draft:
                run_formal_experiment_workflow(
                    authority=authority,
                    tenant_id="tenant-alpha",
                    persona_id="persona-alpha",
                    strategy_spec=draft_spec,
                    strategy_spec_id=draft_spec["metadata"]["strategy_spec_id"],
                    registry_fetch=_registry_for(draft_spec, state="draft"),
                    snapshot_verifier=_owner_ok,
                    as_of=as_of_ok,
                    expected_checksum=strategy_spec_checksum(draft_spec),
                    approval_decision_id="dec-spec-approve-001",
                    approver="Human/Ops",
                    approved_at="2026-12-01T08:00:00Z",
                    dataset=dataset,
                    snapshot_id="gmd-twse-20261201-exp",
                    dataset_manifest_digest="sha256:" + "c" * 64,
                )
            assert exc_draft.value.reason == "strategy_spec_not_approved"
            assert module.store.list_tasks() == []

            # Mutation directive MUST be refused fail-closed.
            approved_spec = _strategy_spec_dict(lifecycle_state="approved")
            approved_spec["metadata"]["backtest_params"] = {"short_window": 5, "long_window": 18}
            registry = _registry_for(approved_spec)
            approved_checksum = strategy_spec_checksum(approved_spec)
            with pytest.raises(PersonaResearchWorkflowError) as exc_mut:
                run_formal_experiment_workflow(
                    authority=authority,
                    tenant_id="tenant-alpha",
                    persona_id="persona-alpha",
                    strategy_spec=approved_spec,
                strategy_spec_id=approved_spec["metadata"]["strategy_spec_id"],
                registry_fetch=registry,
                snapshot_verifier=_owner_ok,
                as_of=as_of_ok,
                    expected_checksum=approved_checksum,
                    approval_decision_id="dec-spec-approve-001",
                    approver="Human/Ops",
                    approved_at="2026-12-01T08:00:00Z",
                    dataset=dataset,
                    snapshot_id="gmd-twse-20261201-exp",
                    dataset_manifest_digest="sha256:" + "c" * 64,
                    extra_directives={"mutate_runtime_binding": True},
                )
            assert exc_mut.value.reason == "forbidden_capability"
            assert module.store.list_tasks() == []

            # --- P2C-05: Approved immutable StrategySpec -> Formal ExperimentTask/Run + GET readback ---
            formal_res = run_formal_experiment_workflow(
                authority=authority,
                tenant_id="tenant-alpha",
                persona_id="persona-alpha",
                strategy_spec=approved_spec,
                strategy_spec_id=approved_spec["metadata"]["strategy_spec_id"],
                registry_fetch=registry,
                snapshot_verifier=_owner_ok,
                as_of=as_of_ok,
                expected_checksum=approved_checksum,
                approval_decision_id="dec-spec-approve-001",
                approver="Human/Ops",
                approved_at="2026-12-01T08:00:00Z",
                dataset=dataset,
                strategy_params={"short_window": 5, "long_window": 18},
                snapshot_id="gmd-twse-20261201-exp",
                dataset_manifest_digest="sha256:" + "c" * 64,
                seed=42,
                idempotency_key="p2c-formal-idem-001",
            )
            assert formal_res["formal_experiment_created"] is True
            assert formal_res["research_path"] == "formal_experiment_authority"
            assert formal_res["strategy_spec_checksum"] == approved_checksum
            assert formal_res["approval_decision_id"] == "dec-spec-approve-001"
            assert formal_res["independent_readback"]["verified"] is True
            assert formal_res["independent_readback"]["artifact_state"] == "draft"
            assert formal_res["independent_readback"]["deployment_stage"] == "none"
            assert formal_res["independent_readback"]["production_activation"] == "disabled"
            assert formal_res["backtest"]["protocol"]["fill_rule"] == "next_open"
            assert formal_res["backtest"]["protocol"]["cost_model"] == "taiwan_statutory_fill_costs"

            # Deduplication on identical idempotency_key converges to the same task/run/artifact.
            formal_dup = run_formal_experiment_workflow(
                authority=authority,
                tenant_id="tenant-alpha",
                persona_id="persona-alpha",
                strategy_spec=approved_spec,
                strategy_spec_id=approved_spec["metadata"]["strategy_spec_id"],
                registry_fetch=registry,
                snapshot_verifier=_owner_ok,
                as_of=as_of_ok,
                expected_checksum=approved_checksum,
                approval_decision_id="dec-spec-approve-001",
                approver="Human/Ops",
                approved_at="2026-12-01T08:00:00Z",
                dataset=dataset,
                strategy_params={"short_window": 5, "long_window": 18},
                snapshot_id="gmd-twse-20261201-exp",
                dataset_manifest_digest="sha256:" + "c" * 64,
                seed=42,
                idempotency_key="p2c-formal-idem-001",
            )
            assert formal_dup["authority_task_id"] == formal_res["authority_task_id"]
            assert formal_dup["authority_run_id"] == formal_res["authority_run_id"]
            assert formal_dup["authority_artifact_id"] == formal_res["authority_artifact_id"]
            assert len(module.store.list_tasks()) == 1
            assert len(module.store.list_runs()) == 1
            assert len(module.store.list_artifacts()) == 1

            # Cross-tenant readback MUST fail closed.
            with pytest.raises(ResearchAuthorityError) as exc_tenant:
                authority.get_run(formal_res["authority_run_id"], tenant_id="tenant-beta")
            assert exc_tenant.value.reason == "tenant_isolation_denied"

            # --- Independent deterministic replay against persisted Research Authority run + artifact ---
            replay_res = verify_formal_experiment_replay(
                authority=authority,
                tenant_id="tenant-alpha",
                authority_run_id=formal_res["authority_run_id"],
                dataset=dataset,
                strategy_params={"short_window": 5, "long_window": 18},
                snapshot_id="gmd-twse-20261201-exp",
                dataset_manifest_digest="sha256:" + "c" * 64,
                seed=42,
            )
            assert replay_res["verified"] is True
            assert replay_res["artifact_digest_matched"] is True
            assert replay_res["comparison"]["exact_digest_match"] is True
            assert replay_res["comparison"]["max_abs_diff"] == 0.0

            # Replay omitting snapshot_id & dataset_manifest_digest must fall back cleanly
            # from persisted domain_run.metadata.
            replay_from_meta = verify_formal_experiment_replay(
                authority=authority,
                tenant_id="tenant-alpha",
                authority_run_id=formal_res["authority_run_id"],
                dataset=dataset,
                strategy_params={"short_window": 5, "long_window": 18},
                seed=42,
            )
            assert replay_from_meta["verified"] is True
            assert replay_from_meta["artifact_digest_matched"] is True
            assert replay_from_meta["comparison"]["exact_digest_match"] is True
            assert replay_from_meta["comparison"]["max_abs_diff"] == 0.0

        # --- Executable read-only acceptance probe over live HTTP uvicorn ---
        probe_cli = subprocess.run(
            [sys.executable, str(WORKFLOW_CLI_PATH), "--probe", "--url", base_url],
            env={
                **os.environ,
                "PANTHEON_RESEARCH_PROBE_TENANT": "tenant-alpha",
                "PANTHEON_RESEARCH_PROBE_TOKEN": "p2c-cli-probe:viewer",
                "PYTHONPATH": os.pathsep.join(
                    [str(REPO_ROOT)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
                ),
            },
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert probe_cli.returncode == 0, probe_cli.stderr
        probe_out = json.loads(probe_cli.stdout)
        assert probe_out["ok"] is True
        assert probe_out["read_only"] is True
        assert probe_out["task_count"] == 1
        assert probe_out["run_count"] == 1
        assert probe_out["checks"]["production_activation_disabled"] is True
        assert "qlib" in probe_out["checks"]["deferred_workers"]
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_p2c_quantlib_real_analytics_and_negative_controls() -> None:
    pytest.importorskip("QuantLib")
    option_specs = [
        {
            "option_id": "TXO-202606-22000-C",
            "style": "european",
            "option_type": "call",
            "spot": 22100.0,
            "strike": 22000.0,
            "volatility": 0.22,
            "risk_free_rate": 0.015,
            "dividend_yield": 0.02,
            "maturity_days": 150,
            "quantity": 2,
        }
    ]
    bond_specs = [
        {
            "instrument_id": "TWGB-10Y-2035",
            "face_value": 100.0,
            "coupon_rate": 0.016,
            "market_rate": 0.0175,
            "maturity_years": 10,
            "payment_frequency": 2,
        }
    ]

    # Disabled when PANTHEON_QUANTLIB_BACKEND != real.
    with mock.patch.dict(os.environ, {"PANTHEON_QUANTLIB_BACKEND": "stub"}):
        with pytest.raises(PersonaResearchWorkflowError) as exc_off:
            run_governed_quantlib_analytics(
                dataset_id="dataset:taifex-txo-governed-2026",
                source_dataset_refs=("taifex:txo:2026-01-15",),
                valuation_date="2026-01-15",
                option_specs=option_specs,
                bond_specs=bond_specs,
                snapshot_id="gmd-txo-20260115",
            )
        assert exc_off.value.reason == "activation_deferred"

    with mock.patch.dict(os.environ, {"PANTHEON_QUANTLIB_BACKEND": "real"}):
        # Sample dataset refused.
        with pytest.raises(PersonaResearchWorkflowError) as exc_sample:
            run_governed_quantlib_analytics(
                dataset_id="dataset:pricing_dataset_sample",
                source_dataset_refs=("taifex:txo:sample",),
                valuation_date="2026-01-15",
                option_specs=option_specs,
                bond_specs=bond_specs,
                snapshot_id="gmd-txo-20260115",
            )
        assert exc_sample.value.reason == "sample_dataset_forbidden"

        # Real governed QuantLib pricing & deterministic replay.
        ql1 = run_governed_quantlib_analytics(
            dataset_id="dataset:taifex-txo-governed-2026",
            source_dataset_refs=("taifex:txo:2026-01-15",),
            valuation_date="2026-01-15",
            option_specs=option_specs,
            bond_specs=bond_specs,
            snapshot_id="gmd-txo-20260115",
            dataset_manifest_digest="sha256:" + "d" * 64,
            tenant_id="tenant-alpha",
            persona_id="persona-alpha",
        )
        ql2 = run_governed_quantlib_analytics(
            dataset_id="dataset:taifex-txo-governed-2026",
            source_dataset_refs=("taifex:txo:2026-01-15",),
            valuation_date="2026-01-15",
            option_specs=option_specs,
            bond_specs=bond_specs,
            snapshot_id="gmd-txo-20260115",
            dataset_manifest_digest="sha256:" + "d" * 64,
            tenant_id="tenant-alpha",
            persona_id="persona-alpha",
        )
        assert ql1["real_backend"] is True and ql1["stub"] is False
        assert ql1["backend"] == "quantlib_real"
        assert ql1["activation_proof_ref"] == QUANTLIB_ACTIVATION_PROOF_REF
        assert ql1["artifact_state"] == "draft" and ql1["deployment_stage"] == "none"
        assert ql1["governance"]["direct_live_influence"] is False
        assert ql1["result_digest"] == ql2["result_digest"]
        assert ql1["input_digest"] == ql2["input_digest"]


def test_research_store_caps_records_and_prunes_oldest_terminal(tmp_path) -> None:
    from services.research.store import ResearchOrchestratorStore

    store = ResearchOrchestratorStore(tmp_path)
    store._record_caps = {"research_tasks.json": 3, "research_runs.json": 3, "research_artifacts.json": 3}
    store.put_task({"task_id": "t-active", "status": "running", "created_at": "2026-01-01T00:00:00Z"})
    for i in range(1, 6):
        store.put_task({"task_id": f"t{i}", "status": "completed", "created_at": f"2026-01-0{i + 1}T00:00:00Z"})
        store.put_artifact({"artifact_id": f"a{i}", "created_at": f"2026-01-0{i + 1}T00:00:00Z"})
    task_ids = {t["task_id"] for t in store.list_tasks()}
    assert len(task_ids) == 3 and "t-active" in task_ids and "t5" in task_ids
    assert {a["artifact_id"] for a in store.list_artifacts()} == {"a3", "a4", "a5"}


# ---------------------------------------------------------------------------
# R2: persona-supplied authority is never trusted (P2-C / DEV-B / P3-A residual)
# ---------------------------------------------------------------------------


def _formal_kwargs(spec: dict, **over):
    kw = dict(
        authority=None,
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        strategy_spec=spec,
        strategy_spec_id=spec["metadata"]["strategy_spec_id"],
        expected_checksum=strategy_spec_checksum(spec),
        approval_decision_id="dec-spec-approve-001",
        approver="Human/Ops",
        approved_at="2026-12-01T08:00:00Z",
        dataset={"dataset_id": "x"},
        snapshot_id="gmd-twse-20261201-exp",
        dataset_manifest_digest=_OWNER_DIGEST,
        as_of="2026-12-03T00:00:00Z",
        registry_fetch=_registry_for(spec),
        snapshot_verifier=_owner_ok,
    )
    kw.update(over)
    return kw


def test_r2_forged_inline_approved_spec_is_refused_when_registry_has_no_such_spec() -> None:
    forged = _strategy_spec_dict(lifecycle_state="approved")

    def not_found(_sid):
        raise PersonaResearchWorkflowError("strategy_spec_not_approved", "not in registry", status_code=403)

    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(forged, registry_fetch=not_found))
    assert exc.value.reason == "strategy_spec_not_approved"


def test_r2_self_signed_checksum_and_decision_must_match_registry_and_do_not_leak() -> None:
    spec = _strategy_spec_dict(lifecycle_state="approved")
    registry_checksum = strategy_spec_checksum(spec)
    for field, value in (
        ("expected_checksum", "sha256:" + "f" * 64),
        ("approval_decision_id", "dec-forged-999"),
        ("approver", "self"),
        ("approved_at", "2026-12-02T00:00:00Z"),
    ):
        with pytest.raises(PersonaResearchWorkflowError) as exc:
            run_formal_experiment_workflow(**_formal_kwargs(spec, **{field: value}))
        assert exc.value.reason == "strategy_spec_registry_mismatch"
        assert registry_checksum not in str(exc.value)
    # a modified inline spec (different from the registry's) is refused too
    tampered = {**spec, "title": "tampered"}
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, strategy_spec=tampered))
    assert exc.value.reason == "strategy_spec_registry_mismatch"


def test_r2_checksum_mismatch_refusal_does_not_leak_the_computed_digest() -> None:
    spec = _strategy_spec_dict(lifecycle_state="approved")
    real = strategy_spec_checksum(spec)
    from services.research.strategy_spec.models import (
        ApprovedStrategySpecVerificationError,
        verify_approved_immutable_strategy_spec,
    )

    with pytest.raises(ApprovedStrategySpecVerificationError) as exc:
        verify_approved_immutable_strategy_spec(
            spec,
            expected_checksum="sha256:" + "0" * 64,
            approval_decision_id="dec-spec-approve-001",
            approver="Human/Ops",
            approved_at="2026-12-01T08:00:00Z",
        )
    assert real not in str(exc.value)


def test_r2_other_tenant_or_unapproved_registry_entry_is_refused() -> None:
    spec = _strategy_spec_dict(lifecycle_state="approved")
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, registry_fetch=_registry_for(spec, tenant_id="tenant-beta")))
    assert exc.value.reason == "strategy_spec_not_approved"
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, registry_fetch=_registry_for(spec, state="draft")))
    assert exc.value.reason == "strategy_spec_not_approved"


def test_r2_snapshot_digest_and_as_of_are_verified_with_the_source_owner() -> None:
    spec = _strategy_spec_dict(lifecycle_state="approved")
    cases = (
        ({"dataset_manifest_digest": "sha256:" + "d" * 64}, "governed_snapshot_mismatch"),
        ({"as_of": "2999-01-01T00:00:00Z"}, "as_of_in_future"),
        ({"as_of": None}, "governed_snapshot_required"),
        ({"snapshot_id": None, "dataset_manifest_digest": None}, "governed_snapshot_required"),
    )
    for over, reason in cases:
        with pytest.raises(PersonaResearchWorkflowError) as exc:
            run_formal_experiment_workflow(**_formal_kwargs(spec, **over))
        assert exc.value.reason == reason, (over, exc.value.reason)

    def boom(_sid):
        raise RuntimeError("owner down")

    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, snapshot_verifier=boom))
    assert exc.value.reason == "governed_snapshot_unverifiable"
    # exploratory path verifies as well (market_snapshot labels are not trusted)
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_exploratory_hypothesis_workflow(
            hypothesis="h", tenant_id="tenant-alpha", persona_id="persona-alpha", dataset={"dataset_id": "x"},
            snapshot_id="gmd-twse-20261201-exp", dataset_manifest_digest="sha256:" + "d" * 64,
            as_of="2026-12-03T00:00:00Z", snapshot_verifier=_owner_ok,
        )
    assert exc.value.reason == "governed_snapshot_mismatch"


def test_r2_persona_params_outside_the_approved_spec_are_refused() -> None:
    spec = _strategy_spec_dict(lifecycle_state="approved")
    dataset = _governed_tw_dataset()
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, dataset=dataset, strategy_params={"short_window": 2, "long_window": 9}))
    assert exc.value.reason == "strategy_params_not_in_approved_spec"
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, dataset=dataset, asset_class="etf"))
    assert exc.value.reason == "strategy_spec_scope_mismatch"
    outside = _governed_tw_dataset()
    for rec in outside["records"]:
        rec["instrument"] = rec["instrument"].replace("2317", "2454")
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, dataset=outside))
    assert exc.value.reason == "symbol_scope_denied"
    # A dataset carrying an extra, unapproved symbol next to the approved ones is also denied (superset bypass).
    superset = _governed_tw_dataset()
    extra = [dict(r, instrument="9999.TWSE") for r in superset["records"] if r["instrument"].startswith("2330")]
    superset["records"] = list(superset["records"]) + extra
    with pytest.raises(PersonaResearchWorkflowError) as exc:
        run_formal_experiment_workflow(**_formal_kwargs(spec, dataset=superset))
    assert exc.value.reason == "symbol_scope_denied"


def test_r2_is_oos_split_is_a_shared_session_boundary_across_instruments() -> None:
    pytest.importorskip("vectorbt")
    ds = _governed_tw_dataset(num_bars=100)
    # 2317 starts 25 sessions later than 2330 -> unequal bar counts
    first_late = (date(2025, 1, 2) + timedelta(days=25)).isoformat()
    ds["records"] = [r for r in ds["records"] if not (r["instrument"] == "2317.TWSE" and r["date"] < first_late)]
    calendar = sorted({r["date"] for r in ds["records"]})
    expected_split = calendar[int(len(calendar) * 0.70)]
    with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
        from services.research.vectorbt.adapter.vectorbt_adapter import run_governed_persona_backtest

        res = run_governed_persona_backtest(
            ds, strategy_params={"short_window": 3, "long_window": 9}, snapshot_id="gmd-twse-20261201-exp",
            dataset_manifest_digest=_OWNER_DIGEST, seed=1,
        )
    assert res["out_of_sample"]["start_date"] == expected_split
    assert res["in_sample"]["end_date"] < expected_split


def test_r2_formal_retry_keys_ignore_caller_trace_and_persona_timestamps() -> None:
    import inspect

    src = inspect.getsource(run_formal_experiment_workflow)
    assert "trace_id or" not in src and "idempotency_key or" not in src
    assert 'eff_trace = f"trace-formal-{task_hash}"' in src
    assert "task_created_at = proof.approved_at" in src


def test_r2_measurement_preview_never_claims_readback_before_it_exists() -> None:
    import inspect

    src = inspect.getsource(run_formal_experiment_workflow)
    preview = src.split("run_measurement_preview = _build_research_owner_measurement(")[1].split("assessed_by")[0]
    assert "independent_readback_ok=False" in preview and "independent_readback_ok=True" not in preview


def _exploratory_kwargs(dataset, seed_store, **over):
    kw = dict(
        hypothesis="TWSE 2330/2317 short-horizon momentum beats costs out-of-sample.",
        tenant_id="tenant-alpha", persona_id="persona-alpha", dataset=dataset,
        strategy_params={"short_window": 5, "long_window": 18},
        snapshot_id="gmd-twse-20261201-exp", dataset_manifest_digest="sha256:" + "c" * 64,
        as_of="2026-12-03T00:00:00Z", snapshot_verifier=_owner_ok, seed_store=seed_store, seed=42,
    )
    kw.update(over)
    return kw


def test_r2_exploratory_seed_replay_is_idempotent_through_seed_materialization(tmp_path: Path) -> None:
    pytest.importorskip("vectorbt")
    store = StrategySpecSeedStore(path=tmp_path / "seeds.jsonl")
    with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
        first = run_exploratory_hypothesis_workflow(**_exploratory_kwargs(_governed_tw_dataset(), store))
        second = run_exploratory_hypothesis_workflow(**_exploratory_kwargs(_governed_tw_dataset(), store))
    assert first["seed_readback"]["seed_id"] == second["seed_readback"]["seed_id"]
    assert len(store.list_all()) == 1


def test_r2_exploratory_seed_is_screened_by_store_negative_memory(tmp_path: Path) -> None:
    pytest.importorskip("vectorbt")

    class _NegStore(StrategySpecSeedStore):
        def list_negative_memory_records(self):
            return [{
                "experiment_run_id": "exp-failed-momentum", "status": "failed",
                "title": "Failed TWSE 2330/2317 short-horizon momentum experiment",
                "summary": "TWSE 2330/2317 short-horizon momentum beats costs out-of-sample failed.",
                "asset_class": ["equity"], "market_scope": ["TWSE"],
                "failure_reason": "Lookahead bias and unstable OOS drawdown.",
            }]

    store = _NegStore(path=tmp_path / "seeds.jsonl")
    with mock.patch.dict(os.environ, {"PANTHEON_VECTORBT_BACKEND": "real"}):
        with pytest.raises(PersonaResearchWorkflowError) as exc:
            run_exploratory_hypothesis_workflow(**_exploratory_kwargs(_governed_tw_dataset(), store))
    assert exc.value.reason == "exploratory_seed_rejected"


def test_probe_p2c_strict_mode_reads_token_file_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import hashlib
    import hmac
    import json
    import urllib.error

    secret = "strict-p2c-probe-secret-key-" * 2
    iss, aud = "p2c-issuer", "p2c-audience"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", iss)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", aud)
    for var in (
        "PANTHEON_RESEARCH_PROBE_TOKEN",
        "PANTHEON_RESEARCH_PROBE_TOKEN_FILE",
        "RESEARCH_AUTHORITY_READ_TOKEN",
        "RESEARCH_AUTHORITY_READ_TOKEN_FILE",
        "PANTHEON_RESEARCH_SERVICE_TOKEN",
        "PANTHEON_RESEARCH_SERVICE_TOKEN_FILE",
        "RESEARCH_SERVICE_TOKEN",
        "RESEARCH_SERVICE_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    module, server, thread, base_url = _start_real_research_server(tmp_path)
    try:
        # 1. No credential -> no placeholder sent, strict 401.
        with pytest.raises(urllib.error.HTTPError) as exc_401:
            probe_p2c_research_workflow(base_url, tenant_id="tenant-alpha")
        assert exc_401.value.code == 401

        # 2. Missing/unsafe *_TOKEN_FILE raises ValueError.
        missing = tmp_path / "missing-probe-token"
        monkeypatch.setenv("PANTHEON_RESEARCH_PROBE_TOKEN_FILE", str(missing))
        with pytest.raises(ValueError, match="unavailable"):
            probe_p2c_research_workflow(base_url, tenant_id="tenant-alpha")

        insecure = tmp_path / "insecure-probe-token"
        insecure.write_text("bad", encoding="utf-8")
        insecure.chmod(0o644)
        monkeypatch.setenv("PANTHEON_RESEARCH_PROBE_TOKEN_FILE", str(insecure))
        with pytest.raises(ValueError, match="unavailable"):
            probe_p2c_research_workflow(base_url, tenant_id="tenant-alpha")

        # 3. Mode-0600 HS256 JWT token file succeeds via both PROBE and RESEARCH_AUTHORITY_READ env vars.
        now = int(time.time())
        enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
        head = enc(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = enc(
            json.dumps(
                {
                    "sub": "pantheon-dev-research-authority-reader",
                    "service": "pantheon-dev-research-authority-reader",
                    "tenant_id": "tenant-alpha",
                    "allowed_tenants": ["tenant-alpha"],
                    "roles": ["viewer"],
                    "scope": "pantheon:dev-owner-read",
                    "iss": iss,
                    "aud": aud,
                    "iat": now - 5,
                    "nbf": now - 5,
                    "exp": now + 3600,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        )
        jwt_token = (head + b"." + body + b"." + enc(hmac.new(secret.encode(), head + b"." + body, hashlib.sha256).digest())).decode("ascii")
        token_file = tmp_path / "RESEARCH_AUTHORITY_READ_TOKEN"
        token_file.write_text(jwt_token, encoding="utf-8")
        token_file.chmod(0o600)

        monkeypatch.setenv("PANTHEON_RESEARCH_PROBE_TOKEN_FILE", str(token_file))
        res_probe = probe_p2c_research_workflow(base_url, tenant_id="tenant-alpha")
        assert res_probe["ok"] is True

        monkeypatch.delenv("PANTHEON_RESEARCH_PROBE_TOKEN_FILE", raising=False)
        monkeypatch.setenv("RESEARCH_AUTHORITY_READ_TOKEN_FILE", str(token_file))
        res_auth_read = probe_p2c_research_workflow(base_url, tenant_id="tenant-alpha")
        assert res_auth_read["ok"] is True
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)
