from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "agora_compat_manifest.py"
WORKFLOW = ROOT / ".github" / "workflows" / "nonprod-deploy.yml"
BACKEND_HANDOFF = ROOT / "docs" / "contracts" / "agora" / "backend-generation-input.v1_13.json"
CANONICAL_HASH_FIXTURE = (
    ROOT / "docs" / "contracts" / "agora" / "canonical-hash-conformance-fixture.json"
)
TYPE_PATHS = [
    "src/lib/bff-v1/agora/contract-snapshot.json",
    "src/lib/bff-v1/agora/types.ts",
]


def _load_module():
    spec = importlib.util.spec_from_file_location("agora_compat_manifest", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(SCRIPT), *args],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _generated_types_sha(frontend_root: Path) -> str:
    lines = "".join(f"{path}\t{_sha256(frontend_root / path)}\n" for path in sorted(TYPE_PATHS))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


@pytest.fixture()
def frontend_repo(tmp_path: Path) -> dict[str, object]:
    root = tmp_path / "execute-plans"
    root.mkdir()
    _git(root, "init", "-b", "dev")
    _git(root, "config", "user.name", "Agora Compatibility Test")
    _git(root, "config", "user.email", "agora-compat@example.invalid")

    snapshot = root / TYPE_PATHS[0]
    types = root / TYPE_PATHS[1]
    _write_json(
        snapshot,
        {
            "contract_version": "1.13",
            "source_bundle": "services/control-plane/specs/agora/bundle_index.v1_13.json",
        },
    )
    types.parent.mkdir(parents=True, exist_ok=True)
    types.write_text("export type AgoraV113 = { accepted: true };\n", encoding="utf-8")
    _git(root, "add", *TYPE_PATHS)
    _git(root, "commit", "-m", "test: generate Agora types")
    runtime_commit = _git(root, "rev-parse", "HEAD")

    backend = json.loads(BACKEND_HANDOFF.read_text(encoding="utf-8"))
    frontend_handoff = {
        "handoff_version": "1.0",
        "contract_family": "agora.v1.13",
        "generated": True,
        "frontend": {
            "repo": "ajoe734/execute-plans",
            "runtime_commit": runtime_commit,
            "generated_from_contract_commit": backend["backend"]["contract_commit"],
            "bundle_index_sha256": backend["contract"]["bundle_index"]["sha256"],
            "openapi_sha256": backend["contract"]["openapi"]["sha256"],
            "generated_types_sha256": _generated_types_sha(root),
        },
        "generation_metadata": {
            "expected_output_paths": TYPE_PATHS,
            "file_hash_algorithm": "sha256-exact-git-bytes-v1",
            "generated_types_hash_algorithm": "sha256-path-tab-filehash-lf-v1",
        },
        "generated_at": "2026-07-23T08:42:22Z",
    }
    handoff_path = root / "docs/contracts/agora/frontend-generation-output.v1_13.json"
    _write_json(handoff_path, frontend_handoff)
    _git(root, "add", str(handoff_path.relative_to(root)))
    _git(root, "commit", "-m", "test: publish frontend handoff")
    handoff_commit = _git(root, "rev-parse", "HEAD")
    return {
        "root": root,
        "runtime_commit": runtime_commit,
        "handoff_commit": handoff_commit,
    }


