"""Independent mutation receipt tests for acceptance/discovery_evolution.py."""
from __future__ import annotations

import inspect
import json
import subprocess
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest

from acceptance import discovery_evolution as probe
from acceptance.test_discovery_evolution import (
    PERSONA,
    TENANT,
    WHO,
    at,
    export,
    pool_and_publication,
    registry,
    sample,
)
from services.evolution import auto_consumer as auto
from services.evolution.dispatch_outbox import build_execution_approval_body, immutable_decision_fingerprint
from services.evolution.pool_evolution_scheduler import proposal
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.registry.test_factor_rule import _sample_factor_rule_artifact
from services.research.alpha_replication.evolution_executor import execute_mutate
from services.research.alpha_replication.evolution_search import (
    RegistryVersionConflict,
    judge_child_out_of_sample,
    run_mutation_decision,
)


def _factor_parent():
    artifact = deepcopy(_sample_factor_rule_artifact())
    artifact["artifact_id"] = "parent"
    artifact["strategy_id"] = "strategy"
    artifact["version"] = "1.0.0"
    artifact["lineage"] = {
        "source_strategy_spec_id": "spec",
        "source_run_ids": ["demand"],
        "parent_registry_ids": [],
    }
    return artifact


def _passing_verdict(child_id="unbuilt-child-1", bt_id="unbuilt-bt-1"):
    child = {"artifact_id": child_id, "lineage": {"parent_registry_ids": ["parent"]}}
    gate = SimpleNamespace(
        get_family_trial_count=lambda _: 1,
        evaluate_candidate=lambda _: SimpleNamespace(
            passed=True,
            results=[
                SimpleNamespace(
                    criterion_id="real_backtest_validation",
                    details={
                        "backtest_run_id": bt_id,
                        "out_of_sample_sharpe_ratio": 2.5,
                        "deflated_sharpe_threshold": 1.0,
                        "failed_checks": [],
                    },
                )
            ],
        ),
    )
    return judge_child_out_of_sample(
        child, gate=gate, request_factory=lambda c: c, family_id="strategy"
    )


def _failing_verdict(child_id="unbuilt-child-1", bt_id="unbuilt-bt-1"):
    child = {"artifact_id": child_id, "lineage": {"parent_registry_ids": ["parent"]}}
    gate = SimpleNamespace(
        get_family_trial_count=lambda _: 1,
        evaluate_candidate=lambda _: SimpleNamespace(
            passed=False,
            results=[
                SimpleNamespace(
                    criterion_id="real_backtest_validation",
                    details={
                        "backtest_run_id": bt_id,
                        "out_of_sample_sharpe_ratio": 0.1,
                        "deflated_sharpe_threshold": 1.0,
                        "failed_checks": ["oos_sharpe_exceeds_deflated_threshold"],
                    },
                )
            ],
        ),
    )
    return judge_child_out_of_sample(
        child, gate=gate, request_factory=lambda c: c, family_id="strategy"
    )


def _export(root, files):
    root.mkdir(parents=True, exist_ok=True)
    return export(root, files)


def _run_cli(tmp_path, child_files=None, retire_files=None, pool_writer="pool-worker"):
    args = ["--tenant", TENANT, "--persona", PERSONA]
    if child_files is not None:
        args.extend(["--child", str(_export(tmp_path / "child", child_files))])
    if retire_files is not None:
        args.extend(["--retirement", str(_export(tmp_path / "retire", retire_files))])
    if pool_writer is not None:
        args.extend(["--pool-writer", pool_writer])
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "acceptance.discovery_evolution", *args],
        capture_output=True,
        text=True,
    )
    return proc.returncode, json.loads(proc.stdout)


