from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import task_machine
from task_machine import DispatchReason, TaskAction, TaskState, TransitionError


class DispatchReasonTests(unittest.TestCase):
    def test_collision_disposition_requires_and_preserves_blocked_lifecycle(self):
        for status in TaskState:
            if status == TaskState.BLOCKED:
                self.assertEqual(task_machine.transition(status.value, "reconcile_collision"), TaskState.BLOCKED)
            else:
                with self.assertRaises(TransitionError):
                    task_machine.transition(status.value, "reconcile_collision")

    def test_review_by_reviewer(self) -> None:
        self.assertEqual(
            task_machine.dispatch_reason("review", is_owner=False, is_reviewer=True, deps_satisfied=True),
            DispatchReason.REVIEW_READY,
        )

    def test_review_by_non_reviewer_is_none(self) -> None:
        self.assertIsNone(
            task_machine.dispatch_reason("review", is_owner=True, is_reviewer=False, deps_satisfied=True)
        )

    def test_review_approved_by_owner_finalize(self) -> None:
        self.assertEqual(
            task_machine.dispatch_reason("review_approved", is_owner=True, is_reviewer=False, deps_satisfied=True),
            DispatchReason.OWNED_FINALIZE,
        )

    def test_in_progress_owner_deps_ok(self) -> None:
        self.assertEqual(
            task_machine.dispatch_reason("in_progress", is_owner=True, is_reviewer=False, deps_satisfied=True),
            DispatchReason.OWNED_IN_PROGRESS,
        )

    def test_in_progress_owner_deps_unmet_is_none(self) -> None:
        self.assertIsNone(
            task_machine.dispatch_reason("in_progress", is_owner=True, is_reviewer=False, deps_satisfied=False)
        )

    def test_todo_owner_deps_ok(self) -> None:
        self.assertEqual(
            task_machine.dispatch_reason("todo", is_owner=True, is_reviewer=False, deps_satisfied=True),
            DispatchReason.OWNED_READY,
        )

    def test_todo_non_owner_is_none(self) -> None:
        self.assertIsNone(
            task_machine.dispatch_reason("todo", is_owner=False, is_reviewer=True, deps_satisfied=True)
        )

    def test_blocked_is_none(self) -> None:
        self.assertIsNone(
            task_machine.dispatch_reason("blocked", is_owner=True, is_reviewer=True, deps_satisfied=True)
        )

    def test_case_insensitive_status(self) -> None:
        self.assertEqual(
            task_machine.dispatch_reason("REVIEW", is_owner=False, is_reviewer=True, deps_satisfied=True),
            DispatchReason.REVIEW_READY,
        )


