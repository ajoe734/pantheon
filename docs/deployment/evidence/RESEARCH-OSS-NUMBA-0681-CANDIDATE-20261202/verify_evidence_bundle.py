#!/usr/bin/env python3
"""Independent stdlib verifier for RESEARCH-OSS-NUMBA-0681-CANDIDATE-20261202.

Verifies every digest-bound companion artifact in this directory, losslessly
reassembles the exact 52,286-byte NUMBA_8243_ISOLATED_HOSTED_ACCEPTANCE_20261203
raw receipt and 42,961-byte host orchestrator harness, regenerates the fixed
240-row TWSE dataset to verify its canonical SHA-256, and cross-checks
evidence.json claims against the raw receipts.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

EXPECTED_RAW_RECEIPT_BYTES = 52286
EXPECTED_RAW_RECEIPT_SHA256 = "9f1793d80297bfa09f147c851e5ff6d29c983fdfce43fbd1e2ea67556f4b2a57"
EXPECTED_ORCHESTRATOR_BYTES = 42961
EXPECTED_ORCHESTRATOR_SHA256 = "442664fefd1d1619fdbbe6ebf1569c65ae17aed7dd52e7af4e8a54e95241cc18"
EXPECTED_PROBE_SHA256 = "aa8b7781e78d9e4137809160a2314dac90030266e82e450eb54cd786e9864b2f"
EXPECTED_HOSTED_CANDIDATE_READBACK_SHA256 = "5b0b5385e3fe5de7338ba42343119036ee2483815117a06a000911af0380b7c4"
EXPECTED_HOSTED_BASELINE_READBACK_SHA256 = "3ec91cc3b69bf12429cb5c6a09d42c4afa4b867252ca517e002cace806ec5716"
EXPECTED_DATASET_DIGEST = "sha256:9b71bdd4786e5fbbb4b8519bafc2a071fefee570754685dccb5f373871882f3e"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify() -> dict[str, Any]:
    # 1. Verify raw hosted readbacks & offline probe
    cand_rb_bytes = (HERE / "hosted-candidate-readback-20261203.json").read_bytes()
    assert sha256_bytes(cand_rb_bytes) == EXPECTED_HOSTED_CANDIDATE_READBACK_SHA256

    base_rb_bytes = (HERE / "hosted-pre-upgrade-baseline-readback-20261202.json").read_bytes()
    assert sha256_bytes(base_rb_bytes) == EXPECTED_HOSTED_BASELINE_READBACK_SHA256

    probe_bytes = (HERE / "in_container_probe.py").read_bytes()
    assert sha256_bytes(probe_bytes) == EXPECTED_PROBE_SHA256

    # 2. Reassemble orchestrator harness verbatim and verify exact bytes + SHA-256
    orch_parts = [
        HERE / "harness-orchestrator-part1.py.txt",
        HERE / "harness-orchestrator-part2.py.txt",
        HERE / "harness-orchestrator-part3.py.txt",
    ]
    orch_bytes = b"".join(p.read_bytes() for p in orch_parts)
    assert len(orch_bytes) == EXPECTED_ORCHESTRATOR_BYTES, len(orch_bytes)
    assert sha256_bytes(orch_bytes) == EXPECTED_ORCHESTRATOR_SHA256

    # Execute build_fixed_authorized_dataset() from the reassembled harness in an isolated namespace
    ns: dict[str, Any] = {"__file__": str(HERE / "run_isolated_hosted_acceptance.py")}
    exec(compile(orch_bytes.decode("utf-8"), "run_isolated_hosted_acceptance.py", "exec"), ns)
    dataset = ns["build_fixed_authorized_dataset"]()
    dataset_digest = ns["canonical_sha256"](dataset)
    assert dataset_digest == EXPECTED_DATASET_DIGEST, dataset_digest
    assert len(dataset["records"]) == 240, len(dataset["records"])

    # 3. Losslessly reassemble the 52,286-byte raw acceptance receipt and verify exact SHA-256
    receipt: dict[str, Any] = {}
    for name in (
        "receipt-provenance.json",
        "receipt-jit-and-accumulators.json",
        "receipt-three-phase-canary-rollback.json",
    ):
        receipt.update(json.loads((HERE / name).read_text(encoding="utf-8")))
    receipt["same_input_comparison"] = {}
    for name in (
        "receipt-same-input-ma-crossover.json",
        "receipt-same-input-canonical-momentum.json",
    ):
        receipt["same_input_comparison"].update(json.loads((HERE / name).read_text(encoding="utf-8")))

    reassembled_bytes = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    assert len(reassembled_bytes) == EXPECTED_RAW_RECEIPT_BYTES, len(reassembled_bytes)
    assert sha256_bytes(reassembled_bytes) == EXPECTED_RAW_RECEIPT_SHA256

    # 4. Cross-check key raw receipt facts against evidence.json
    manifest = json.loads((HERE / "evidence.json").read_text(encoding="utf-8"))
    assert manifest["delivery_states"]["accepted"] is False
    assert manifest["delivery_states"]["hosted_track_status"] == "pending"
    for rel in manifest["delivery_states"]["deployed_releases"]:
        assert rel["release_state"] == "deployed, not accepted"
        assert rel["controller_switch_outcome"] == "accepted"
        assert rel["dev_acceptance_verdict"]["acceptance"] == "failed"

    base_pkgs = receipt["images"]["reconstructed_pinned_baseline_0_68_0"]["provenance"]["installed_packages"]
    cand_pkgs = receipt["images"]["exact_served_hosted_candidate_0_68_1"]["provenance"]["installed_packages"]
    assert len(base_pkgs) == 93 and len(cand_pkgs) == 93
    assert receipt["images"]["installed_package_diff"] == {"added": [], "changed": {"numba": "0.68.0 -> 0.68.1"}, "removed": []}

    jit = receipt["typed_api_abi_and_jit"]
    assert jit["baseline"]["vectorbt_jit_dispatchers_compiled_count"] == 74
    assert jit["candidate"]["vectorbt_jit_dispatchers_compiled_count"] == 74
    assert jit["vectorbt_dispatchers_identical"] is True
    assert jit["njit_result_abs_diff"] == 0.0

    acc = receipt["upstream_accumulator_dtype_behavior"]
    assert acc["baseline_numba_0_68_0"]["matches_numpy_2_4_6"] == 49
    assert acc["baseline_numba_0_68_0"]["mismatches_vs_numpy_2_4_6"] == 17
    assert acc["candidate_numba_0_68_1"]["matches_numpy_2_4_6"] == 66
    assert acc["candidate_numba_0_68_1"]["mismatches_vs_numpy_2_4_6"] == 0

    cmp_data = receipt["same_input_comparison"]
    assert cmp_data["ma_crossover_from_signals"]["canonical_bundle_exact_match"] is True
    assert cmp_data["ma_crossover_from_signals"]["aggregate_metrics_comparison"]["max_abs_diff"] == 0.0
    assert cmp_data["canonical_momentum_from_orders"]["canonical_bundle_exact_match"] is True
    assert cmp_data["canonical_momentum_from_orders"]["aggregate_metrics_comparison"]["max_abs_diff"] == 0.0

    canary = receipt["isolated_research_canary_and_rollback"]
    assert canary["phase2_exact_served_candidate"]["baseline_artifact_readback"]["matches_phase1_exact"] is True
    assert canary["phase3_isolated_baseline_restoration"]["original_baseline_artifact_readback"]["matches_phase1_exact"] is True
    assert canary["phase3_isolated_baseline_restoration"]["candidate_artifact_readback_after_rollback"]["matches_phase2_exact"] is True
    assert canary["auth_and_boundary_identical_across_all_3_phases"] is True

    # Verify every listed companion file digest in evidence.json matches on-disk bytes
    for rel_path, meta in manifest["retained_raw_receipts"]["published_git_artifacts"].items():
        fpath = HERE.parents[3] / rel_path
        actual_sha = "sha256:" + sha256_bytes(fpath.read_bytes())
        assert actual_sha == meta["content_sha256"], (rel_path, actual_sha, meta["content_sha256"])

    return {
        "status": "ok",
        "raw_receipt_bytes": len(reassembled_bytes),
        "raw_receipt_sha256": EXPECTED_RAW_RECEIPT_SHA256,
        "orchestrator_bytes": len(orch_bytes),
        "orchestrator_sha256": EXPECTED_ORCHESTRATOR_SHA256,
        "probe_sha256": EXPECTED_PROBE_SHA256,
        "hosted_candidate_readback_sha256": EXPECTED_HOSTED_CANDIDATE_READBACK_SHA256,
        "hosted_baseline_readback_sha256": EXPECTED_HOSTED_BASELINE_READBACK_SHA256,
        "fixed_input_dataset_digest": dataset_digest,
        "fixed_input_rows": len(dataset["records"]),
        "installed_packages_count": len(cand_pkgs),
        "vectorbt_jit_dispatchers_count": 74,
        "pr10866_baseline_to_candidate": "49/66 -> 66/66",
    }


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2, sort_keys=True))
    sys.exit(0)