def _assemble_generated_mutation_receipts(
    *,
    pass_slots,
    fail_slots,
    family_versions=None,
    conflict_attempts_by_slot=None,
    parent_version="1.0.0",
    initial_total_trials=0,
):
    parent = _factor_parent()
    parent["version"] = parent_version
    source = dict(demand_ref="demand", template_id="template", family_id="family", persona_id=PERSONA)
    entry = registry(parent, "original-bt", **source)
    entry["metadata"].update(source, execution_context="paper")
    member = dict(
        artifact_ref="parent",
        checksum=entry["checksum"],
        joined_at="2026-01-01T00:00:00Z",
        stage="active",
        baseline_ref="baseline",
        demand_ref="demand",
        risk_weight=1.0,
    )
    pool, pub = pool_and_publication(member, 1)
    if parent_version != "1.0.0":
        pub["members"][0]["version"] = parent_version
    history = dict(WHO, published={"1": pub})
    files = {"parent.json": {"entry": entry}, "pool.json": pool, "history.json": {"data": history}}

    body = proposal(pool, member, entry, "mutate", "week:2026-2")
    did = body["decision_id"]
    d = dict(body, decision_state="proposed", created_at=at(2), threshold_snapshots=[])
    scope = dict(
        WHO,
        artifact_id="parent",
        stage="paper",
        strategy_kind="factor_rule_v1",
        pool_member=member,
        pool_version=1,
    )
    gate = auto.evaluate_gate(d, SimpleNamespace(resolve=lambda _: scope))
    assert gate.eligible
    approval = auto.expected_binding_id(d)
    note = dict(
        gate.evidence(),
        at=at(3),
        decision_digest=auto.decision_digest(d),
        approval_decision_id=approval,
    )
    events = [dict(event="pool_evolution_proposed", proposal=body), dict(event="auto_gate_approved", **note)]
    d.update(
        approval_decision_id=approval,
        decision_state="executed",
        execution_result=dict(plane="research", status="succeeded", executed_at=at(10), execution_ref_id="run"),
        review_chain=[
            dict(
                step_type=step,
                actor_role="automated_gate",
                actor_id="evolution-auto-consumer",
                note=json.dumps(note, sort_keys=True),
                timestamp=at(i),
            )
            for i, step in enumerate(("reviewed", "approved"), 4)
        ]
        + [dict(actor_role="evolution_controller", actor_id=probe.WORKER, step_type="executed", timestamp=at(10))],
    )
    files["events.jsonl"] = events
    files["decision.json"] = d

    grant = build_execution_approval_body(d, content_digest=immutable_decision_fingerprint(d))
    subject = grant.pop("subject")
    grant.update(
        expires_at="2026-01-12T10:00:00Z",
        decision="approved",
        decision_state="decided",
        metadata=dict(subject=subject, approvals=[dict(actor_id="gate", actor_role="automated_gate")]),
        decided_at=at(3),
        actor_role="automated_gate",
        actor_id="gate",
    )
    files["approval.json"] = grant

    built_artifacts = {}
    slot_for_child = {}

    class GeneratorGate:
        def __init__(self):
            self.counts = {}
            self.initial_total_trials = initial_total_trials

        def get_family_trial_count(self, fam):
            return self.counts.get(fam, 0)

        def get_family_total_trial_count(self, fam):
            return self.initial_total_trials + sum(
                v for k, v in self.counts.items() if k == fam or k.startswith(fam + "@")
            )

        def evaluate_candidate(self, req):
            fam = req["family"]
            self.counts[fam] = self.counts.get(fam, 0) + 1
            slot = req["slot"]
            passed = slot not in fail_slots
            details = {
                "backtest_run_id": f"bt-slot-{slot}-attempt-{req['attempt']}",
                "out_of_sample_sharpe_ratio": 2.0 if passed else 0.1,
                "deflated_sharpe_threshold": 1.0,
                "failed_checks": [] if passed else ["oos_sharpe_exceeds_deflated_threshold"],
            }
            return SimpleNamespace(
                passed=passed,
                results=[SimpleNamespace(criterion_id="real_backtest_validation", details=details)],
            )

    attempts_by_slot = {}

    def request_factory(child):
        # child_id embeds hash of f"{did}#{slot}", detect slot sequentially
        slot = len(attempts_by_slot)
        for idx, prev in list(slot_for_child.items()):
            if prev == child["artifact_id"]:
                slot = idx
                break
        else:
            slot_for_child[slot] = child["artifact_id"]
        attempt = attempts_by_slot.get(slot, 0) + 1
        attempts_by_slot[slot] = attempt
        built_artifacts[slot] = deepcopy(child)
        return {"family": "strategy", "slot": slot, "attempt": attempt}

    conflict_limits = dict(conflict_attempts_by_slot or {})

    def register_child(child, verdict):
        slot = next(idx for idx, cid in slot_for_child.items() if cid == child["artifact_id"])
        if slot in pass_slots:
            if attempts_by_slot[slot] <= conflict_limits.get(slot, 0):
                raise RegistryVersionConflict("version taken")
            return child
        raise RegistryVersionConflict("version taken")

    evolution_result = run_mutation_decision(
        parent,
        decision_id=did,
        gate=GeneratorGate(),
        request_factory=request_factory,
        family_id="strategy",
        children=50,
        seed=19,
        register_child=register_child,
        family_versions=family_versions,
    )

    built_rows = [row for row in evolution_result["children"] if row["built"]]
    writebacks = []
    passed_ids = []
    for built_idx, row in enumerate(built_rows):
        slot = row["index"]
        child_art = built_artifacts[slot]
        verdict = row["verdict"]
        bt_id = verdict["backtest_run_id"]
        files[f"backtest-{built_idx}.json"] = dict(
            tenant_id=TENANT,
            decision_id=did,
            backtest_run_id=bt_id,
            status="completed",
            artifact_checksum=strategy_artifact_checksum(child_art),
            evaluation_digest="sha256:synthetic",
            gate_verdict=dict(admission_status="admitted", family_id="strategy") if verdict["passed"] else None,
        )
        if verdict["passed"]:
            passed_idx = len(passed_ids)
            files[f"child-{passed_idx}.json"] = {
                "entry": registry(child_art, bt_id, decision_id=did, out_of_sample_gate=verdict)
            }
            writebacks.append(dict(registry_id=child_art["artifact_id"], artifact_state="candidate", created_at=at(8)))
            passed_ids.append(child_art["artifact_id"])

    params = dict(
        tenant_id=TENANT,
        decision_id=did,
        action_type="mutate",
        work_item_id="task",
        target_artifact_id="parent",
        target_version=parent_version,
        pool_member=d["metadata"]["pool_member"],
    )
    files["run.json"] = dict(
        run_id="run",
        task_id="task",
        tenant_id=TENANT,
        created_by=probe.WORKER,
        status="completed",
        adapter="evolution_oos_gate",
        parameters=params,
        parent_run_id=None,
        input_refs=[{"type": "strategy_artifact", "id": "parent"}],
        created_at=at(6),
        completed_at=at(9),
        registry_writebacks=writebacks,
        outcome="candidate_created" if passed_ids else "no_candidate",
        candidate_artifact_id=passed_ids[-1] if passed_ids else None,
        parent_artifact_checksum=d["metadata"]["pool_member"]["checksum"],
        evolution_result=evolution_result,
        events=[
            dict(event_type="run_queued", actor=probe.WORKER, run_id="run", emitted_at=at(6), sequence_number=1),
            dict(
                event_type="run_completed",
                actor="research-orchestrator",
                run_id="run",
                emitted_at=at(9),
                sequence_number=2,
            ),
        ],
    )
    return files