class DeliveryBindingTests(unittest.TestCase):
    def test_pull_request_binding_requires_exact_identity(self) -> None:
        task = {
            "id": "TASK-1",
            "generation": 2,
            "delivery_binding": {
                "kind": "pull_request",
                "pr": 42,
                "head_sha": "a" * 40,
                "head_branch": "task/TASK-1",
                "base": "dev",
                "base_sha": "b" * 40,
                "required_merge_method": "MERGE",
                "evidence_manifest": {
                    "path": "docs/evidence/TASK-1/evidence.json",
                    "blob_sha": "c" * 40,
                },
            },
        }
        self.assertTrue(task_machine.delivery_binding_is_current(task))
        self.assertEqual(
            task_machine.delivery_binding_digest(task),
            task_machine.delivery_binding_digest(task),
        )
        task["delivery_binding"]["head_sha"] = "short"
        self.assertFalse(task_machine.delivery_binding_is_current(task))
        self.assertIsNone(task_machine.delivery_binding_digest(task))

    def test_pull_request_binding_rejects_legacy_identity_without_admission(self) -> None:
        task = {
            "id": "TASK-1",
            "delivery_binding": {
                "kind": "pull_request",
                "pr": 42,
                "head_sha": "a" * 40,
                "head_branch": "task/TASK-1",
                "base": "dev",
            },
        }
        self.assertFalse(task_machine.delivery_binding_is_current(task))

    def test_artifact_binding_is_invalidated_by_contract_change(self) -> None:
        task = {
            "id": "TASK-2",
            "generation": 3,
            "artifacts": ["src/a.py"],
            "acceptance": ["test passes"],
        }
        contract = task_machine.delivery_contract_payload(task)
        task["delivery_binding"] = {
            "kind": "artifact_contract",
            **contract,
            "contract_sha256": task_machine._canonical_json_sha256(contract),
        }
        self.assertTrue(task_machine.delivery_binding_is_current(task))
        task["artifacts"] = ["src/b.py"]
        self.assertFalse(task_machine.delivery_binding_is_current(task))

    def test_artifact_binding_survives_reassignment_generation_bump(self) -> None:
        task = {
            "id": "TASK-3",
            "generation": 1,
            "artifacts": ["src/a.py"],
            "acceptance": ["test passes"],
        }
        contract = task_machine.delivery_contract_payload(task)
        task["delivery_binding"] = {
            "kind": "artifact_contract",
            **contract,
            "contract_sha256": task_machine._canonical_json_sha256(contract),
        }
        self.assertTrue(task_machine.delivery_binding_is_current(task))
        task["generation"] = 2
        self.assertTrue(
            task_machine.delivery_binding_is_current(task),
            "a reassignment that only bumps the assignment generation must not "
            "invalidate an otherwise-unchanged artifact delivery",
        )
        self.assertIsNotNone(task_machine.delivery_binding_digest(task))
        self.assertNotIn("generation", contract)
        self.assertNotIn("task_generation", contract)


class StateTableTests(unittest.TestCase):
    def test_coerce_known(self) -> None:
        self.assertEqual(task_machine.coerce_state("in_progress"), TaskState.IN_PROGRESS)
        self.assertEqual(task_machine.coerce_state("REVIEW"), TaskState.REVIEW)

    def test_coerce_unknown_is_none(self) -> None:
        self.assertIsNone(task_machine.coerce_state("bogus"))

    def test_core_transitions_present(self) -> None:
        self.assertEqual(task_machine.TRANSITIONS[(TaskState.TODO, "dispatch")], TaskState.IN_PROGRESS)
        self.assertEqual(task_machine.TRANSITIONS[(TaskState.REVIEW, "approve")], TaskState.REVIEW_APPROVED)
        self.assertEqual(task_machine.TRANSITIONS[(TaskState.REVIEW, "reject")], TaskState.IN_PROGRESS)
        self.assertEqual(task_machine.TRANSITIONS[(TaskState.REVIEW_APPROVED, "finalize")], TaskState.DONE)

    def test_canonical_command_lifecycle(self) -> None:
        self.assertEqual(task_machine.transition("todo", "start"), TaskState.IN_PROGRESS)
        self.assertEqual(task_machine.transition("in_progress", "progress"), TaskState.IN_PROGRESS)
        self.assertEqual(task_machine.transition("in_progress", "handoff"), TaskState.REVIEW)
        self.assertEqual(task_machine.transition("review", "approve"), TaskState.REVIEW_APPROVED)
        self.assertEqual(task_machine.transition("review", "reopen"), TaskState.IN_PROGRESS)
        self.assertEqual(task_machine.transition("review_approved", "done"), TaskState.DONE)

    def test_blocked_reopen_returns_to_implementation(self) -> None:
        self.assertEqual(task_machine.transition("blocked", "reopen"), TaskState.IN_PROGRESS)

    def test_blocked_reviewed_integration_may_resume_without_reopening_work(self) -> None:
        self.assertEqual(
            task_machine.transition("blocked", "resume_integration"),
            TaskState.REVIEW_APPROVED,
        )

    def test_approved_assignment_restoration_keeps_lifecycle_state(self) -> None:
        self.assertEqual(
            task_machine.transition("review_approved", "restore_approved_assignment"),
            TaskState.REVIEW_APPROVED,
        )
        for status in ("todo", "in_progress", "review", "blocked", "done"):
            with self.subTest(status=status), self.assertRaises(TransitionError):
                task_machine.transition(status, "restore_approved_assignment")

    def test_illegal_direct_overwrites_fail_closed(self) -> None:
        illegal = [
            ("review", TaskAction.START.value),
            ("todo", TaskAction.PROGRESS.value),
            ("review_approved", TaskAction.PROGRESS.value),
            ("todo", TaskAction.HANDOFF.value),
            ("in_progress", TaskAction.APPROVE.value),
            ("review", TaskAction.DONE.value),
            ("done", TaskAction.REOPEN.value),
        ]
        for status, action in illegal:
            with self.subTest(status=status, action=action), self.assertRaises(TransitionError):
                task_machine.transition(status, action)

    def test_unknown_state_and_action_fail_closed(self) -> None:
        with self.assertRaisesRegex(TransitionError, "unknown task state"):
            task_machine.transition("ready", "start")
        with self.assertRaisesRegex(TransitionError, "unknown task action"):
            task_machine.transition("todo", "restore_approved")


