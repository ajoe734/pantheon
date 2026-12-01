"""Unit tests for fleet_desired_state module.

Verifies the desired-state query contract for LOOP-AUTO-RT-001:
  - Active paper bindings are included as desired fleet members
  - Active canary bindings are included as desired fleet members
  - Live, frozen, retired, failed, pending_pause, paused bindings are excluded
  - Policy envelope is correct per stage and status
  - Stage filter narrows results without mutating the set
  - Query output is deterministic (idempotent on same input)
  - to_dict shape matches the HTTP response contract
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from fleet_desired_state import (
    FLEET_ELIGIBLE_STATUS,
    FLEET_EXCLUDED_STATUSES,
    FLEET_MANAGED_STAGES,
    ExcludedBinding,
    FleetDesiredStateQueryError,
    FleetDesiredState,
    PolicyEnvelope,
    build_fleet_desired_state,
)


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

def _b(
    binding_id: str = "rb-1",
    runtime_id: str = "rt-1",
    capital_pool_id: str = "pool-1",
    deployment_mode: str = "paper",
    status: str = "active",
    plan_id: str = "plan-1",
    artifact_id: str = "art-1",
    artifact_version: str = "1.0.0",
    persona_capital_binding_id: str = "pcb-1",
    effective_at: str = "2026-01-01T00:00:00Z",
    **extra,
) -> dict:
    strategy_id = "strategy-1"
    metadata = {
        "strategy_id": strategy_id,
        "symbol": "2330.TW",
        "market_data_policy": {
            "owner": "source-ingest",
            "contract": "latest_stored_normalized",
        },
        "object_store": {
            f"openclaw/registry/{strategy_id}/{artifact_version}/metadata.json": {
                "registry_id": artifact_id,
                "strategy_id": strategy_id,
                "version": artifact_version,
                "checksum": "sha256:" + "a" * 64,
            }
        },
    }
    metadata_override = extra.pop("metadata", None)
    if isinstance(metadata_override, dict):
        metadata.update(metadata_override)
    d = {
        "binding_id": binding_id,
        "runtime_id": runtime_id,
        "capital_pool_id": capital_pool_id,
        "deployment_mode": deployment_mode,
        "status": status,
        "plan_id": plan_id,
        "artifact_id": artifact_id,
        "artifact_version": artifact_version,
        "persona_capital_binding_id": persona_capital_binding_id,
        "effective_at": effective_at,
        "metadata": metadata,
    }
    d.update(extra)
    return d


# ---------------------------------------------------------------------------
# Tests — fleet membership
# ---------------------------------------------------------------------------

class TestFleetMembership(unittest.TestCase):
    def test_active_paper_is_desired(self):
        state = build_fleet_desired_state([_b(deployment_mode="paper", status="active")])
        self.assertEqual(state.active_count, 1)
        self.assertEqual(state.bindings[0].deployment_mode, "paper")
        self.assertEqual(state.bindings[0].status, "active")
        self.assertEqual(state.excluded_count, 0)

    def test_active_canary_is_desired(self):
        state = build_fleet_desired_state([_b(deployment_mode="canary", status="active")])
        self.assertEqual(state.active_count, 1)
        self.assertEqual(state.bindings[0].deployment_mode, "canary")
        self.assertEqual(state.excluded_count, 0)

    def test_active_missing_projection_checksum_is_not_fleet_ready(self):
        binding = _b()
        projected = next(iter(binding["metadata"]["object_store"].values()))
        projected.pop("checksum")
        binding["metadata"]["authoritative_loader_attestation"] = {
            "status": "passed",
            "artifact_checksum": "sha256:" + "b" * 64,
        }

        state = build_fleet_desired_state([binding])

        self.assertEqual(state.active_count, 0)
        self.assertEqual(state.excluded_count, 1)
        self.assertEqual(
            state.excluded[0].exclusion_reason,
            "non_executable_missing_artifact_checksum",
        )

    def test_active_missing_market_symbol_is_not_fleet_ready(self):
        binding = _b()
        binding["metadata"].pop("symbol")

        state = build_fleet_desired_state([binding])

        self.assertEqual(state.active_count, 0)
        self.assertEqual(state.excluded_count, 1)
        self.assertEqual(
            state.excluded[0].exclusion_reason,
            "non_executable_missing_market_symbol",
        )

    def test_pool_envelope_with_declared_symbol_list_is_fleet_ready(self):
        binding = _b()
        binding["metadata"].pop("symbol")
        binding["metadata"]["symbols"] = ["2330.TW", "2317.TW"]

        state = build_fleet_desired_state([binding])

        self.assertEqual(state.active_count, 1)
        self.assertEqual(state.excluded_count, 0)

    def test_pool_symbol_list_with_blank_or_duplicate_is_not_fleet_ready(self):
        for bad in (["2330.TW", ""], ["2330.TW", "2330.TW"], ["2330.TW"]):
            binding = _b()
            binding["metadata"].pop("symbol")
            binding["metadata"]["symbols"] = bad

            state = build_fleet_desired_state([binding])

            self.assertEqual(state.active_count, 0, bad)
            self.assertEqual(
                state.excluded[0].exclusion_reason, "non_executable_missing_market_symbol")

    def test_active_live_is_excluded(self):
        state = build_fleet_desired_state([_b(deployment_mode="live", status="active")])
        self.assertEqual(state.active_count, 0)
        self.assertEqual(state.excluded_count, 1)
        self.assertEqual(state.excluded[0].exclusion_reason, "non_fleet_stage")

    def test_active_frozen_is_excluded(self):
        state = build_fleet_desired_state([_b(deployment_mode="frozen", status="active")])
        self.assertEqual(state.active_count, 0)
        self.assertEqual(state.excluded[0].exclusion_reason, "non_fleet_stage")

    def test_retired_paper_is_excluded_terminal(self):
        state = build_fleet_desired_state([_b(status="retired")])
        self.assertEqual(state.active_count, 0)
        self.assertEqual(state.excluded[0].exclusion_reason, "terminal_status")

    def test_failed_paper_is_excluded_terminal(self):
        state = build_fleet_desired_state([_b(status="failed")])
        self.assertEqual(state.excluded[0].exclusion_reason, "terminal_status")

    def test_pending_pause_is_excluded_draining(self):
        state = build_fleet_desired_state([_b(status="pending_pause")])
        self.assertEqual(state.excluded[0].exclusion_reason, "draining")

    def test_paused_is_excluded_draining(self):
        state = build_fleet_desired_state([_b(status="paused")])
        self.assertEqual(state.excluded[0].exclusion_reason, "draining")

    def test_empty_input(self):
        state = build_fleet_desired_state([])
        self.assertEqual(state.active_count, 0)
        self.assertEqual(state.excluded_count, 0)

    def test_mixed_bindings_counted_correctly(self):
        bindings = [
            _b(binding_id="rb-1", deployment_mode="paper", status="active"),
            _b(binding_id="rb-2", deployment_mode="canary", status="active"),
            _b(binding_id="rb-3", deployment_mode="paper", status="retired"),
            _b(binding_id="rb-4", deployment_mode="live", status="active"),
            _b(binding_id="rb-5", deployment_mode="paper", status="paused"),
        ]
        state = build_fleet_desired_state(bindings)
        self.assertEqual(state.active_count, 2)
        desired_ids = {b.binding_id for b in state.bindings}
        self.assertEqual(desired_ids, {"rb-1", "rb-2"})
        self.assertEqual(state.excluded_count, 3)


# ---------------------------------------------------------------------------
# Tests — stage filter
# ---------------------------------------------------------------------------

class TestStageFilter(unittest.TestCase):
    def setUp(self):
        self.bindings = [
            _b(binding_id="rb-p1", deployment_mode="paper"),
            _b(binding_id="rb-p2", deployment_mode="paper"),
            _b(binding_id="rb-c1", deployment_mode="canary"),
        ]

    def test_paper_filter(self):
        state = build_fleet_desired_state(self.bindings, stage_filter="paper")
        self.assertEqual(state.active_count, 2)
        for b in state.bindings:
            self.assertEqual(b.deployment_mode, "paper")

    def test_canary_filter(self):
        state = build_fleet_desired_state(self.bindings, stage_filter="canary")
        self.assertEqual(state.active_count, 1)
        self.assertEqual(state.bindings[0].binding_id, "rb-c1")

    def test_stage_filter_sets_fleet_stages(self):
        state = build_fleet_desired_state(self.bindings, stage_filter="paper")
        self.assertEqual(state.fleet_stages, ["paper"])

    def test_no_filter_includes_all_managed_stages(self):
        state = build_fleet_desired_state(self.bindings)
        self.assertEqual(sorted(state.fleet_stages), ["canary", "paper"])

    def test_stage_filter_silently_skips_non_matching(self):
        # With paper filter, canary binding is silently skipped — not in excluded
        state = build_fleet_desired_state(self.bindings, stage_filter="paper")
        excluded_ids = {e.binding_id for e in state.excluded}
        self.assertNotIn("rb-c1", excluded_ids)

    def test_invalid_stage_filter_is_rejected(self):
        with self.assertRaisesRegex(FleetDesiredStateQueryError, "stage_filter"):
            build_fleet_desired_state(self.bindings, stage_filter="live")


# ---------------------------------------------------------------------------
# Tests — policy envelope
# ---------------------------------------------------------------------------

class TestPolicyEnvelope(unittest.TestCase):
    def test_eligible_paper_envelope(self):
        state = build_fleet_desired_state([_b(deployment_mode="paper")])
        env = state.bindings[0].policy_envelope
        self.assertEqual(env.stage, "paper")
        self.assertTrue(env.fleet_eligible)
        self.assertIsNone(env.exclusion_reason)

    def test_eligible_canary_envelope(self):
        state = build_fleet_desired_state([_b(deployment_mode="canary")])
        env = state.bindings[0].policy_envelope
        self.assertEqual(env.stage, "canary")
        self.assertTrue(env.fleet_eligible)

    def test_excluded_retired_envelope(self):
        state = build_fleet_desired_state([_b(status="retired")])
        env = state.excluded[0]
        self.assertEqual(env.exclusion_reason, "terminal_status")

    def test_allowed_scope_from_activation_gate(self):
        b = _b(metadata={"activation_gate": {"allowed_deployment_scope": "canary"}})
        state = build_fleet_desired_state([b])
        env = state.bindings[0].policy_envelope
        self.assertEqual(env.allowed_deployment_scope, "canary")

    def test_allowed_scope_absent_when_no_metadata(self):
        state = build_fleet_desired_state([_b()])
        env = state.bindings[0].policy_envelope
        self.assertIsNone(env.allowed_deployment_scope)

    def test_allowed_scope_absent_when_metadata_missing_gate(self):
        state = build_fleet_desired_state([_b(metadata={"other_key": "value"})])
        env = state.bindings[0].policy_envelope
        self.assertIsNone(env.allowed_deployment_scope)

    def test_policy_envelope_to_dict_eligible(self):
        state = build_fleet_desired_state([_b()])
        d = state.bindings[0].policy_envelope.to_dict()
        self.assertIn("stage", d)
        self.assertIn("fleet_eligible", d)
        self.assertTrue(d["fleet_eligible"])
        self.assertNotIn("exclusion_reason", d)

    def test_policy_envelope_to_dict_excluded(self):
        state = build_fleet_desired_state([_b(status="retired")])
        env = PolicyEnvelope(
            stage="paper",
            allowed_deployment_scope=None,
            fleet_eligible=False,
            exclusion_reason="terminal_status",
        )
        d = env.to_dict()
        self.assertIn("exclusion_reason", d)
        self.assertEqual(d["exclusion_reason"], "terminal_status")


# ---------------------------------------------------------------------------
# Tests — to_dict shape
# ---------------------------------------------------------------------------

class TestToDictShape(unittest.TestCase):
    def test_http_projection_retains_execution_and_resume_metadata(self):
        import json
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            InMemoryFencedLeaderStore, PaperFleetReconciler, _binding_persona_id, validate_executable_binding,
        )
        active = _b(metadata={"persona_id": "persona-unit", "tenant_id": "tenant-unit"})
        paused = _b(binding_id="rb-paused", status="paused", metadata={
            "session_admission": {"status": "stale", "max_age_seconds": 86400},
        })
        wire = json.loads(json.dumps(build_fleet_desired_state([active, paused]).to_dict(include_excluded=True)))
        binding = wire["bindings"][0]
        self.assertEqual(binding["metadata"], active["metadata"])
        self.assertEqual(_binding_persona_id(binding), "persona-unit")
        self.assertEqual(wire["excluded"][0]["metadata"]["session_admission"], paused["metadata"]["session_admission"])
        resumed = {**wire["excluded"][0], "status": "active"}
        self.assertEqual(validate_executable_binding(resumed), (True, None))
        fleet = PaperFleetReconciler(leader_store=InMemoryFencedLeaderStore(), source_ingest_url="")
        decision = fleet._check_market_admission(binding)
        self.assertIsNotNone(decision)
        self.assertFalse(decision.admitted)  # complete artifact metadata does not invent a Source snapshot

    def test_malformed_historical_metadata_is_excluded_without_crashing_query(self):
        binding = _b()
        binding["metadata"] = "malformed"
        result = build_fleet_desired_state([binding]).to_dict(include_excluded=True)
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(result["excluded"][0]["exclusion_reason"], "non_executable_missing_runtime_metadata")

    def test_default_excludes_excluded_list(self):
        state = build_fleet_desired_state([_b(), _b(binding_id="rb-2", status="retired")])
        d = state.to_dict()
        self.assertIn("query_version", d)
        self.assertIn("fleet_stages", d)
        self.assertIn("eligible_statuses", d)
        self.assertIn("active_count", d)
        self.assertIn("bindings", d)
        self.assertNotIn("excluded", d)
        self.assertNotIn("excluded_count", d)

    def test_include_excluded_adds_lists(self):
        state = build_fleet_desired_state([_b(), _b(binding_id="rb-2", status="retired")])
        d = state.to_dict(include_excluded=True)
        self.assertIn("excluded", d)
        self.assertIn("excluded_count", d)
        self.assertEqual(d["excluded_count"], 1)

    def test_excluded_retirement_timestamp_survives_wire_projection(self):
        import json

        retired_at = "2026-11-27T04:00:00Z"
        bindings = [
            _b(),
            _b(binding_id="retired", status="retired", retired_at=retired_at),
            _b(binding_id="legacy-retired", status="retired"),
            _b(binding_id="paused", status="paused"),
        ]
        state = build_fleet_desired_state(bindings)
        wire = json.loads(json.dumps(state.to_dict(include_excluded=True)))
        excluded = {binding["binding_id"]: binding for binding in wire["excluded"]}
        self.assertEqual(excluded["retired"]["retired_at"], retired_at)
        self.assertIsNone(excluded["legacy-retired"]["retired_at"])
        self.assertIsNone(excluded["paused"]["retired_at"])
        self.assertEqual(wire["active_count"], 1)
        self.assertNotIn("retired_at", wire["bindings"][0])
        self.assertNotIn("excluded", state.to_dict())

    def test_query_version_is_string(self):
        state = build_fleet_desired_state([])
        d = state.to_dict()
        self.assertIsInstance(d["query_version"], str)

    def test_fleet_stages_sorted(self):
        state = build_fleet_desired_state([])
        self.assertEqual(state.to_dict()["fleet_stages"], sorted(state.fleet_stages))

    def test_binding_dict_has_policy_envelope(self):
        state = build_fleet_desired_state([_b()])
        binding_dict = state.to_dict()["bindings"][0]
        self.assertIn("policy_envelope", binding_dict)
        self.assertIn("fleet_eligible", binding_dict["policy_envelope"])
        self.assertIn("stage", binding_dict["policy_envelope"])


# ---------------------------------------------------------------------------
# Tests — stability / idempotency
# ---------------------------------------------------------------------------

class TestStability(unittest.TestCase):
    def test_idempotent_on_same_input(self):
        bindings = [
            _b(binding_id="rb-1"),
            _b(binding_id="rb-2", status="retired"),
        ]
        s1 = build_fleet_desired_state(bindings)
        s2 = build_fleet_desired_state(bindings)
        self.assertEqual(
            s1.to_dict(include_excluded=True),
            s2.to_dict(include_excluded=True),
        )

    def test_order_preserved_from_input(self):
        bindings = [
            _b(binding_id="rb-a"),
            _b(binding_id="rb-b"),
            _b(binding_id="rb-c"),
        ]
        state = build_fleet_desired_state(bindings)
        ids = [b.binding_id for b in state.bindings]
        self.assertEqual(ids, ["rb-a", "rb-b", "rb-c"])

    def test_constants_are_frozensets(self):
        self.assertIsInstance(FLEET_MANAGED_STAGES, frozenset)
        self.assertIsInstance(FLEET_ELIGIBLE_STATUS, frozenset)

    def test_excluded_statuses_cover_non_active(self):
        for status in ("retired", "failed", "pending_pause", "paused"):
            self.assertIn(status, FLEET_EXCLUDED_STATUSES)


    def test_excluded_bindings_carry_pool_safe_mode_read_once_per_pool(self):
        calls = []

        def resolver(pool_id):
            calls.append(pool_id)
            return "paused" if pool_id == "pool-1" else "normal"

        bindings = [
            _b(binding_id="rb-1", status="paused"),
            _b(binding_id="rb-2", status="paused"),
            _b(binding_id="rb-3", status="paused", capital_pool_id="pool-2"),
            _b(binding_id="rb-4", status="active"),
        ]
        state = build_fleet_desired_state(bindings, safe_mode_resolver=resolver)
        modes = {e.binding_id: e.safe_mode for e in state.excluded}
        self.assertEqual(modes, {"rb-1": "paused", "rb-2": "paused", "rb-3": "normal"})
        self.assertEqual(sorted(calls), ["pool-1", "pool-2"])
        self.assertEqual(state.excluded[0].to_dict()["safe_mode"], "paused")

    def test_excluded_safe_mode_empty_without_resolver(self):
        state = build_fleet_desired_state([_b(status="paused")])
        self.assertEqual(state.excluded[0].safe_mode, "")

    def test_default_baseline_binding_with_canonical_approval_evidence_is_admitted(self):
        from unittest.mock import patch
        from services.capital.risk_policy import resolve_pool_risk_policy_binding, risk_policy_digest
        from services.governance.test_approval_authority import SnapshotApprovalReader, approval_snapshot

        pool_id = "pool-persona-paper-06d4775a9b6a8f63b311"
        baseline_policy = {
            "risk_policy_id": f"rp-{pool_id}",
            "version": "1.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "allowed_asset_classes": ["equity", "future"],
            "gross_limit": 2.0,
            "net_limit": 2.0,
            "max_leverage": 2.0,
        }
        decision = approval_snapshot(
            decision_id="apv-fleet-low-001",
            tenant_id="tenant-dev",
            target_type="capital_pool_activation",
            target_id=pool_id,
            target_version="pool-digest-001",
            owner_user_id="proposer-1",
            risk_level="low",
            decided_at="2026-11-20T00:00:00Z",
            recorded_at="2026-11-20T00:00:00Z",
            expires_at="2099-12-20T00:00:00Z",
            metadata={
                "subject": {
                    "pool_id": pool_id,
                    "risk_direction": "increase",
                    "requested_risk": "low",
                    "risk_policy_id": f"rp-{pool_id}",
                    "risk_policy_version": "1.0",
                    "risk_policy_digest": risk_policy_digest(baseline_policy),
                },
                "approvals": [
                    {"actor_id": "reviewer-1", "actor_role": "governance_reviewer"},
                    {"actor_id": "reviewer-2", "actor_role": "governance_reviewer"},
                ],
            },
        )
        reader = SnapshotApprovalReader(decision)
        owner_res = resolve_pool_risk_policy_binding(
            capital_pool_id=pool_id,
            pool={
                "pool_id": pool_id,
                "tenant_id": "tenant-dev",
                "approval_digest": "pool-digest-001",
                "metadata": {
                    "tenant_id": "tenant-dev",
                    "requested_risk_profile": "low",
                    "require_approved_profile_mapping": True,
                    "profile_mapping_approval_id": "apv-fleet-low-001",
                    "risk_policy": baseline_policy,
                },
            },
            expected_tenant_id="tenant-dev",
            approval_reader=reader,
        )
        self.assertTrue(owner_res.resolved)

        binding = _b(
            binding_id="rb-approved-1",
            capital_pool_id=pool_id,
            metadata={
                "tenant_id": "tenant-dev",
                "requested_risk_profile": "low",
                "require_approved_profile_mapping": True,
                "profile_mapping_approval_id": "apv-fleet-low-001",
                "approval_digest": "pool-digest-001",
                "risk_policy": baseline_policy,
            },
        )
        with patch(
            "services.governance.approval_authority.configured_approval_reader",
            side_effect=lambda domain="runtime_manager", **kw: reader,
        ):
            state = build_fleet_desired_state([binding])
        self.assertEqual(state.active_count, 1)
        self.assertEqual(state.excluded_count, 0)
        self.assertEqual(state.bindings[0].binding_id, "rb-approved-1")

    def test_trader_servant_paper_book_binding_with_execution_projection_is_listed_in_desired_state_bindings(
        self,
    ):
        """AC1 (PAPER-TRADER-BOOK-EXECUTABLE-INTENT-ONLY-20261127):
        A trader servant paper book RuntimeBinding (metadata.book_kind == 'trader_servant_paper_book')
        uses the standard StagePlanner.build_execution_projection artifact projection path and is
        listed in desired-state bindings (not excluded) with zero exemption list in fleet_desired_state.py.
        """
        from services.control_plane.bff.persona_provisioning import MemoryPersonaProvisioningStore
        from services.control_plane.bff.persona_provisioning_coordinator import (
            PersonaProvisioningCoordinator,
        )
        from services.control_plane.bff.personas.trader_paper_book import (
            resolve_trader_paper_starting_capital,
            trader_paper_book_ids,
            trader_paper_book_provisioning_record,
            trader_paper_runtime_id,
        )
        from services.execution.artifact_loader import ArtifactLoader
        from services.runtime_manager.runtime_binding import (
            DeploymentMode,
            RuntimeBinding,
            RuntimeBindingStatus,
        )

        tenant_id = "tenant-dev"
        persona_id = "agora-servant-799a3ce8c021b91cbb54"
        starting_capital = resolve_trader_paper_starting_capital(
            as_of="2026-11-27T09:42:00Z"
        )
        record = trader_paper_book_provisioning_record(
            tenant_id,
            persona_id,
            requested_by="agora-trader-1",
            starting_capital=starting_capital,
            created_at="2026-11-27T09:42:00Z",
        )
        ids = trader_paper_book_ids(tenant_id, persona_id)
        self.assertEqual(ids.capital_pool_id, "pool-persona-paper-3ca8da543bef6ede0a07")
        self.assertEqual(
            ids.persona_capital_binding_id, "pcb-persona-paper-3ca8da543bef6ede0a07"
        )
        self.assertEqual(
            trader_paper_runtime_id(ids), "rt-persona-paper-3ca8da543bef6ede0a07"
        )

        # Without the execution projection, a trader servant paper book binding is excluded
        # by _execution_projection_exclusion_reason (proving no exemption list exists).
        unprojected = RuntimeBinding(
            binding_id="rb-77d962be4e324032808324109f2c154e",
            runtime_id=trader_paper_runtime_id(ids),
            capital_pool_id=ids.capital_pool_id,
            plan_id=ids.deployment_plan_id,
            artifact_id=ids.strategy_artifact_id,
            artifact_version=ids.version,
            deployment_mode=DeploymentMode.PAPER.value,
            status=RuntimeBindingStatus.ACTIVE.value,
            effective_at="2026-11-27T09:42:01Z",
            persona_capital_binding_id=ids.persona_capital_binding_id,
            execution_mode="paper",
            metadata={
                "tenant_id": tenant_id,
                "persona_id": persona_id,
                "sponsor_persona_id": persona_id,
                "strategy_id": ids.strategy_id,
                "execution_context": "paper",
                "paper_only": True,
                "book_kind": "trader_servant_paper_book",
            },
        )
        before_state = build_fleet_desired_state(
            [unprojected.to_dict()], stage_filter="paper"
        )
        self.assertEqual(before_state.active_count, 0)
        self.assertEqual(before_state.excluded_count, 1)
        self.assertEqual(
            before_state.excluded[0].exclusion_reason,
            "non_executable_missing_artifact_store",
        )

        # Without real approved Registry and DeploymentPlan authority receipts, projection resolution fails closed.
        from services.control_plane.bff.persona_provisioning_coordinator import (
            PersonaProvisioningCoordinationError,
        )
        from services.control_plane.bff.personas.trader_paper_book import (
            _resolve_paper_book_execution_projection,
        )
        from services.control_plane.bff.test_persona_provisioning_coordinator import (
            FakeOwnerTransport,
        )

        unconfigured_coordinator = PersonaProvisioningCoordinator(
            store=MemoryPersonaProvisioningStore(),
            transport=None,  # type: ignore[arg-type]
            schedule_registrar=lambda *_a, **_kw: {},
            lease_owner="test-fleet-desired-state",
        )
        with self.assertRaises(PersonaProvisioningCoordinationError):
            unconfigured_coordinator.build_paper_execution_projection_metadata(
                record, ids
            )
        with self.assertRaises(PersonaProvisioningCoordinationError):
            _resolve_paper_book_execution_projection(
                unconfigured_coordinator,
                record,
                ids,
                expected_currency="TWD",
                env={},
            )

        # With real approved Registry and DeploymentPlan authority receipts, the StagePlanner.build_execution_projection
        # metadata is produced, the binding is listed in desired-state bindings and not in excluded, and its artifact is loadable.
        owner_transport = FakeOwnerTransport(
            governance_subject="pantheon-persona-provisioner"
        )
        coordinator = PersonaProvisioningCoordinator(
            store=MemoryPersonaProvisioningStore(),
            transport=owner_transport,
            schedule_registrar=lambda *_a, **_kw: {},
            lease_owner="test-fleet-desired-state",
            actor_id="pantheon-persona-provisioner",
            governance_actor_id="pantheon-persona-provisioner",
        )
        projection = _resolve_paper_book_execution_projection(
            coordinator,
            record,
            ids,
            expected_currency="TWD",
        )
        projected = RuntimeBinding(
            binding_id="rb-77d962be4e324032808324109f2c154e",
            runtime_id=trader_paper_runtime_id(ids),
            capital_pool_id=ids.capital_pool_id,
            plan_id=ids.deployment_plan_id,
            artifact_id=ids.strategy_artifact_id,
            artifact_version=ids.version,
            deployment_mode=DeploymentMode.PAPER.value,
            status=RuntimeBindingStatus.ACTIVE.value,
            effective_at="2026-11-27T09:42:01Z",
            persona_capital_binding_id=ids.persona_capital_binding_id,
            execution_mode="paper",
            metadata={
                **unprojected.metadata,
                **projection,
            },
        )
        after_state = build_fleet_desired_state(
            [projected.to_dict()], stage_filter="paper"
        )
        self.assertEqual(after_state.active_count, 1)
        self.assertEqual(after_state.excluded_count, 0)
        self.assertEqual(
            [b.binding_id for b in after_state.bindings],
            ["rb-77d962be4e324032808324109f2c154e"],
        )
        self.assertEqual(
            after_state.bindings[0].metadata["book_kind"],
            "trader_servant_paper_book",
        )
        self.assertEqual(after_state.bindings[0].metadata["symbol"], "2330.TW")
        loaded = ArtifactLoader(projected.metadata["object_store"]).load_exact(
            registry_id=ids.strategy_artifact_id,
            strategy_id=ids.strategy_id,
            version=ids.version,
            execution_mode="paper",
            expected_checksum=projected.metadata["artifact_checksum"],
        )
        self.assertEqual(loaded.metadata["registry_id"], ids.strategy_artifact_id)


if __name__ == "__main__":
    unittest.main()