def test_real_generator_mixed_batch_contract_and_cli_acceptance(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={1})
    children = files["run.json"]["evolution_result"]["children"]
    assert len(children) == 50
    assert children[0]["built"] is True and children[0]["registered"] is True
    assert set(children[0]) == {"index", "built", "mutation", "verdict", "registered", "version"}
    assert children[1]["built"] is True and children[1]["registered"] is False
    assert set(children[1]) == {"index", "built", "mutation", "verdict", "registered", "version"}
    for idx in range(2, 50):
        assert children[idx] == {"index": idx, "built": False, "error": "version_allocation_conflict"}

    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 0
    assert report["child_oos"]["status"] == "passed"
    assert report["child_oos"]["judged"] == 2
    assert report["child_oos"]["gate_passed"] == 1
    assert report["retirement"]["status"] == "passed"


def test_real_generator_rejected_child_with_version_conflicts_passes(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={0})
    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 0
    assert report["child_oos"]["status"] == "passed"
    assert report["child_oos"]["judged"] == 1
    assert report["child_oos"]["gate_passed"] == 0


def test_optional_lesson_context_allowed_on_built_only(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={1})
    files["run.json"]["evolution_result"]["children"][0].update(
        case_file_id="case-1",
        case_file_digest="sha256:abc",
        addresses_lessons={"lesson_ids": ["L-1"]},
    )
    assert probe.evaluate(_export(tmp_path / "built", files), TENANT, PERSONA, False)["status"] == "passed"

    files["run.json"]["evolution_result"]["children"][2]["case_file_id"] = "case-1"
    result = probe.evaluate(_export(tmp_path / "unbuilt", files), TENANT, PERSONA, False)
    assert result == {"status": "pending", "reason": "contradictory_unbuilt_child"}


@pytest.mark.parametrize(
    "mutation_mode",
    [
        "registered_only",
        "verdict_only",
        "registered_and_verdict",
    ],
)
def test_cli_rejects_unbuilt_counterexamples_on_mutate_false_sample(tmp_path, mutation_mode):
    retire = sample("retire")
    rc_base, base_report = _run_cli(tmp_path / "base", sample("mutate", False), retire)
    assert rc_base == 0
    assert base_report["child_oos"]["judged"] == 1
    assert base_report["child_oos"]["gate_passed"] == 0

    files = sample("mutate", False)
    slot = files["run.json"]["evolution_result"]["children"][1]
    assert slot == {"index": 1, "built": False, "error": "version_allocation_conflict"}
    if mutation_mode in ("registered_only", "registered_and_verdict"):
        slot["registered"] = True
    if mutation_mode in ("verdict_only", "registered_and_verdict"):
        slot["verdict"] = _passing_verdict()

    rc, report = _run_cli(tmp_path / mutation_mode, files, retire)
    assert rc == 1
    assert report["child_oos"] == {"status": "pending", "reason": "contradictory_unbuilt_child"}
    assert report["retirement"]["status"] == "passed"


@pytest.mark.parametrize("passed", [False, True])
@pytest.mark.parametrize(
    "extra_fields",
    [
        {"registered": False},
        {"registered": None},
        {"registered": True},
        {"verdict": _passing_verdict()},
        {"verdict": _failing_verdict()},
        {"verdict": None},
        {"version": "1.2.0"},
        {"mutation": {"kind": "mutate", "operator": "change_window"}},
        {"case_file_id": "cf-1"},
        {"addresses_lessons": {"none_applicable": True, "reason": "secret-leak-token"}},
    ],
)
def test_unbuilt_child_forbids_any_contradictory_field_and_never_leaks(tmp_path, capsys, passed, extra_fields):
    files = sample("mutate", passed)
    files["run.json"]["evolution_result"]["children"][1].update(extra_fields)
    rc = probe.main([
        "--tenant", TENANT,
        "--persona", PERSONA,
        "--child", str(_export(tmp_path / "child", files)),
        "--retirement", str(_export(tmp_path / "retire", sample("retire"))),
        "--pool-writer", "pool-worker",
    ])
    output = capsys.readouterr().out
    report = json.loads(output)
    assert rc == 1
    assert report["child_oos"] == {"status": "pending", "reason": "contradictory_unbuilt_child"}
    assert "secret-leak-token" not in output


def test_real_generator_unbuilt_slot_contradiction_rejected(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={1})
    files["run.json"]["evolution_result"]["children"][2]["registered"] = True
    files["run.json"]["evolution_result"]["children"][2]["verdict"] = _passing_verdict()
    result = probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False)
    assert result == {"status": "pending", "reason": "contradictory_unbuilt_child"}