@pytest.fixture()
def accepted_manifest(tmp_path: Path, frontend_repo: dict[str, object]) -> dict[str, object]:
    output = tmp_path / "dev-compatibility-manifest.json"
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    result = _run(
        "write",
        "--output",
        str(output),
        "--frontend-root",
        str(root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        "refs/heads/dev",
    )
    assert result.returncode == 0, result.stderr
    return {"path": output, "frontend": frontend_repo}


def _gate(
    manifest: Path,
    frontend_root: Path,
    *,
    frontend_ref: str = "refs/heads/dev",
    backend_runtime_commit: str = "",
    frontend_runtime_commit: str = "",
    evidence_out: Path | None = None,
):
    args = [
        "deployment-gate",
        "--manifest",
        str(manifest),
        "--frontend-root",
        str(frontend_root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        frontend_ref,
    ]
    if backend_runtime_commit:
        args.extend(["--backend-runtime-commit", backend_runtime_commit])
    if frontend_runtime_commit:
        args.extend(["--frontend-runtime-commit", frontend_runtime_commit])
    if evidence_out is not None:
        args.extend(["--evidence-out", str(evidence_out)])
    return _run(*args)


def test_write_manifest_consumes_both_handoffs_and_accepts_exact_pair(
    accepted_manifest: dict[str, object],
) -> None:
    output = accepted_manifest["path"]
    frontend = accepted_manifest["frontend"]
    assert isinstance(output, Path)
    assert isinstance(frontend, dict)
    manifest = json.loads(output.read_text(encoding="utf-8"))

    assert manifest["contract_family"] == "agora.v1.13"
    assert manifest["compatibility_status"] == "accepted"
    assert manifest["blocking_reasons"] == []
    backend_handoff = json.loads(BACKEND_HANDOFF.read_text(encoding="utf-8"))
    assert manifest["backend"]["runtime_commit"] == backend_handoff["backend"]["runtime_commit"]
    assert manifest["backend"]["contract_commit"] == backend_handoff["backend"]["contract_commit"]
    assert manifest["backend"]["bundle_index_sha256"] == backend_handoff["contract"]["bundle_index"]["sha256"]
    assert manifest["backend"]["openapi_sha256"] == backend_handoff["contract"]["openapi"]["sha256"]
    assert manifest["frontend"]["runtime_commit"] == frontend["runtime_commit"]
    assert manifest["frontend"]["generated_types_sha256"] != "0" * 64
    assert manifest["source_handoffs"]["backend"]["sha256"] == _sha256(BACKEND_HANDOFF)


def test_write_manifest_accepts_exact_descendant_delivery_payloads(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    frontend_root = frontend_repo["root"]
    assert isinstance(frontend_root, Path)
    (frontend_root / "delivery-controller.txt").write_text(
        "compatible delivery-only change\n",
        encoding="utf-8",
    )
    _git(frontend_root, "add", "delivery-controller.txt")
    _git(frontend_root, "commit", "-m", "test: add compatible delivery controller")
    frontend_delivery_commit = _git(frontend_root, "rev-parse", "HEAD")
    backend_delivery_commit = _git(ROOT, "rev-parse", "HEAD")
    output = tmp_path / "delivery-manifest.json"

    result = _run(
        "write",
        "--output",
        str(output),
        "--frontend-root",
        str(frontend_root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        "refs/heads/dev",
        "--backend-runtime-commit",
        backend_delivery_commit,
        "--frontend-runtime-commit",
        frontend_delivery_commit,
        "--compatibility-status",
        "accepted",
    )

    assert result.returncode == 0, result.stderr
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["backend"]["runtime_commit"] == backend_delivery_commit
    assert manifest["frontend"]["runtime_commit"] == frontend_delivery_commit
    assert manifest["frontend"]["handoff_commit"] == frontend_repo["handoff_commit"]
    gate = _gate(
        output,
        frontend_root,
        backend_runtime_commit=backend_delivery_commit,
        frontend_runtime_commit=frontend_delivery_commit,
    )
    assert gate.returncode == 0, gate.stderr


def test_write_manifest_rejects_unreachable_delivery_payload(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    frontend_root = frontend_repo["root"]
    assert isinstance(frontend_root, Path)
    output = tmp_path / "unreachable-delivery.json"

    result = _run(
        "write",
        "--output",
        str(output),
        "--frontend-root",
        str(frontend_root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        "refs/heads/dev",
        "--frontend-runtime-commit",
        "f" * 40,
        "--compatibility-status",
        "accepted",
    )

    assert result.returncode == 1
    assert "frontend-delivery-runtime-commit-not-reachable-from-dev" in result.stderr
    assert not output.exists()


def test_write_manifest_rejects_delivery_payload_with_changed_generated_types(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    frontend_root = frontend_repo["root"]
    assert isinstance(frontend_root, Path)
    (frontend_root / TYPE_PATHS[1]).write_text(
        "export type AgoraV113 = { accepted: false };\n",
        encoding="utf-8",
    )
    _git(frontend_root, "add", TYPE_PATHS[1])
    _git(frontend_root, "commit", "-m", "test: drift generated types")
    drifted_delivery_commit = _git(frontend_root, "rev-parse", "HEAD")
    output = tmp_path / "drifted-delivery.json"

    result = _run(
        "write",
        "--output",
        str(output),
        "--frontend-root",
        str(frontend_root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        "refs/heads/dev",
        "--frontend-runtime-commit",
        drifted_delivery_commit,
        "--compatibility-status",
        "accepted",
    )

    assert result.returncode == 1
    assert "frontend-delivery-generated-types-hash-mismatch" in result.stderr
    assert not output.exists()


def test_deployment_gate_passes_for_exact_reachable_pair(
    accepted_manifest: dict[str, object],
) -> None:
    output = accepted_manifest["path"]
    frontend = accepted_manifest["frontend"]
    assert isinstance(output, Path)
    assert isinstance(frontend, dict)
    frontend_root = frontend["root"]
    assert isinstance(frontend_root, Path)

    gate = _gate(output, frontend_root)

    assert gate.returncode == 0, gate.stderr
    assert "deployment gate passed" in gate.stdout


def test_deployment_gate_binds_both_actual_runtime_payloads_and_writes_evidence(
    accepted_manifest: dict[str, object],
    tmp_path: Path,
) -> None:
    output = accepted_manifest["path"]
    frontend = accepted_manifest["frontend"]
    assert isinstance(output, Path)
    assert isinstance(frontend, dict)
    frontend_root = frontend["root"]
    assert isinstance(frontend_root, Path)
    manifest = json.loads(output.read_text(encoding="utf-8"))
    evidence_path = tmp_path / "agora-compatibility-gate.json"

    gate = _gate(
        output,
        frontend_root,
        backend_runtime_commit=manifest["backend"]["runtime_commit"],
        frontend_runtime_commit=manifest["frontend"]["runtime_commit"],
        evidence_out=evidence_path,
    )

    assert gate.returncode == 0, gate.stderr
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["schema_version"] == "pantheon.agora.compatibility-gate-evidence.v1"
    assert evidence["compatibility_status"] == "accepted"
    assert evidence["blocking_reasons"] == []
    assert evidence["manifest_sha256"] == _sha256(output)
    assert evidence["backend"]["runtime_commit"] == manifest["backend"]["runtime_commit"]
    assert evidence["frontend"]["runtime_commit"] == manifest["frontend"]["runtime_commit"]
    assert len(evidence["backend"]["tree"]) == 40
    assert len(evidence["frontend"]["tree"]) == 40
    release_candidate = evidence["release_candidate"]
    assert release_candidate["schema_version"] == "pantheon.dev-release-candidate.v1"
    assert release_candidate["compatibility_status"] == "compatible"
    assert release_candidate["compatibility_manifest"] == {
        "contract_family": "agora.v1.13",
        "manifest_version": "1.0",
        "sha256": _sha256(output),
        "source_status": "accepted",
    }
    assert release_candidate["backend"] == {
        "repository": "ajoe734/pantheon",
        "branch": "dev",
        "commit": manifest["backend"]["runtime_commit"],
        "tree": evidence["backend"]["tree"],
    }
    assert release_candidate["frontend"] == {
        "repository": "ajoe734/execute-plans",
        "branch": "dev",
        "commit": manifest["frontend"]["runtime_commit"],
        "tree": evidence["frontend"]["tree"],
    }
    identity = {
        key: value
        for key, value in release_candidate.items()
        if key != "release_candidate_id"
    }
    assert release_candidate["release_candidate_id"] == _load_module().canonical_json_sha256(
        identity
    )


def test_release_candidate_id_is_deterministic_and_pair_sensitive(
    accepted_manifest: dict[str, object],
    tmp_path: Path,
) -> None:
    output = accepted_manifest["path"]
    frontend = accepted_manifest["frontend"]
    assert isinstance(output, Path)
    assert isinstance(frontend, dict)
    frontend_root = frontend["root"]
    assert isinstance(frontend_root, Path)
    manifest = json.loads(output.read_text(encoding="utf-8"))
    first_path = tmp_path / "first-gate.json"
    second_path = tmp_path / "second-gate.json"

    first = _gate(
        output,
        frontend_root,
        backend_runtime_commit=manifest["backend"]["runtime_commit"],
        frontend_runtime_commit=manifest["frontend"]["runtime_commit"],
        evidence_out=first_path,
    )
    second = _gate(
        output,
        frontend_root,
        backend_runtime_commit=manifest["backend"]["runtime_commit"],
        frontend_runtime_commit=manifest["frontend"]["runtime_commit"],
        evidence_out=second_path,
    )

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    first_evidence = json.loads(first_path.read_text(encoding="utf-8"))
    second_evidence = json.loads(second_path.read_text(encoding="utf-8"))
    assert (
        first_evidence["release_candidate"]["release_candidate_id"]
        == second_evidence["release_candidate"]["release_candidate_id"]
    )
    changed_identity = dict(first_evidence["release_candidate"])
    changed_identity.pop("release_candidate_id")
    changed_identity["frontend"] = {
        **changed_identity["frontend"],
        "commit": "f" * 40,
    }
    assert _load_module().canonical_json_sha256(changed_identity) != first_evidence[
        "release_candidate"
    ]["release_candidate_id"]


@pytest.mark.parametrize("owner", ["backend", "frontend"])
def test_deployment_gate_rejects_actual_runtime_payload_mismatch(
    accepted_manifest: dict[str, object],
    owner: str,
) -> None:
    output = accepted_manifest["path"]
    frontend = accepted_manifest["frontend"]
    assert isinstance(output, Path)
    assert isinstance(frontend, dict)
    frontend_root = frontend["root"]
    assert isinstance(frontend_root, Path)
    manifest = json.loads(output.read_text(encoding="utf-8"))
    backend_runtime = manifest["backend"]["runtime_commit"]
    frontend_runtime = manifest["frontend"]["runtime_commit"]
    if owner == "backend":
        backend_runtime = "f" * 40
    else:
        frontend_runtime = "f" * 40

    gate = _gate(
        output,
        frontend_root,
        backend_runtime_commit=backend_runtime,
        frontend_runtime_commit=frontend_runtime,
    )

    assert gate.returncode == 1
    assert f"{owner}.runtime_commit does not match the required runtime identity" in gate.stderr


@pytest.mark.parametrize(
    ("path", "replacement", "message"),
    [
        (("frontend", "generated_types_sha256"), "f" * 64, "frontend identity does not exactly match"),
        (("frontend", "openapi_sha256"), "e" * 64, "frontend identity does not exactly match"),
        (("backend", "bundle_index_sha256"), "d" * 64, "backend identity does not exactly match"),
        (("backend", "contract_commit"), "c" * 40, "backend identity does not exactly match"),
        (
            ("source_handoffs", "backend"),
            {"path": "docs/contracts/agora/backend-generation-input.v1_13.json", "commit": "c" * 40, "sha256": "0" * 64},
            "source_handoffs.backend.sha256 must not be a placeholder",
        ),
    ],
)
def test_deployment_gate_rejects_tampered_identity_fields(
    accepted_manifest: dict[str, object],
    path: tuple[str, str],
    replacement: object,
    message: str,
) -> None:
    output = accepted_manifest["path"]
    frontend = accepted_manifest["frontend"]
    assert isinstance(output, Path)
    assert isinstance(frontend, dict)
    frontend_root = frontend["root"]
    assert isinstance(frontend_root, Path)
    manifest = json.loads(output.read_text(encoding="utf-8"))
    manifest[path[0]][path[1]] = replacement
    output.write_text(json.dumps(manifest), encoding="utf-8")

    gate = _gate(output, frontend_root)

    assert gate.returncode == 1
    assert message in gate.stderr


def test_write_rejects_frontend_handoff_not_reachable_from_dev(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    frontend_root = frontend_repo["root"]
    assert isinstance(frontend_root, Path)
    dev_commit = _git(frontend_root, "rev-parse", "refs/heads/dev")
    _git(frontend_root, "checkout", "--orphan", "unreachable")
    _git(frontend_root, "rm", "-rf", ".")
    _write_json(
        frontend_root / TYPE_PATHS[0],
        {
            "contract_version": "1.13",
            "source_bundle": "services/control-plane/specs/agora/bundle_index.v1_13.json",
        },
    )
    (frontend_root / TYPE_PATHS[1]).write_text(
        "export type Unreachable = true;\n",
        encoding="utf-8",
    )
    _git(frontend_root, "add", *TYPE_PATHS)
    _git(frontend_root, "commit", "-m", "test: unreachable generated types")
    runtime_commit = _git(frontend_root, "rev-parse", "HEAD")
    backend = json.loads(BACKEND_HANDOFF.read_text(encoding="utf-8"))
    handoff = {
        "handoff_version": "1.0",
        "contract_family": "agora.v1.13",
        "generated": True,
        "frontend": {
            "repo": "ajoe734/execute-plans",
            "runtime_commit": runtime_commit,
            "generated_from_contract_commit": backend["backend"]["contract_commit"],
            "bundle_index_sha256": backend["contract"]["bundle_index"]["sha256"],
            "openapi_sha256": backend["contract"]["openapi"]["sha256"],
            "generated_types_sha256": _generated_types_sha(frontend_root),
        },
        "generation_metadata": {
            "expected_output_paths": TYPE_PATHS,
            "file_hash_algorithm": "sha256-exact-git-bytes-v1",
            "generated_types_hash_algorithm": "sha256-path-tab-filehash-lf-v1",
        },
        "generated_at": "2026-07-23T08:42:22Z",
    }
    handoff_path = frontend_root / "docs/contracts/agora/frontend-generation-output.v1_13.json"
    _write_json(handoff_path, handoff)
    _git(frontend_root, "add", str(handoff_path.relative_to(frontend_root)))
    _git(frontend_root, "commit", "-m", "test: unreachable handoff")
    unreachable_handoff = _git(frontend_root, "rev-parse", "HEAD")
    _git(frontend_root, "branch", "-f", "dev", dev_commit)

    output = tmp_path / "unreachable.json"
    result = _run(
        "write",
        "--output",
        str(output),
        "--frontend-root",
        str(frontend_root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        "refs/heads/dev",
        "--frontend-handoff-commit",
        unreachable_handoff,
        "--compatibility-status",
        "accepted",
    )

    assert result.returncode == 1
    assert "frontend-handoff-commit-not-reachable-from-dev" in result.stderr
    assert "frontend-runtime-commit-not-reachable-from-dev" in result.stderr
    assert not output.exists()


def test_workflow_enforces_gate_before_any_deploy_switch() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    gate_controller = workflow.index("Checkout accepted Agora gate controller")
    frontend_checkout = workflow.index("Checkout accepted Agora frontend history")
    gate = workflow.index(
        "Generate immutable exact-pair admission before any dev switch"
    )
    seal = workflow.index("Seal exact-pair admission artifact before any dev switch")
    deploy = workflow.index("Deploy dev VM stack under lease")

    assert gate_controller < gate
    assert frontend_checkout < gate < seal < deploy
    gate_block = workflow[gate:seal]
    assert "scripts/agora_compat_manifest.py" in gate_block
    assert "agora_compat_manifest.py write" in gate_block
    assert "deployment-gate" in gate_block
    assert '--backend-runtime-commit "${{ steps.target.outputs.sha }}"' in gate_block
    assert (
        '--frontend-runtime-commit "${{ steps.frontend.outputs.sha }}"'
        in gate_block
    )
    assert "--compatibility-status accepted" in gate_block
    assert "--allow-pending" not in gate_block


def test_generated_types_hash_algorithm_sorts_relative_paths(tmp_path: Path) -> None:
    module = _load_module()
    frontend = tmp_path / "execute-plans"
    (frontend / "z").mkdir(parents=True)
    (frontend / "a").mkdir(parents=True)
    (frontend / "z" / "type.ts").write_text("z\n", encoding="utf-8")
    (frontend / "a" / "snapshot.json").write_text("a\n", encoding="utf-8")
    paths = ["z/type.ts", "a/snapshot.json"]

    lines = "".join(f"{path}\t{_sha256(frontend / path)}\n" for path in sorted(paths))
    expected = hashlib.sha256(lines.encode("utf-8")).hexdigest()
    actual_lines = []
    for path in sorted(paths):
        actual_lines.append(f"{path}\t{module.sha256_file(frontend / path)}\n")
    actual = module.sha256_bytes("".join(actual_lines).encode("utf-8"))

    assert actual == expected


def test_canonical_json_sha256_matches_cross_repo_fixture() -> None:
    """Pin `canonical_json_sha256` against a fixture shared with execute-plans.

    execute-plans reimplements this exact algorithm in JS
    (scripts/deploy-dev-vm.sh::canonicalize + sha256) because it cannot import
    this Python module. The two implementations drifted once already (a
    missing trailing-LF byte, fixed 2026-08-16 by
    OPS-AGORA-RELEASE-CANDIDATE-LF-20260816, which is what rejected the
    AGORA-HOSTED-SERVICE-PROOF-20260815 release candidate). This test and its
    identical counterpart in execute-plans both assert against the same
    payload/hash pair recorded in
    docs/contracts/agora/canonical-hash-conformance-fixture.json, so a future
    change to either side's algorithm is caught locally instead of surfacing
    weeks later as a live cross-repo release rejection. Keep the fixture file
    byte-identical in both repositories; update it in the same change on both
    sides if the algorithm itself ever needs to change, never independently.
    """

    module = _load_module()
    fixture = json.loads(CANONICAL_HASH_FIXTURE.read_text(encoding="utf-8"))
    assert module.canonical_json_sha256(fixture["payload"]) == fixture["expected_sha256"]


def test_working_tree_binding_rejects_drifted_backend_source_file(tmp_path: Path) -> None:
    module = _load_module()
    handoff = {
        "contract": {
            "bundle_index": {"sha256": module.sha256_file(ROOT / module.BUNDLE_PATH)},
            "openapi": {"sha256": module.sha256_file(ROOT / module.OPENAPI_PATH)},
            "capability_manifest": {"sha256": module.sha256_file(ROOT / module.CAPABILITY_PATH)},
        },
        "source_files": [
            {
                "path": "docs/contracts/agora/generate_backend_contract.py",
                "sha256": "0" * 64,
            }
        ],
    }
    dummy_fe_handoff = tmp_path / "fe-handoff.json"
    dummy_fe_handoff.write_text("{}", encoding="utf-8")
    fe_sha = module.sha256_file(dummy_fe_handoff)

    reasons = module.working_tree_binding_reasons(
        frontend_root=tmp_path,
        backend_handoff_sha=module.sha256_file(ROOT / module.BACKEND_HANDOFF_PATH),
        frontend_handoff_sha=fe_sha,
        backend_handoff=handoff,
    )
    assert "backend-source-file-working-tree-hash-mismatch" in reasons


def test_handoff_blocking_reasons_verifies_derivation_closure(tmp_path: Path) -> None:
    module = _load_module()
    head = _git(ROOT, "rev-parse", "HEAD")
    backend_handoff = {
        "contract_family": module.CONTRACT_FAMILY,
        "backend": {
            "runtime_commit": head,
            "contract_commit": head,
        },
        "contract": {
            "bundle_index": {
                "path": module.BUNDLE_PATH,
                "sha256": module.sha256_bytes(module.git_bytes(ROOT, head, module.BUNDLE_PATH)),
            },
            "openapi": {
                "path": module.OPENAPI_PATH,
                "sha256": module.sha256_bytes(module.git_bytes(ROOT, head, module.OPENAPI_PATH)),
            },
            "capability_manifest": {
                "path": module.CAPABILITY_PATH,
                "sha256": module.sha256_bytes(module.git_bytes(ROOT, head, module.CAPABILITY_PATH)),
            },
        },
        "source_files": [],
    }
    frontend_handoff = {
        "contract_family": module.CONTRACT_FAMILY,
        "frontend": {
            "runtime_commit": head,
            "generated_from_contract_commit": head,
            "bundle_index_sha256": backend_handoff["contract"]["bundle_index"]["sha256"],
            "openapi_sha256": backend_handoff["contract"]["openapi"]["sha256"],
            "generated_types_sha256": "0" * 64,
        },
        "generation_metadata": {
            "expected_output_paths": list(module.DEFAULT_GENERATED_TYPE_PATHS),
            "file_hash_algorithm": "sha256-exact-git-bytes-v1",
            "generated_types_hash_algorithm": "sha256-path-tab-filehash-lf-v1",
        },
    }
    reasons = module.handoff_blocking_reasons(
        backend_handoff,
        frontend_handoff,
        frontend_root=ROOT,
        backend_handoff_commit=head,
        frontend_handoff_commit=head,
        backend_dev_ref="HEAD",
        frontend_dev_ref="HEAD",
    )
    assert "backend-source-files-missing" in reasons


def test_handoff_blocking_reasons_rejects_duplicate_source_files(tmp_path: Path) -> None:
    module = _load_module()
    head = _git(ROOT, "rev-parse", "HEAD")
    raw_backend = json.loads((ROOT / module.BACKEND_HANDOFF_PATH).read_text(encoding="utf-8"))
    backend_handoff = dict(raw_backend)
    backend_handoff["source_files"] = list(raw_backend["source_files"]) + [dict(raw_backend["source_files"][0])]

    frontend_handoff = {
        "contract_family": module.CONTRACT_FAMILY,
        "frontend": {
            "runtime_commit": head,
            "generated_from_contract_commit": backend_handoff["backend"]["contract_commit"],
            "bundle_index_sha256": backend_handoff["contract"]["bundle_index"]["sha256"],
            "openapi_sha256": backend_handoff["contract"]["openapi"]["sha256"],
            "generated_types_sha256": "0" * 64,
        },
        "generation_metadata": {
            "expected_output_paths": list(module.DEFAULT_GENERATED_TYPE_PATHS),
            "file_hash_algorithm": "sha256-exact-git-bytes-v1",
            "generated_types_hash_algorithm": "sha256-path-tab-filehash-lf-v1",
        },
    }
    reasons = module.handoff_blocking_reasons(
        backend_handoff,
        frontend_handoff,
        frontend_root=ROOT,
        backend_handoff_commit=head,
        frontend_handoff_commit=head,
        backend_dev_ref="HEAD",
        frontend_dev_ref="HEAD",
    )
    assert "backend-source-files-duplicate" in reasons


def test_handoff_blocking_reasons_rejects_malformed_source_file_entry(tmp_path: Path) -> None:
    module = _load_module()
    head = _git(ROOT, "rev-parse", "HEAD")
    raw_backend = json.loads((ROOT / module.BACKEND_HANDOFF_PATH).read_text(encoding="utf-8"))
    backend_handoff = dict(raw_backend)
    backend_handoff["source_files"] = list(raw_backend["source_files"]) + [{"path": "bad", "sha256": "not-a-sha"}]

    frontend_handoff = {
        "contract_family": module.CONTRACT_FAMILY,
        "frontend": {
            "runtime_commit": head,
            "generated_from_contract_commit": backend_handoff["backend"]["contract_commit"],
            "bundle_index_sha256": backend_handoff["contract"]["bundle_index"]["sha256"],
            "openapi_sha256": backend_handoff["contract"]["openapi"]["sha256"],
            "generated_types_sha256": "0" * 64,
        },
        "generation_metadata": {
            "expected_output_paths": list(module.DEFAULT_GENERATED_TYPE_PATHS),
            "file_hash_algorithm": "sha256-exact-git-bytes-v1",
            "generated_types_hash_algorithm": "sha256-path-tab-filehash-lf-v1",
        },
    }
    reasons = module.handoff_blocking_reasons(
        backend_handoff,
        frontend_handoff,
        frontend_root=ROOT,
        backend_handoff_commit=head,
        frontend_handoff_commit=head,
        backend_dev_ref="HEAD",
        frontend_dev_ref="HEAD",
    )
    assert "backend-source-files-invalid" in reasons


def _gate_controller_checkout_ref(workflow_text: str, contexts: dict | None = None) -> str:
    """Resolve the maintained gate-controller checkout `ref` for given contexts.

    Reads the real job env + step input and evaluates only `env.X` references and
    `a || b` fallbacks over dotted context names; anything else fails loudly.
    """
    yaml = pytest.importorskip("yaml")
    contexts = contexts or {}
    doc = yaml.safe_load(workflow_text)
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") != "Checkout accepted Agora gate controller":
                continue
            env = job.get("env", {})

            def evaluate(raw: str) -> str:
                raw = str(raw).strip()
                if not (raw.startswith("${{") and raw.endswith("}}")):
                    return raw
                for part in raw[3:-2].split("||"):
                    part = part.strip()
                    if part.startswith("env."):
                        value = evaluate(env[part[4:]])
                    elif part in ("inputs.ref", "github.sha"):
                        value = contexts.get(part, "")
                    else:
                        raise AssertionError(f"unsupported expression: {part}")
                    if value:
                        return value
                return ""

            return evaluate(step["with"]["ref"])
    raise AssertionError("gate controller checkout step not found")


def _admission_controller_guard(workflow_text: str) -> str:
    start = workflow_text.index(
        "Generate immutable exact-pair admission before any dev switch"
    )
    run = workflow_text.index("run: |\n", start) + len("run: |\n")
    end = workflow_text.index("grep -Fxq", run)
    return "\n".join(line[10:] for line in workflow_text[run:end].splitlines())


def _commit(repo: Path, name: str) -> str:
    (repo / "f.txt").write_text(name, encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", name)
    return _git(repo, "rev-parse", "HEAD").strip()


def _simulate_dev_race(
    tmp_path: Path, resolve_ref, explicit_input: bool = False, controller_resolve_ref=None
):
    """Mimic: payload checkout, dev advances A->B, then controller checkout.

    `resolve_ref(contexts)` returns the controller ref the workflow would use.
    Explicit: inputs.ref=A while github.sha=B (so only inputs.ref yields A).
    Default: inputs.ref empty and github.sha=A.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "dev")
    sha_a = _commit(origin, "A")
    sha_b = _commit(origin, "B")
    _git(origin, "update-ref", "refs/heads/dev", sha_a)  # dev is at A for the payload checkout
    contexts = (
        {"inputs.ref": sha_a, "github.sha": sha_b}
        if explicit_input
        else {"inputs.ref": "", "github.sha": sha_a}
    )
    payload = tmp_path / "target"
    _git(tmp_path, "clone", str(origin), str(payload))
    target_ref = resolve_ref(contexts)
    assert target_ref == sha_a, "payload and controller must request A"
    _git(payload, "checkout", "--detach", target_ref)
    target_sha = _git(payload, "rev-parse", "HEAD").strip()
    _git(origin, "update-ref", "refs/heads/dev", sha_b)  # dev advances between checkouts
    controller = tmp_path / "controller"
    _git(tmp_path, "clone", str(origin), str(controller))
    ref = (controller_resolve_ref or resolve_ref)(contexts)
    _git(controller, "checkout", "--detach", "origin/dev" if ref == "dev" else ref)
    return controller, target_sha, sha_a


def _run_guard(workflow_text: str, controller: Path, target_sha: str):
    script = _admission_controller_guard(workflow_text).replace(
        "${{ steps.target.outputs.sha }}", target_sha
    )
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", script],
        cwd=controller,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


@pytest.mark.parametrize("explicit_sha", [True, False])
def test_gate_controller_checkout_stays_on_requested_payload_when_dev_advances(
    tmp_path: Path, explicit_sha: bool
) -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    controller, target_sha, sha_a = _simulate_dev_race(
        tmp_path, lambda c: _gate_controller_checkout_ref(workflow, c), explicit_sha
    )
    assert _git(controller, "rev-parse", "HEAD").strip() == sha_a == target_sha
    result = _run_guard(workflow, controller, target_sha)
    assert result.returncode == 0, result.stderr


def test_gate_controller_checkout_broken_default_fallback_fails(tmp_path: Path) -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "TARGET_REF: ${{ inputs.ref || github.sha }}" in workflow
    mutated = workflow.replace(
        "TARGET_REF: ${{ inputs.ref || github.sha }}",
        "TARGET_REF: ${{ inputs.ref }}",
    )
    assert mutated != workflow
    # Default selection (empty inputs.ref) must now fail to resolve A.
    with pytest.raises(AssertionError):
        _simulate_dev_race(
            tmp_path, lambda c: _gate_controller_checkout_ref(mutated, c), False
        )


def test_gate_controller_checkout_old_floating_dev_fails_and_wrong_controller_rejected(
    tmp_path: Path,
) -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    old = workflow.replace(
        "          ref: ${{ env.TARGET_REF }}\n          path: .agora-gate-controller",
        "          ref: dev\n          path: .agora-gate-controller",
    )
    assert old != workflow
    # Witness: the old literal `ref: dev` lands on B and the guard rejects it.
    controller, target_sha, sha_a = _simulate_dev_race(
        tmp_path / "old",
        lambda c: _gate_controller_checkout_ref(workflow, c),
        controller_resolve_ref=lambda c: _gate_controller_checkout_ref(old, c),
    )
    assert _git(controller, "rev-parse", "HEAD").strip() != sha_a
    result = _run_guard(workflow, controller, target_sha)
    assert result.returncode == 1
    assert "exact backend release commit" in result.stderr
    # The exact guard is not bypassed: a stale payload SHA is still rejected.
    controller2, _, _ = _simulate_dev_race(
        tmp_path / "new", lambda c: _gate_controller_checkout_ref(workflow, c)
    )
    assert _run_guard(workflow, controller2, "0" * 40).returncode == 1


def _frontend_handoff_path(root: Path) -> Path:
    return root / "docs/contracts/agora/frontend-generation-output.v1_13.json"


def _write_args(frontend_root: Path, output: Path, frontend_runtime: str) -> list[str]:
    return [
        "write",
        "--output",
        str(output),
        "--frontend-root",
        str(frontend_root),
        "--backend-dev-ref",
        "HEAD",
        "--frontend-dev-ref",
        "refs/heads/dev",
        "--backend-runtime-commit",
        _git(ROOT, "rev-parse", "HEAD"),
        "--frontend-runtime-commit",
        frontend_runtime,
        "--compatibility-status",
        "accepted",
    ]


def test_write_reads_frontend_handoff_at_paired_commit_when_dev_tip_is_newer(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    pair_commit = _git(root, "rev-parse", "HEAD")
    # A later dev merge rebinds the handoff to a runtime the pair does not contain.
    handoff_path = _frontend_handoff_path(root)
    newer = json.loads(handoff_path.read_text(encoding="utf-8"))
    (root / "later-runtime.txt").write_text("later\n", encoding="utf-8")
    _git(root, "add", "later-runtime.txt")
    _git(root, "commit", "-m", "test: later runtime")
    newer["frontend"]["runtime_commit"] = _git(root, "rev-parse", "HEAD")
    newer["frontend"]["generated_types_sha256"] = "f" * 64
    _write_json(handoff_path, newer)
    _git(root, "add", str(handoff_path.relative_to(root)))
    _git(root, "commit", "-m", "test: rebind frontend handoff on dev tip")

    _git(root, "checkout", "-q", pair_commit)  # the Root checks out the pair
    output = tmp_path / "pinned.json"
    result = _run(*_write_args(root, output, pair_commit))

    assert result.returncode == 0, result.stderr
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["compatibility_status"] == "accepted"
    assert manifest["blocking_reasons"] == []
    assert manifest["frontend"]["handoff_commit"] == frontend_repo["handoff_commit"]
    assert manifest["frontend"]["runtime_commit"] == pair_commit


def test_write_still_refuses_pair_whose_own_handoff_mismatches(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    (root / TYPE_PATHS[1]).write_text("export type Drift = { drift: true };\n", encoding="utf-8")
    _git(root, "add", TYPE_PATHS[1])
    _git(root, "commit", "-m", "test: drift generated types")
    pair_commit = _git(root, "rev-parse", "HEAD")

    output = tmp_path / "mismatch.json"
    result = _run(*_write_args(root, output, pair_commit))

    assert result.returncode == 1
    assert "frontend-delivery-generated-types-hash-mismatch" in result.stderr


def test_build_manifest_resolves_each_handoff_at_its_runtime_commit(
    tmp_path: Path,
    frontend_repo: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    seen: list[tuple[str, str]] = []
    real = module.latest_file_commit

    def spy(repo_root: Path, ref: str, rel_path: str) -> str:
        seen.append((rel_path, ref))
        return real(repo_root, ref, rel_path)

    monkeypatch.setattr(module, "latest_file_commit", spy)
    monkeypatch.setattr(module, "working_tree_binding_reasons", lambda **_: [])
    backend_runtime = _git(ROOT, "rev-parse", "HEAD")
    frontend_runtime = _git(root, "rev-parse", "HEAD")
    args = module.build_arg_parser().parse_args(
        _write_args(root, tmp_path / "m.json", frontend_runtime)
    )
    module.build_manifest(args)

    assert (module.BACKEND_HANDOFF_PATH, backend_runtime) in seen
    assert (module.FRONTEND_HANDOFF_PATH, frontend_runtime) in seen


def _rebind_frontend_tip(root: Path) -> str:
    pair_commit = _git(root, "rev-parse", "HEAD")
    handoff_path = _frontend_handoff_path(root)
    newer = json.loads(handoff_path.read_text(encoding="utf-8"))
    (root / "later-runtime.txt").write_text("later\n", encoding="utf-8")
    _git(root, "add", "later-runtime.txt")
    _git(root, "commit", "-m", "test: later runtime")
    newer["frontend"]["runtime_commit"] = _git(root, "rev-parse", "HEAD")
    newer["frontend"]["generated_types_sha256"] = "f" * 64
    _write_json(handoff_path, newer)
    _git(root, "add", str(handoff_path.relative_to(root)))
    _git(root, "commit", "-m", "test: rebind frontend handoff on dev tip")
    return pair_commit


def test_write_and_gate_pass_when_frontend_root_is_left_on_newer_dev_tip(
    tmp_path: Path,
    frontend_repo: dict[str, object],
) -> None:
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    pair_commit = _rebind_frontend_tip(root)
    assert _git(root, "rev-parse", "HEAD") != pair_commit  # Root 47971359181 layout

    output = tmp_path / "tip.json"
    result = _run(*_write_args(root, output, pair_commit))
    assert result.returncode == 0, result.stderr
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["frontend"]["handoff_commit"] == frontend_repo["handoff_commit"]

    gate = _gate(
        output,
        root,
        backend_runtime_commit=_git(ROOT, "rev-parse", "HEAD"),
        frontend_runtime_commit=pair_commit,
    )
    assert gate.returncode == 0, gate.stderr


def test_working_tree_binding_pins_git_bytes_only_when_head_differs(
    frontend_repo: dict[str, object],
) -> None:
    module = _load_module()
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    pair_commit = _rebind_frontend_tip(root)
    handoff_sha = _sha256_git(root, pair_commit)
    backend = json.loads(BACKEND_HANDOFF.read_text(encoding="utf-8"))
    kwargs = {
        "frontend_root": root,
        "backend_handoff_sha": _sha256(BACKEND_HANDOFF),
        "frontend_handoff_sha": handoff_sha,
        "backend_handoff": backend,
        "backend_runtime_commit": _git(ROOT, "rev-parse", "HEAD"),
        "frontend_handoff_commit": pair_commit,
    }
    # HEAD (dev tip) != pinned runtime: git bytes at the pinned commit are used.
    assert module.working_tree_binding_reasons(**kwargs, frontend_runtime_commit=pair_commit) == []
    # No pin: the on-disk tip is hashed and mismatches.
    assert "frontend-handoff-working-tree-hash-mismatch" in module.working_tree_binding_reasons(
        **kwargs, frontend_runtime_commit=""
    )
    # HEAD == runtime_commit and a dirty working tree is still refused.
    _git(root, "checkout", "-q", pair_commit)
    _frontend_handoff_path(root).write_text("{}\n", encoding="utf-8")
    assert "frontend-handoff-working-tree-hash-mismatch" in module.working_tree_binding_reasons(
        **kwargs, frontend_runtime_commit=pair_commit
    )


def test_handoff_commit_at_pair_ignores_malformed_runtime_commit(
    frontend_repo: dict[str, object],
) -> None:
    module = _load_module()
    root = frontend_repo["root"]
    assert isinstance(root, Path)
    got = module.handoff_commit_at_pair(
        root, "--bad", "refs/heads/dev", module.FRONTEND_HANDOFF_PATH
    )
    assert got == frontend_repo["handoff_commit"]


def _sha256_git(root: Path, commit: str) -> str:
    raw = subprocess.run(
        ["git", "show", f"{commit}:docs/contracts/agora/frontend-generation-output.v1_13.json"],
        cwd=root,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout
    return hashlib.sha256(raw).hexdigest()


def test_backend_tip_newer_reads_git_bytes_at_pinned_runtime(tmp_path: Path) -> None:
    module = _load_module()
    repo = tmp_path / "backend"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.invalid")
    rel = "docs/contracts/agora/x.json"
    (repo / rel).parent.mkdir(parents=True)
    (repo / rel).write_text("v1\n", encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", "v1")
    pair = _git(repo, "rev-parse", "HEAD")
    (repo / rel).write_text("v2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "v2")
    v1 = hashlib.sha256(b"v1\n").hexdigest()

    # Tip is newer than the pair: pinned git bytes win over the disk file.
    pin = module.pinned_runtime_commit(repo, pair, pair)
    assert pin == pair
    assert module.file_sha256_at(repo, pin, rel) == v1
    # HEAD == runtime: disk is authoritative, so a dirty tree is visible.
    head = _git(repo, "rev-parse", "HEAD")
    assert module.pinned_runtime_commit(repo, head, head) == ""
    (repo / rel).write_text("dirty\n", encoding="utf-8")
    assert module.file_sha256_at(repo, "", rel) != hashlib.sha256(b"v2\n").hexdigest()
    # A runtime that does not contain the handoff never pins.
    assert module.pinned_runtime_commit(repo, pair, head) == ""