class AssignmentTransitionTests(unittest.TestCase):
    @staticmethod
    def _assignment(actor: str = "Orchestrator") -> task_machine.AssignmentTransition:
        return task_machine.assignment_transition(
            "Codex",
            "Claude",
            "Codex2",
            "Antigravity",
            actor=actor,
            reason="terminal quota reassignment",
        )

    @classmethod
    def _event(cls, actor: str = "Orchestrator") -> dict[str, object]:
        return task_machine.build_assignment_activity_event(
            task_id="TASK-42",
            timestamp="2026-08-14T12:00:00Z",
            assignment=cls._assignment(actor),
            old_generation=4,
            new_generation=5,
        )

    @staticmethod
    def _legacy_orchestrator_event(prefix: str) -> dict[str, object]:
        digest = "31a2a4e75b43c075569373eec44e7df8a2fec6d24073d34dc2c7a04f800bc787"
        return {
            "event_id": prefix + digest,
            "ts": "2026-08-09T05:20:22Z",
            "agent": "Orchestrator",
            "type": "task_reassigned",
            "task_id": "TASK-LEGACY",
            "old_owner": "Codex",
            "new_owner": "Codex2",
            "old_reviewer": "Claude",
            "new_reviewer": "Antigravity",
            "message": "legacy reassignment",
        }

    def test_human_ops_can_replace_catalog_runtime_assignment(self) -> None:
        change = task_machine.assignment_transition(
            "Antigravity",
            "Claude2",
            "Codex2",
            "Antigravity",
            actor="Human/Ops",
            reason="Operator recalled an unavailable lane",
            expected_owner="Antigravity",
            expected_reviewer="Claude2",
        )
        self.assertEqual(change.new_owner, "Codex2")
        self.assertEqual(change.actor, "Human/Ops")

    def test_assignment_cas_and_actor_fail_closed(self) -> None:
        with self.assertRaisesRegex(TransitionError, "compare-and-swap"):
            task_machine.assignment_transition(
                "Codex",
                "Claude2",
                "Codex2",
                "Claude2",
                actor="Human/Ops",
                reason="reassign",
                expected_owner="Antigravity",
            )
        with self.assertRaisesRegex(TransitionError, "not authorized"):
            task_machine.assignment_transition(
                "Codex",
                "Claude2",
                "Codex2",
                "Claude2",
                actor="Codex",
                reason="reassign",
            )

    def test_orchestrator_assignment_event_is_generation_bound(self) -> None:
        assignment = self._assignment()
        event = task_machine.build_assignment_activity_event(
            task_id="TASK-42",
            timestamp="2026-08-14T12:00:00Z",
            assignment=assignment,
            old_generation=4,
            new_generation=5,
        )

        self.assertTrue(event["event_id"].startswith("supervisor-task-reassigned-"))
        self.assertEqual(event["old_generation"], 4)
        self.assertEqual(event["generation"], 5)
        with self.assertRaisesRegex(TransitionError, "generation-bound"):
            task_machine.build_assignment_activity_event(
                task_id="TASK-42",
                timestamp="2026-08-14T12:00:00Z",
                assignment=assignment,
                old_generation=4,
                new_generation=6,
            )

    def test_orchestrator_event_round_trips_through_canonical_validator(self) -> None:
        event = self._event("Orchestrator")

        validated = task_machine.validate_assignment_activity_event(event)

        self.assertIsNotNone(validated)
        assert validated is not None
        self.assertEqual(validated.as_dict(), event)
        self.assertEqual(validated.actor, "Orchestrator")
        self.assertFalse(validated.legacy_ungenerated)

    def test_human_ops_event_round_trips_through_canonical_validator(self) -> None:
        event = self._event("Human/Ops")

        validated = task_machine.validate_assignment_activity_event(event)

        self.assertIsNotNone(validated)
        assert validated is not None
        self.assertEqual(validated.as_dict(), event)
        self.assertEqual(validated.actor, "Human/Ops")
        self.assertFalse(validated.legacy_ungenerated)

    def test_accepts_both_historical_orchestrator_prefixes(self) -> None:
        for prefix in (
            "supervisor-reassign-",
            "supervisor-task-reassigned-",
        ):
            with self.subTest(prefix=prefix):
                event = self._legacy_orchestrator_event(prefix)

                validated = task_machine.validate_assignment_activity_event(event)

                self.assertIsNotNone(validated)
                assert validated is not None
                self.assertEqual(validated.as_dict(), event)
                self.assertTrue(validated.legacy_ungenerated)

    def test_rejects_wrong_assignment_event_digest(self) -> None:
        event = self._event()
        event["event_id"] = "supervisor-task-reassigned-" + "0" * 64

        self.assertIsNone(task_machine.validate_assignment_activity_event(event))

    def test_rejects_actor_prefix_authority_mismatch(self) -> None:
        cases = (
            ("Orchestrator", "human-ops-task-reassigned-"),
            ("Human/Ops", "supervisor-task-reassigned-"),
        )
        for actor, wrong_prefix in cases:
            with self.subTest(actor=actor, wrong_prefix=wrong_prefix):
                event = self._event(actor)
                digest = str(event["event_id"]).rsplit("-", maxsplit=1)[-1]
                event["event_id"] = wrong_prefix + digest

                self.assertIsNone(
                    task_machine.validate_assignment_activity_event(event)
                )

    def test_rejects_generation_gap_and_partial_generation_binding(self) -> None:
        gap = self._event()
        gap["generation"] = 6
        self.assertIsNone(task_machine.validate_assignment_activity_event(gap))

        for missing_field in ("old_generation", "generation"):
            with self.subTest(missing_field=missing_field):
                partial = self._event()
                partial.pop(missing_field)
                self.assertIsNone(
                    task_machine.validate_assignment_activity_event(partial)
                )

    def test_rejects_mutation_of_every_digest_bound_field(self) -> None:
        mutations = {
            "task_id": "TASK-OTHER",
            "ts": "2026-08-14T12:00:01Z",
            "old_owner": "Claude2",
            "new_owner": "Codex3",
            "old_reviewer": "Gemini",
            "new_reviewer": "Gemini2",
            "message": "mutated reason",
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                event = self._event()
                event[field] = value
                self.assertIsNone(
                    task_machine.validate_assignment_activity_event(event)
                )


class AssignmentAuditSourceContractTests(unittest.TestCase):
    def test_runtime_writers_and_readers_use_only_canonical_assignment_api(self) -> None:
        repository_root = Path(__file__).resolve().parents[2]
        runtime_sources = {
            "supervisor": (
                repository_root / ".orchestrator" / "supervisor.py",
                "rewrite_task_machine",
            ),
            "ai_status": (
                repository_root / "scripts" / "ai_status.py",
                "task_machine",
            ),
        }
        forbidden_contract_fragments = (
            "supervisor-reassign-",
            "supervisor-task-reassigned-",
            "human-ops-task-reassigned-",
            "def _supervisor_reassignment_event_id",
            "def _assignment_activity_event_digest",
        )

        for runtime_name, (source_path, module_name) in runtime_sources.items():
            with self.subTest(runtime=runtime_name):
                source = source_path.read_text(encoding="utf-8")
                for fragment in forbidden_contract_fragments:
                    self.assertNotIn(fragment, source)
                self.assertIn(
                    f"{module_name}.build_assignment_activity_event(", source
                )
                self.assertIn(
                    f"{module_name}.validate_assignment_activity_event(", source
                )


if __name__ == "__main__":
    unittest.main()


class ApprovedAssignmentRestorationPlanTests(unittest.TestCase):
    @staticmethod
    def _hop(old, new, old_gen, ts):
        return task_machine.build_assignment_activity_event(
            task_id="T-1",
            timestamp=ts,
            assignment=task_machine.AssignmentTransition(old[0], old[1], new[0], new[1], "Human/Ops", "r"),
            old_generation=old_gen,
            new_generation=old_gen + 1,
        )

    def _events(self):
        return [
            {"type": "assign", "task_id": "T-1", "agent": "Human/Ops", "ts": "2026-01-01T00:00:00Z",
             "new_owner": "A", "new_reviewer": "B"},
            {"type": "review_approved", "task_id": "T-1", "agent": "B", "ts": "2026-01-01T01:00:00Z"},
            self._hop(("A", "B"), ("C", "D"), 1, "2026-01-01T02:00:00Z"),
            self._hop(("C", "D"), ("E", "F"), 2, "2026-01-01T03:00:00Z"),
        ]

    def _plan(self, events, **kw):
        args = dict(current_owner="E", current_reviewer="F", current_generation=3,
                    handoffs=[{"task_id": "T-1", "from": "B", "to": "A", "status": "done",
                               "created_at": "2026-01-01T01:00:00Z"}])
        args.update(kw)
        return task_machine.plan_approved_assignment_restoration("T-1", events, **args)

    def test_plan_proves_original_pair_from_the_chain_not_from_current_names(self) -> None:
        events = self._events()
        snapshot = repr(events)
        plan = self._plan(events)
        self.assertEqual((plan.original_owner, plan.original_reviewer, plan.original_generation), ("A", "B", 1))
        self.assertEqual(len(plan.hop_event_ids), 2)
        self.assertEqual(repr(events), snapshot)

    def test_assignment_proof_depends_on_effects_not_log_vocabulary(self) -> None:
        events = self._events()
        def recorded(kind, **changes):
            return {"task_id": "T-1", "agent": "Orchestrator", "type": kind, "changes": changes}

        observations = [
            recorded("worker_completed"),
            recorded("future_scheduler_observation"),
            recorded("supervisor_plan_revised", next=["check", "retry"]),
        ]
        self.assertEqual(self._plan(events), self._plan(events[:2] + observations + events[2:]))
        for event in (recorded("reopen"), recorded("start"), recorded("handoff"),
                      recorded("note", reviewer=["B", "X"]),
                      recorded("future_action", delivery_binding=[{}, None]),
                      recorded("supervisor_plan_revised", status=["review_approved", "review"])):
            with self.subTest(event=event), self.assertRaisesRegex(TransitionError, "post-approval"):
                self._plan(events + [event])

    def test_plan_refuses_and_lists_all_gaps(self) -> None:
        events = self._events()
        with self.assertRaisesRegex(TransitionError, "completed original finalize handoff"):
            self._plan(events, handoffs=[])
        with self.assertRaisesRegex(TransitionError, "does not explain the canonical"):
            self._plan(events, current_generation=4)
        with self.assertRaisesRegex(TransitionError, "does not explain the canonical"):
            self._plan(events, current_owner="Z")
        with self.assertRaisesRegex(TransitionError, "already equals"):
            self._plan(events[:2] + [self._hop(("A", "B"), ("C", "D"), 1, "2026-01-01T02:00:00Z"),
                                     self._hop(("C", "D"), ("A", "B"), 2, "2026-01-01T03:00:00Z")],
                       current_owner="A", current_reviewer="B")
        with self.assertRaisesRegex(TransitionError, "no canonical reassignment"):
            self._plan(events[:2])
        with self.assertRaisesRegex(TransitionError, "missing: independent review_approved"):
            self._plan(events[:1] + events[2:])
        forged = dict(events[3], old_owner="Q")
        with self.assertRaisesRegex(TransitionError, "non-canonical"):
            self._plan(events[:3] + [forged])
        with self.assertRaisesRegex(TransitionError, "post-approval progress"):
            self._plan(events[:2] + [{"type": "progress", "task_id": "T-1", "agent": "C"}] + events[2:])
        with self.assertRaisesRegex(TransitionError, "assignment event preceding the approval") as raised:
            self._plan(events[1:], handoffs=[])
        self.assertIn("completed original finalize handoff", str(raised.exception))

    def test_plan_rejects_spoofed_or_out_of_order_finalize_handoff(self) -> None:
        events = self._events()
        # A completed handoff that predates the approval (e.g. a reopen) is not
        # the approval's finalize handoff.
        old = [{"task_id": "T-1", "from": "B", "to": "A", "status": "done",
                "created_at": "2026-01-01T00:30:00Z"}]
        with self.assertRaisesRegex(TransitionError, "completed original finalize handoff"):
            self._plan(events, handoffs=old)
        # Created after the first hop that superseded it: also refused.
        late = [{"task_id": "T-1", "from": "B", "to": "A", "status": "done",
                 "created_at": "2026-01-01T02:30:00Z"}]
        with self.assertRaisesRegex(TransitionError, "completed original finalize handoff"):
            self._plan(events, handoffs=late)
        missing_ts = [{"task_id": "T-1", "from": "B", "to": "A", "status": "done"}]
        with self.assertRaisesRegex(TransitionError, "completed original finalize handoff"):
            self._plan(events, handoffs=missing_ts)

    def test_plan_rejects_first_hop_before_the_approval(self) -> None:
        events = self._events()
        events[2] = self._hop(("A", "B"), ("C", "D"), 1, "2026-01-01T00:30:00Z")
        with self.assertRaisesRegex(TransitionError, "first reassignment is not after the approval"):
            self._plan(events)


class ApprovedAssignmentRestorationLeaseObservationTests(unittest.TestCase):
    """Settled supervisor bookkeeping after an approval is not a second writer."""

    RUN = "codex-20261201T000000Z-aaaaaaaa"
    GEN = "worker-process-generation-sha256:" + "a" * 64

    _plan = ApprovedAssignmentRestorationPlanTests._plan
    _hop = staticmethod(ApprovedAssignmentRestorationPlanTests._hop)
    _events = ApprovedAssignmentRestorationPlanTests._events

    def _started(self, run=None, generation=None, ts="2026-01-01T00:30:00Z"):
        return {"type": "worker_started", "task_id": "T-1", "agent": "Orchestrator", "ts": ts,
                "worker_run_id": run or self.RUN, "process_generation": generation or self.GEN}

    def _observed(self, kind="worker_governance_lease_termination_deferred", **overrides):
        event = {"type": kind, "task_id": "T-1", "agent": "Orchestrator",
                 "ts": "2026-01-01T01:00:05Z", "worker_run_id": self.RUN,
                 "process_generation": self.GEN,
                 "reason_code": "authorized_transition_termination_pending_confirmation"}
        event.update(overrides)
        return event

    def _released(self, kind="worker_completed", **overrides):
        event = {"type": kind, "task_id": "T-1", "agent": "Orchestrator",
                 "ts": "2026-01-01T01:00:30Z", "worker_run_id": self.RUN}
        event.update(overrides)
        return event

    @staticmethod
    def _revision(changes=None, **overrides):
        event = {"type": "supervisor_plan_revised", "task_id": "T-1", "agent": "Orchestrator",
                 "ts": "2026-01-01T04:00:00Z", "message": "m", "base": "b" * 64,
                 "changes": changes or {"next": ["old", "new"]}}
        event.update(overrides)
        if "event_id" not in overrides:
            payload = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            event["event_id"] = "ai-status-event-" + hashlib.sha256(payload.encode()).hexdigest()
        return event

    def _chain(self, *middle, started=True):
        base = self._events()
        head = [base[0]] + ([self._started()] if started else []) + [base[1]]
        return head + list(middle) + base[2:]

    def test_settled_observations_and_narrative_revision_do_not_block_restoration(self) -> None:
        for observed in ("worker_governance_lease_termination_deferred",
                         "worker_governance_lease_preserved"):
            for released in ("worker_completed", "worker_superseded"):
                with self.subTest(observed=observed, released=released):
                    events = self._chain(
                        self._observed(observed), self._released(released), self._revision())
                    snapshot = repr(events)
                    plan = self._plan(events)
                    self.assertEqual((plan.original_owner, plan.original_reviewer), ("A", "B"))
                    self.assertEqual(repr(events), snapshot)

    def test_unsettled_or_unproven_runtime_events_still_refuse(self) -> None:
        cases = {
            "termination still pending, no release": (
                [self._observed()], "release of the worker lease"),
            "preserved lease, no release": (
                [self._observed("worker_governance_lease_preserved")], "release of the worker lease"),
            "release precedes the observation": (
                [self._released(ts="2026-01-01T01:00:01Z"), self._observed()],
                "release of the worker lease"),
            "other generation observed": (
                [self._observed(process_generation="worker-process-generation-sha256:" + "b" * 64),
                 self._released()], "post-approval worker_governance_lease_termination_deferred"),
            "observation without generation": (
                [self._observed(process_generation=""), self._released()],
                "post-approval worker_governance_lease_termination_deferred"),
            "observation forged by another actor": (
                [self._observed(agent="Claude2"), self._released()],
                "post-approval worker_governance_lease_termination_deferred"),
            "release forged by another actor": (
                [self._observed(), self._released(agent="Claude2")], "release of the worker lease"),
            "release of another run": (
                [self._observed(), self._released(worker_run_id="codex-other")],
                "release of the worker lease"),
            "release with another generation": (
                [self._observed(), self._released("worker_superseded",
                    process_generation="worker-process-generation-sha256:" + "b" * 64)],
                "release of the worker lease"),
            "revision touching status": (
                [self._revision({"next": ["a", "b"], "status": ["blocked", "in_progress"]})],
                "post-approval supervisor_plan_revised"),
            "revision touching artifacts": (
                [self._revision({"artifacts": [["x"], ["y"]]})],
                "post-approval supervisor_plan_revised"),
            "revision with a tampered digest": (
                [dict(self._revision(), message="edited")], "post-approval supervisor_plan_revised"),
            "revision by another actor": (
                [self._revision(agent="Claude2")], "post-approval supervisor_plan_revised"),
        }
        for name, (middle, expected) in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(TransitionError, expected):
                self._plan(self._chain(*middle))

    def test_a_dispatch_after_the_approval_remains_a_second_writer(self) -> None:
        later = self._started("codex-later", ts="2026-01-01T01:30:00Z")
        later_done = self._released(worker_run_id="codex-later")
        with self.assertRaisesRegex(TransitionError, "post-approval worker_started"):
            self._plan(self._chain(later, later_done))

    def test_run_started_after_approval_cannot_borrow_pre_approval_proof(self) -> None:
        # Observation of a run whose start is missing from the pre-approval history.
        with self.assertRaisesRegex(TransitionError, "post-approval worker_governance_lease"):
            self._plan(self._chain(self._observed(), self._released(), started=False))

    def test_substantive_progress_and_other_refusals_are_unchanged(self) -> None:
        settled = [self._observed(), self._released()]
        progress = {"type": "progress", "task_id": "T-1", "agent": "C"}
        with self.assertRaisesRegex(TransitionError, "post-approval progress"):
            self._plan(self._chain(*settled, progress))
        with self.assertRaisesRegex(TransitionError, "completed original finalize handoff"):
            self._plan(self._chain(*settled), handoffs=[])
        with self.assertRaisesRegex(TransitionError, "does not explain the canonical"):
            self._plan(self._chain(*settled), current_generation=4)