def test_unbuilt_error_must_be_non_empty_identifier(tmp_path):
    files = sample("mutate", False)
    del files["run.json"]["evolution_result"]["children"][1]["error"]
    assert probe.evaluate(_export(tmp_path / "missing", files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "missing_or_malformed_receipt",
    }
    for bad_error, expected in [("", "missing_identifier"), ("   ", "missing_identifier"), (None, "missing_identifier")]:
        f = sample("mutate", False)
        f["run.json"]["evolution_result"]["children"][1]["error"] = bad_error
        assert probe.evaluate(_export(tmp_path / f"bad_{repr(bad_error)}", f), TENANT, PERSONA, False) == {
            "status": "pending",
            "reason": expected,
        }


@pytest.mark.parametrize(
    "mutator,expected_reason",
    [
        (lambda rows: rows[0].__setitem__("error", "version_allocation_conflict"), "contradictory_built_child"),
        (lambda rows: rows[0].__setitem__("error", None), "contradictory_built_child"),
        (lambda rows: rows[0].__setitem__("registered", False), "mismatch_registered"),
        (lambda rows: rows[0].__setitem__("mutation", "bad"), "invalid_mutation_descriptor"),
        (lambda rows: rows[0].__setitem__("mutation", {"kind": "retrain"}), "invalid_mutation_descriptor"),
        (lambda rows: rows[0].__setitem__("version", "1.0.0"), "duplicate_child_version"),
        (lambda rows: rows[0].__setitem__("built", 1), "mismatch_built"),
        (lambda rows: rows[0].__setitem__("built", "true"), "mismatch_built"),
        (lambda rows: rows.__setitem__(0, None), "malformed_child_entry"),
        (lambda rows: rows[0].__setitem__("verdict", "bad"), "missing_verdict"),
        (lambda rows: rows[0]["verdict"].__setitem__("passed", 1), "missing_verdict"),
    ],
)
def test_built_child_mutual_exclusion_and_shape_checks(tmp_path, mutator, expected_reason):
    files = sample("mutate", True)
    rows = files["run.json"]["evolution_result"]["children"]
    mutator(rows)
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": expected_reason,
    }


def test_built_rejected_child_cannot_claim_registered_true(tmp_path):
    files = sample("mutate", False)
    files["run.json"]["evolution_result"]["children"][0]["registered"] = True
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "mismatch_registered",
    }


def test_duplicate_sibling_versions_rejected(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={1})
    rows = files["run.json"]["evolution_result"]["children"]
    rows[1]["version"] = rows[0]["version"]
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "duplicate_child_version",
    }


@pytest.mark.parametrize(
    "passed_list",
    [
        ["child", "unbuilt-child-1"],
        [],
        ["unbuilt-child-1"],
    ],
)
def test_mismatched_passed_list_rejected(tmp_path, passed_list):
    files = sample("mutate", True)
    files["run.json"]["evolution_result"]["passed"] = passed_list
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "mismatch_passed",
    }


def test_mismatched_passed_order_rejected(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots={0, 1}, fail_slots=set())
    files["run.json"]["evolution_result"]["passed"].reverse()
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "mismatch_passed",
    }


def test_mismatched_writebacks_and_candidate_rejected(tmp_path):
    files = sample("mutate", True)
    files["run.json"]["registry_writebacks"][0]["artifact_state"] = "approved"
    assert probe.evaluate(_export(tmp_path / "state", files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "inconsistent_registration",
    }
    files = sample("mutate", True)
    files["run.json"]["candidate_artifact_id"] = "other-child"
    assert probe.evaluate(_export(tmp_path / "cand", files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "inconsistent_registration",
    }


@pytest.mark.parametrize("size", [0, 1, 49, 51])
def test_incomplete_or_oversized_batches_rejected(tmp_path, size):
    files = sample("mutate", True)
    rows = files["run.json"]["evolution_result"]["children"]
    if size < len(rows):
        del rows[size:]
    else:
        rows.append({"index": 50, "built": False, "error": "version_allocation_conflict"})
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "incomplete_mutation_search",
    }


def test_out_of_order_index_and_all_unbuilt_rejected(tmp_path):
    files = sample("mutate", True)
    files["run.json"]["evolution_result"]["children"][1]["index"] = 2
    assert probe.evaluate(_export(tmp_path / "idx", files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "mismatch_index",
    }

    files = sample("mutate", False)
    files["run.json"]["evolution_result"]["children"][0] = {
        "index": 0,
        "built": False,
        "error": "version_allocation_conflict",
    }
    assert probe.evaluate(_export(tmp_path / "all_unbuilt", files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "no_child_built",
    }


@pytest.mark.parametrize("action", ["retrain", "mutate"])
@pytest.mark.parametrize("passed", [False, True])
def test_cli_positive_regressions_for_retrain_mutate_and_retire(tmp_path, action, passed):
    rc, report = _run_cli(tmp_path, sample(action, passed), sample("retire"))
    assert rc == 0
    assert report["child_oos"]["status"] == "passed"
    assert report["child_oos"]["gate_passed"] == int(passed)
    assert report["retirement"]["status"] == "passed"
    assert report["retirement"]["removed"] == "parent"


def test_cli_rejects_invalid_rejected_child_version_on_mutate_false_sample(tmp_path):
    files = sample("mutate", False)
    files["run.json"]["evolution_result"]["children"][0]["version"] = "invalid"
    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 1
    assert report["child_oos"] == {"status": "pending", "reason": "invalid_child_version"}
    assert report["retirement"]["status"] == "passed"


def test_cli_rejects_out_of_order_rejected_before_registered_child_version(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots={1}, fail_slots={0})
    rows = files["run.json"]["evolution_result"]["children"]
    assert (rows[0]["version"], rows[1]["version"]) == ("1.1.0", "1.2.0")

    rc_base, base_report = _run_cli(tmp_path / "base", files, sample("retire"))
    assert rc_base == 0
    assert base_report["child_oos"]["status"] == "passed"
    assert base_report["child_oos"]["judged"] == 2
    assert base_report["child_oos"]["gate_passed"] == 1

    rows[0]["version"] = "1.3.0"
    rc, report = _run_cli(tmp_path / "inverted", files, sample("retire"))
    assert rc == 1
    assert report["child_oos"] == {"status": "pending", "reason": "invalid_child_version"}
    assert report["retirement"]["status"] == "passed"


def test_cli_rejects_numeric_downgrade_from_double_digit_minor(tmp_path):
    files = _assemble_generated_mutation_receipts(
        pass_slots={1},
        fail_slots={0},
        family_versions=lambda: ["1.7.0"],
    )
    rows = files["run.json"]["evolution_result"]["children"]
    assert (rows[0]["version"], rows[1]["version"]) == ("1.8.0", "1.9.0")
    rows[0]["version"] = "1.10.0"

    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 1
    assert report["child_oos"] == {"status": "pending", "reason": "invalid_child_version"}
    assert report["retirement"]["status"] == "passed"


def test_cli_accepts_legal_conflict_skips_and_double_digit_minor_progression(tmp_path):
    files = _assemble_generated_mutation_receipts(
        pass_slots={0, 3},
        fail_slots={1, 4},
        family_versions=lambda: ["1.1.0", "1.2.0"],
        conflict_attempts_by_slot={0: 1},
    )
    rows = files["run.json"]["evolution_result"]["children"]
    built_versions = [row["version"] for row in rows if row["built"]]
    assert built_versions == ["1.4.0", "1.5.0", "1.9.0", "1.10.0"]
    assert rows[2] == {"index": 2, "built": False, "error": "version_allocation_conflict"}

    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 0
    assert report["child_oos"]["status"] == "passed"
    assert report["child_oos"]["judged"] == 4
    assert report["child_oos"]["gate_passed"] == 2
    assert report["retirement"]["status"] == "passed"


def test_cli_accepts_legal_major_version_jump_from_family_versions(tmp_path):
    files = _assemble_generated_mutation_receipts(
        pass_slots={0},
        fail_slots={1},
        family_versions=lambda: ["2.0.0"],
    )
    rows = files["run.json"]["evolution_result"]["children"]
    assert [row["version"] for row in rows if row["built"]] == ["2.1.0", "2.2.0"]

    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 0
    assert report["child_oos"]["status"] == "passed"
    assert report["child_oos"]["judged"] == 2
    assert report["child_oos"]["gate_passed"] == 1
    assert report["retirement"]["status"] == "passed"


@pytest.mark.parametrize(
    "bad_version,expected_reason",
    [
        ("invalid", "invalid_child_version"),
        ("1.1", "invalid_child_version"),
        ("1.1.0.0", "invalid_child_version"),
        ("v1.1.0", "invalid_child_version"),
        ("1.01.0", "invalid_child_version"),
        ("1.1.0-rc1", "invalid_child_version"),
        ("+1.1.0", "invalid_child_version"),
        ("-1.1.0", "invalid_child_version"),
        ("1.1_0.0", "invalid_child_version"),
        ("\u0661.\u0661.\u0660", "invalid_child_version"),
        ("1.0.1", "invalid_child_version"),
        ("1.1.1", "invalid_child_version"),
        ("2.0.0", "invalid_child_version"),
        ("0.9.0", "invalid_child_version"),
        ("", "missing_identifier"),
        ("   ", "missing_identifier"),
        (None, "missing_identifier"),
        (110, "missing_identifier"),
    ],
)
def test_rejected_built_child_version_format_and_allocator_bounds(tmp_path, bad_version, expected_reason):
    files = sample("mutate", False)
    files["run.json"]["evolution_result"]["children"][0]["version"] = bad_version
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": expected_reason,
    }


def test_child_version_compared_against_parent_minor_and_patch(tmp_path):
    files = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={0}, parent_version="1.2.3")
    rows = files["run.json"]["evolution_result"]["children"]
    assert rows[0]["version"] == "1.3.0"
    assert probe.evaluate(_export(tmp_path / "valid", files), TENANT, PERSONA, False)["status"] == "passed"

    for bad_child in ("1.1.0", "1.2.0", "1.2.4"):
        bad = deepcopy(files)
        bad["run.json"]["evolution_result"]["children"][0]["version"] = bad_child
        assert probe.evaluate(_export(tmp_path / f"bad_{bad_child}", bad), TENANT, PERSONA, False) == {
            "status": "pending",
            "reason": "invalid_child_version",
        }

    bad_parent = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={0}, parent_version="1.02.3")
    assert probe.evaluate(_export(tmp_path / "bad_parent", bad_parent), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "invalid_parent_version",
    }


def test_version_conflict_retries_matches_official_allocator_contract():
    default_retries = inspect.signature(run_mutation_decision).parameters["max_version_retries"].default
    assert probe.VERSION_CONFLICT_RETRIES == max(1, default_retries)
    assert "max_version_retries" not in inspect.signature(execute_mutate).parameters


def test_cli_leading_conflict_enforces_version_floor_and_allows_skips_and_major_jump(tmp_path):
    retire = sample("retire")
    files = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={1})
    rows = files["run.json"]["evolution_result"]["children"]
    assert rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    assert rows[1]["built"] is True and rows[1]["version"] == "1.4.0"

    rc_valid, valid_report = _run_cli(tmp_path / "valid", files, retire)
    assert rc_valid == 0
    assert valid_report["child_oos"]["status"] == "passed"
    assert valid_report["child_oos"]["judged"] == 1
    assert valid_report["child_oos"]["gate_passed"] == 0
    assert valid_report["retirement"]["status"] == "passed"

    for bad_version in ("1.1.0", "1.2.0", "1.3.0"):
        bad = deepcopy(files)
        bad["run.json"]["evolution_result"]["children"][1]["version"] = bad_version
        rc_bad, bad_report = _run_cli(tmp_path / f"bad_{bad_version}", bad, retire)
        assert rc_bad == 1
        assert bad_report["child_oos"] == {"status": "pending", "reason": "invalid_child_version"}
        assert bad_report["retirement"]["status"] == "passed"

    skipped = _assemble_generated_mutation_receipts(
        pass_slots=set(),
        fail_slots={1},
        family_versions=lambda: ["1.2.0"],
    )
    skipped_rows = skipped["run.json"]["evolution_result"]["children"]
    assert skipped_rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    assert skipped_rows[1]["version"] == "1.6.0"
    rc_skip, skip_report = _run_cli(tmp_path / "skip", skipped, retire)
    assert rc_skip == 0
    assert skip_report["child_oos"]["status"] == "passed"
    assert skip_report["child_oos"]["judged"] == 1

    calls = 0

    def jump_after_leading_conflict():
        nonlocal calls
        calls += 1
        return [] if calls <= 3 else ["2.0.0"]

    jumped = _assemble_generated_mutation_receipts(
        pass_slots=set(),
        fail_slots={1},
        family_versions=jump_after_leading_conflict,
    )
    jumped_rows = jumped["run.json"]["evolution_result"]["children"]
    assert jumped_rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    assert jumped_rows[1]["version"] == "2.1.0"
    rc_jump, jump_report = _run_cli(tmp_path / "jump", jumped, retire)
    assert rc_jump == 0
    assert jump_report["child_oos"]["status"] == "passed"
    assert jump_report["child_oos"]["judged"] == 1


def test_cli_mid_batch_conflict_enforces_version_floor_and_allows_skips_and_major_jump(tmp_path):
    retire = sample("retire")
    files = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={2})
    rows = files["run.json"]["evolution_result"]["children"]
    assert rows[0]["built"] is True and rows[0]["version"] == "1.1.0"
    assert rows[1] == {"index": 1, "built": False, "error": "version_allocation_conflict"}
    assert rows[2]["built"] is True and rows[2]["version"] == "1.5.0"

    rc_valid, valid_report = _run_cli(tmp_path / "valid", files, retire)
    assert rc_valid == 0
    assert valid_report["child_oos"]["status"] == "passed"
    assert valid_report["child_oos"]["judged"] == 2
    assert valid_report["child_oos"]["gate_passed"] == 1
    assert valid_report["retirement"]["status"] == "passed"

    for bad_version in ("1.2.0", "1.3.0", "1.4.0"):
        bad = deepcopy(files)
        bad["run.json"]["evolution_result"]["children"][2]["version"] = bad_version
        rc_bad, bad_report = _run_cli(tmp_path / f"bad_{bad_version}", bad, retire)
        assert rc_bad == 1
        assert bad_report["child_oos"] == {"status": "pending", "reason": "invalid_child_version"}
        assert bad_report["retirement"]["status"] == "passed"

    calls = 0

    def jump_after_mid_conflict():
        nonlocal calls
        calls += 1
        return [] if calls <= 4 else ["2.0.0"]

    jumped = _assemble_generated_mutation_receipts(
        pass_slots={0},
        fail_slots={2},
        family_versions=jump_after_mid_conflict,
    )
    jumped_rows = jumped["run.json"]["evolution_result"]["children"]
    assert jumped_rows[0]["version"] == "1.1.0"
    assert jumped_rows[1] == {"index": 1, "built": False, "error": "version_allocation_conflict"}
    assert jumped_rows[2]["version"] == "2.1.0"
    rc_jump, jump_report = _run_cli(tmp_path / "jump", jumped, retire)
    assert rc_jump == 0
    assert jump_report["child_oos"]["status"] == "passed"
    assert jump_report["child_oos"]["judged"] == 2
    assert jump_report["child_oos"]["gate_passed"] == 1


def test_consecutive_conflicts_and_nonzero_parent_patch_accumulate_floor(tmp_path):
    consecutive = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={2})
    c_rows = consecutive["run.json"]["evolution_result"]["children"]
    assert c_rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    assert c_rows[1] == {"index": 1, "built": False, "error": "version_allocation_conflict"}
    assert c_rows[2]["built"] is True and c_rows[2]["version"] == "1.7.0"
    assert probe.evaluate(_export(tmp_path / "consec_valid", consecutive), TENANT, PERSONA, False)["status"] == "passed"

    for bad_version in ("1.4.0", "1.6.0"):
        bad = deepcopy(consecutive)
        bad["run.json"]["evolution_result"]["children"][2]["version"] = bad_version
        assert probe.evaluate(_export(tmp_path / f"consec_bad_{bad_version}", bad), TENANT, PERSONA, False) == {
            "status": "pending",
            "reason": "invalid_child_version",
        }

    nonzero = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={1}, parent_version="1.2.3")
    n_rows = nonzero["run.json"]["evolution_result"]["children"]
    assert n_rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    assert n_rows[1]["built"] is True and n_rows[1]["version"] == "1.6.0"
    assert probe.evaluate(_export(tmp_path / "nonzero_valid", nonzero), TENANT, PERSONA, False)["status"] == "passed"

    bad_nonzero = deepcopy(nonzero)
    bad_nonzero["run.json"]["evolution_result"]["children"][1]["version"] = "1.5.0"
    assert probe.evaluate(_export(tmp_path / "nonzero_bad", bad_nonzero), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "invalid_child_version",
    }


def test_non_conflict_build_error_preserves_version_floor(tmp_path):
    retire = sample("retire")

    leading = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={1})
    l_rows = leading["run.json"]["evolution_result"]["children"]
    l_rows[0]["error"] = "structural child failed artifact validation: bad"
    l_rows[1]["version"] = "1.1.0"
    rc_l, rep_l = _run_cli(tmp_path / "leading_non_conflict", leading, retire)
    assert rc_l == 0
    assert rep_l["child_oos"]["status"] == "passed"
    assert rep_l["child_oos"]["judged"] == 1

    mid = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={2})
    m_rows = mid["run.json"]["evolution_result"]["children"]
    m_rows[1]["error"] = "structural child failed artifact validation: bad"
    m_rows[2]["version"] = "1.2.0"
    rc_m, rep_m = _run_cli(tmp_path / "mid_non_conflict", mid, retire)
    assert rc_m == 0
    assert rep_m["child_oos"]["status"] == "passed"
    assert rep_m["child_oos"]["judged"] == 2

    mixed = _assemble_generated_mutation_receipts(pass_slots=set(), fail_slots={2})
    x_rows = mixed["run.json"]["evolution_result"]["children"]
    assert x_rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    x_rows[1]["error"] = "structural child failed artifact validation: bad"
    x_rows[2]["version"] = "1.4.0"
    assert probe.evaluate(_export(tmp_path / "mixed_valid", mixed), TENANT, PERSONA, False)["status"] == "passed"

    mixed_bad = deepcopy(mixed)
    mixed_bad["run.json"]["evolution_result"]["children"][2]["version"] = "1.3.0"
    assert probe.evaluate(_export(tmp_path / "mixed_bad", mixed_bad), TENANT, PERSONA, False) == {
        "status": "pending",
        "reason": "invalid_child_version",
    }


def test_real_generator_early_family_tried_short_batches_rejected_by_cli(tmp_path):
    retire = sample("retire")

    leading = _assemble_generated_mutation_receipts(
        pass_slots={0}, fail_slots=set(), initial_total_trials=500
    )
    leading_result = leading["run.json"]["evolution_result"]
    assert leading_result["children"] == [{"index": 0, "built": False, "error": "family_tried"}]
    assert leading_result["passed"] == []
    rc_lead, rep_lead = _run_cli(tmp_path / "early_leading", leading, retire)
    assert rc_lead == 1
    assert rep_lead["child_oos"] == {"status": "pending", "reason": "incomplete_mutation_search"}
    assert rep_lead["retirement"]["status"] == "passed"

    mid = _assemble_generated_mutation_receipts(
        pass_slots={0}, fail_slots=set(), initial_total_trials=499
    )
    mid_rows = mid["run.json"]["evolution_result"]["children"]
    assert len(mid_rows) == 2
    assert mid_rows[0]["built"] is True
    assert mid_rows[1] == {"index": 1, "built": False, "error": "family_tried"}
    rc_mid, rep_mid = _run_cli(tmp_path / "early_mid", mid, retire)
    assert rc_mid == 1
    assert rep_mid["child_oos"] == {"status": "pending", "reason": "incomplete_mutation_search"}
    assert rep_mid["retirement"]["status"] == "passed"


@pytest.mark.parametrize("pass_slots,fail_slots", [({1}, set()), (set(), {1})])
def test_cli_rejects_leading_family_tried_with_subsequent_rows(tmp_path, pass_slots, fail_slots):
    files = _assemble_generated_mutation_receipts(pass_slots=pass_slots, fail_slots=fail_slots)
    files["run.json"]["evolution_result"]["children"][0]["error"] = "family_tried"
    rc, report = _run_cli(tmp_path, files, sample("retire"))
    assert rc == 1
    assert report["child_oos"] == {"status": "pending", "reason": "family_tried_not_terminal"}
    assert report["retirement"]["status"] == "passed"


def test_cli_rejects_mid_batch_family_tried_followed_by_built_or_unbuilt_rows(tmp_path):
    retire = sample("retire")

    mid_fail = _assemble_generated_mutation_receipts(pass_slots={0}, fail_slots={2})
    mid_fail["run.json"]["evolution_result"]["children"][1]["error"] = "family_tried"
    rc_fail, rep_fail = _run_cli(tmp_path / "mid_fail", mid_fail, retire)
    assert rc_fail == 1
    assert rep_fail["child_oos"] == {"status": "pending", "reason": "family_tried_not_terminal"}
    assert rep_fail["retirement"]["status"] == "passed"

    mid_pass = _assemble_generated_mutation_receipts(pass_slots={2}, fail_slots={0})
    mid_pass["run.json"]["evolution_result"]["children"][1]["error"] = "family_tried"
    rc_pass, rep_pass = _run_cli(tmp_path / "mid_pass", mid_pass, retire)
    assert rc_pass == 1
    assert rep_pass["child_oos"] == {"status": "pending", "reason": "family_tried_not_terminal"}
    assert rep_pass["retirement"]["status"] == "passed"

    for passed in (False, True):
        unbuilt_tail = sample("mutate", passed)
        unbuilt_tail["run.json"]["evolution_result"]["children"][1]["error"] = "family_tried"
        rc_tail, rep_tail = _run_cli(tmp_path / f"unbuilt_tail_{passed}", unbuilt_tail, retire)
        assert rc_tail == 1
        assert rep_tail["child_oos"] == {"status": "pending", "reason": "family_tried_not_terminal"}
        assert rep_tail["retirement"]["status"] == "passed"

    penultimate = sample("mutate", True)
    penultimate_rows = penultimate["run.json"]["evolution_result"]["children"]
    penultimate_rows[48]["error"] = "family_tried"
    penultimate_rows[49]["error"] = "family_tried"
    rc_pen, rep_pen = _run_cli(tmp_path / "penultimate", penultimate, retire)
    assert rc_pen == 1
    assert rep_pen["child_oos"] == {"status": "pending", "reason": "family_tried_not_terminal"}
    assert rep_pen["retirement"]["status"] == "passed"


def test_cli_accepts_terminal_family_tried_at_last_slot_and_rejects_all_unbuilt(tmp_path):
    retire = sample("retire")

    pass_term = _assemble_generated_mutation_receipts(
        pass_slots={0}, fail_slots=set(), initial_total_trials=355
    )
    pass_rows = pass_term["run.json"]["evolution_result"]["children"]
    assert len(pass_rows) == 50
    assert pass_rows[0]["built"] is True and pass_rows[0]["registered"] is True
    assert pass_rows[49] == {"index": 49, "built": False, "error": "family_tried"}
    rc_p, rep_p = _run_cli(tmp_path / "pass_term", pass_term, retire)
    assert rc_p == 0
    assert rep_p["child_oos"]["status"] == "passed"
    assert rep_p["child_oos"]["judged"] == 1
    assert rep_p["child_oos"]["gate_passed"] == 1
    assert rep_p["retirement"]["status"] == "passed"

    fail_term = _assemble_generated_mutation_receipts(
        pass_slots=set(), fail_slots={0}, initial_total_trials=355
    )
    fail_rows = fail_term["run.json"]["evolution_result"]["children"]
    assert len(fail_rows) == 50
    assert fail_rows[0]["built"] is True and fail_rows[0]["registered"] is False
    assert fail_rows[49] == {"index": 49, "built": False, "error": "family_tried"}
    rc_f, rep_f = _run_cli(tmp_path / "fail_term", fail_term, retire)
    assert rc_f == 0
    assert rep_f["child_oos"]["status"] == "passed"
    assert rep_f["child_oos"]["judged"] == 1
    assert rep_f["child_oos"]["gate_passed"] == 0
    assert rep_f["retirement"]["status"] == "passed"

    all_unbuilt = sample("mutate", False)
    all_unbuilt_rows = all_unbuilt["run.json"]["evolution_result"]["children"]
    all_unbuilt_rows[0] = {"index": 0, "built": False, "error": "version_allocation_conflict"}
    all_unbuilt_rows[49] = {"index": 49, "built": False, "error": "family_tried"}
    rc_u, rep_u = _run_cli(tmp_path / "all_unbuilt_term", all_unbuilt, retire)
    assert rc_u == 1
    assert rep_u["child_oos"] == {"status": "pending", "reason": "no_child_built"}
    assert rep_u["retirement"]["status"] == "passed"


def test_cli_accepts_general_build_error_version_conflict_and_terminal_family_tried(tmp_path):
    retire = sample("retire")

    rejected = _assemble_generated_mutation_receipts(
        pass_slots=set(), fail_slots={2}, initial_total_trials=355
    )
    r_rows = rejected["run.json"]["evolution_result"]["children"]
    assert len(r_rows) == 50
    assert r_rows[0] == {"index": 0, "built": False, "error": "version_allocation_conflict"}
    assert r_rows[1] == {"index": 1, "built": False, "error": "version_allocation_conflict"}
    assert r_rows[2]["built"] is True and r_rows[2]["version"] == "1.7.0"
    assert r_rows[49] == {"index": 49, "built": False, "error": "family_tried"}

    r_rows[1]["error"] = "structural child failed artifact validation: bad"
    r_rows[2]["version"] = "1.4.0"
    rc_r, rep_r = _run_cli(tmp_path / "rejected_mixed", rejected, retire)
    assert rc_r == 0
    assert rep_r["child_oos"]["status"] == "passed"
    assert rep_r["child_oos"]["judged"] == 1
    assert rep_r["child_oos"]["gate_passed"] == 0
    assert rep_r["retirement"]["status"] == "passed"

    passing = _assemble_generated_mutation_receipts(
        pass_slots={2}, fail_slots=set(), initial_total_trials=355
    )
    p_rows = passing["run.json"]["evolution_result"]["children"]
    assert len(p_rows) == 50
    assert p_rows[49] == {"index": 49, "built": False, "error": "family_tried"}
    p_rows[1]["error"] = "structural child failed artifact validation: bad"
    rc_p, rep_p = _run_cli(tmp_path / "passing_mixed", passing, retire)
    assert rc_p == 0
    assert rep_p["child_oos"]["status"] == "passed"
    assert rep_p["child_oos"]["judged"] == 1
    assert rep_p["child_oos"]["gate_passed"] == 1
    assert rep_p["retirement"]["status"] == "passed"
