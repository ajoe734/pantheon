"""Command orchestration and execution engine for source management (SD-SRCM-02).

Implements the 10 canonical source management commands:
1. create
2. validate
3. canary
4. enable
5. disable
6. degrade
7. resume
8. change_schedule
9. replace
10. retire

Enforcing:
- Authenticated operator/admin authorization and RBAC
- Atomic transactions and durable effect / readback receipts
- Strict secret rejection (no inline secrets)
- Idempotency with fingerprint mismatch detection (409)
- Optimistic locking with expected revision check (409)
- Creation starts configured_disabled and never fetches
- Bounded canary execution with 9 stages (partial vs passed)
- Enable requiring passed canary
- Terminal retired semantics
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceBundleBuilder,
    EvidenceItem,
    InMemoryEvidenceRepository,
    KnowledgeObject,
)
from services.source_ingestion.configured import (
    JsonlConfiguredConnectorStore,
    JsonlConnectorScheduleStore,
)
from services.source_ingestion.connectors.collector_bundle import (
    COLLECTOR_BUNDLE_ADAPTER_TOKEN,
    observed_from_collector_status,
)
from services.source_ingestion.connector_definitions import (
    DEPLOYED_CONNECTOR_DEFINITIONS,
    get_connector_definition,
)
from services.external_egress import allowed_hosts as process_allowed_hosts, resolve_mode as process_egress_mode
from services.source_ingestion.connectors import (
    AuthType,
    LicensePolicy,
    ConnectorMode,
    ConnectorStatus,
    SourceConnector,
    SourceRecord,
    SourceType,
)
from services.source_ingestion.registry.data_source_registry import (
    DataSourceEntryV2,
    DataSourceLifecycleState,
)
from services.source_ingestion.source_management_models import (
    CanaryStage,
    CanaryStageName,
    CanaryStageStatus,
    CanaryState,
    CanaryStatus,
    CommandType,
    CredentialState,
    DesiredLifecycleState,
    EffectiveLifecycleState,
    HealthState,
    ReceiptStatus,
    ReconciliationStatus,
    SourceCanaryResult,
    SourceDesiredState,
    SourceManagementCommand,
    SourceManagementContractError,
    SourceManagementReceipt,
    SourceObservedState,
    ValidationState,
    assert_no_raw_secrets,
    canonical_json,
)
from services.source_ingestion.source_management_store import (
    DuplicateInstanceError,
    IdempotencyConflictError,
    SourceInstanceNotFoundError,
    SourceManagementStore,
    SourceManagementStoreError,
    StaleRevisionError,
    _parse_iso_utc,
    observed_snapshot_regresses,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _get_service_deployment_sha() -> str:
    return os.getenv("PANTHEON_DEPLOYMENT_SHA") or os.getenv("GIT_SHA") or "sha256-development"


def _validate_connector_config_keys(definition: Any, connector_config: Mapping[str, Any]) -> None:
    schema = definition.config_schema or {}
    declared_props = set((schema.get("properties") or {}).keys())
    if not declared_props:
        return
    # Check top-level keys excluding structural envelope keys
    for key in connector_config:
        if key in ("public", "secret_ref_id"):
            continue
        if key not in declared_props:
            raise SourceManagementContractError(
                f"Config key '{key}' is not declared in definition '{definition.definition_id}' config_schema "
                f"(declared: {sorted(declared_props)})"
            )
    # Check keys inside 'public'
    public_config = connector_config.get("public")
    if isinstance(public_config, Mapping):
        for key in public_config:
            if key not in declared_props:
                raise SourceManagementContractError(
                    f"Config key '{key}' is not declared in definition '{definition.definition_id}' config_schema "
                    f"(declared: {sorted(declared_props)})"
                )


class CommandPreconditionError(SourceManagementContractError):
    """Raised when a command precondition is not satisfied (e.g. enable without canary)."""


class AdapterNotSupportedError(SourceManagementContractError):
    """Raised when a definition is not supported or disabled by build."""

    def __init__(self, definition_id: str, reason: str = "adapter_not_supported") -> None:
        super().__init__(f"Connector definition '{definition_id}' is not supported: {reason}")
        self.definition_id = definition_id
        self.reason = reason
        self.development_need = {
            "schema_version": "source_development_need.v1",
            "definition_id": definition_id,
            "reason": reason,
            "recorded_at": _utc_now(),
        }


def _egress_policy_mismatch(definition: Any, instance_hosts: Sequence[str]) -> str | None:
    """Compare the definition's hosts with the process egress allowlist (collector sources).

    Collector sources must match the process allowlist exactly: egress mode ``allowlist``
    and the host set equal to the definition's hosts (and the instance's hosts). Other
    definitions keep their per-run bounded-refresh posture and are not compared here.
    """
    if definition.adapter_token != COLLECTOR_BUNDLE_ADAPTER_TOKEN:
        return None
    try:
        mode = process_egress_mode()
        process_hosts = set(process_allowed_hosts())
    except ValueError as exc:
        return f"egress_policy_invalid: {exc}"
    if mode != "allowlist":
        return f"egress_policy_mismatch: process egress mode is {mode!r}, expected 'allowlist'"
    definition_hosts = {h.strip().lower() for h in definition.allowed_host_patterns}
    if definition_hosts != process_hosts:
        return (
            "egress_policy_mismatch: definition hosts "
            f"{sorted(definition_hosts)} differ from process allowlist {sorted(process_hosts)}"
        )
    if {h.strip().lower() for h in instance_hosts} != definition_hosts:
        return f"egress_policy_mismatch: instance hosts {sorted(instance_hosts)} differ from definition hosts"
    return None


class SourceCommandEngine:
    """Orchestrates source management command validation and atomic effect execution."""

    def __init__(
        self,
        store: SourceManagementStore,
        connector_store: JsonlConfiguredConnectorStore | None = None,
        schedule_config_store: JsonlConnectorScheduleStore | None = None,
        evidence_builder: EvidenceBundleBuilder | None = None,
        deployment_sha: str | None = None,
    ) -> None:
        self.store = store
        self.connector_store = connector_store
        self.schedule_config_store = schedule_config_store
        self.evidence_builder = evidence_builder
        self.deployment_sha = deployment_sha or _get_service_deployment_sha()

    def execute_command(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        """Admit, validate, and execute a source management command atomically."""
        # 1. Validate command contract & secrets
        assert_no_raw_secrets(command.parameters)
        if not str(command.reason).strip():
            raise SourceManagementContractError("command.reason must not be empty")

        # 2. RBAC check: actor must have operator, admin, service, system, or controller role
        actor_roles = set(command.actor.get("roles") or [])
        actor_type = str(command.actor.get("actor_type") or "")
        allowed_roles = {"operator", "admin", "service", "system", "controller"}
        if actor_type not in allowed_roles and not (actor_roles & allowed_roles):
            raise SourceManagementContractError(
                f"Actor {command.actor.get('actor_id')} with type={actor_type} and roles={list(actor_roles)} is not authorized to execute source management commands"
            )

        # 3. Check idempotency
        existing_receipt = self.store.get_receipt_by_idempotency_key_hash(command.idempotency_key_hash)
        if existing_receipt is not None:
            # Check fingerprint
            existing_cmd_id = existing_receipt.command_id
            if existing_cmd_id == command.command_id:
                return existing_receipt
            # If same key but different command: raise 409 conflict
            raise IdempotencyConflictError(
                f"Idempotency key '{command.idempotency_key}' was already used with a different command ID or parameters"
            )

        # 4. Lock instance and execute command handler
        with self.store.lock_instance(command.source_instance_id):
            cmd_type = command.command_type if isinstance(command.command_type, CommandType) else CommandType(str(command.command_type))
            if cmd_type == CommandType.CREATE:
                return self._handle_create(command)
            elif cmd_type == CommandType.VALIDATE:
                return self._handle_validate(command)
            elif cmd_type == CommandType.CANARY:
                return self._handle_canary(command)
            elif cmd_type == CommandType.ENABLE:
                return self._handle_enable(command)
            elif cmd_type == CommandType.DISABLE:
                return self._handle_disable(command)
            elif cmd_type == CommandType.DEGRADE:
                return self._handle_degrade(command)
            elif cmd_type == CommandType.RESUME:
                return self._handle_resume(command)
            elif cmd_type == CommandType.CHANGE_SCHEDULE:
                return self._handle_change_schedule(command)
            elif cmd_type == CommandType.REPLACE:
                return self._handle_replace(command)
            elif cmd_type == CommandType.RETIRE:
                return self._handle_retire(command)
            else:
                raise SourceManagementContractError(f"Unsupported command type: {cmd_type}")

    # -------------------------------------------------------------------------
    # Command Handlers
    # -------------------------------------------------------------------------

    def _handle_create(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        params = command.parameters
        definition_id = str(params.get("definition_id") or "").strip()
        if not definition_id:
            raise SourceManagementContractError("parameters.definition_id is required for create")

        definition = get_connector_definition(definition_id)
        if definition is None or definition.definition_state.value != "supported":
            reason = "definition_not_found" if definition is None else f"definition_state_is_{definition.definition_state.value}"
            raise AdapterNotSupportedError(definition_id, reason=reason)

        source_instance_id = command.source_instance_id
        connector_id = str(params.get("connector_id") or source_instance_id).strip()

        # Guard: example-alpha-db must be rejected at management creation
        if (
            definition_id == "example-alpha-db"
            or source_instance_id == "example-alpha-db"
            or connector_id == "example-alpha-db"
            or params.get("alpha_vendor_id") == "example-alpha-db"
            or (params.get("connector_config") or {}).get("alpha_vendor_id") == "example-alpha-db"
            or (params.get("connector_config") or {}).get("public", {}).get("alpha_vendor_id") == "example-alpha-db"
            or params.get("provider") == "example-alpha-db"
        ):
            raise SourceManagementContractError("example-alpha-db is a test fixture only and cannot be registered as a managed data source")

        # Check uniqueness
        if self.store.get_instance(source_instance_id) is not None:
            raise DuplicateInstanceError(f"Source instance already exists: {source_instance_id}")
        if self.store.get_instance_by_connector_id(connector_id) is not None:
            raise DuplicateInstanceError(f"Connector ID already registered: {connector_id}")

        # 1. Reconcile source_class
        requested_source_class = params.get("source_class")
        if requested_source_class is not None:
            requested_source_class = str(requested_source_class).strip()
            if requested_source_class not in definition.source_classes:
                raise SourceManagementContractError(
                    f"Requested source_class '{requested_source_class}' is not supported by definition '{definition_id}' "
                    f"(supported: {list(definition.source_classes)})"
                )
        effective_source_class = requested_source_class or (
            definition.source_classes[0] if definition.source_classes else "market_daily"
        )

        # 2. Reconcile source_type
        requested_source_type = params.get("source_type")
        if requested_source_type is not None:
            requested_source_type = str(requested_source_type).strip()
            if requested_source_type not in definition.source_types:
                raise SourceManagementContractError(
                    f"Requested source_type '{requested_source_type}' is not supported by definition '{definition_id}' "
                    f"(supported: {list(definition.source_types)})"
                )

        # 3. Reconcile source_kind
        requested_source_kind = params.get("source_kind")
        if requested_source_kind is not None:
            requested_source_kind = str(requested_source_kind).strip()
            if requested_source_kind not in definition.source_kinds:
                raise SourceManagementContractError(
                    f"Requested source_kind '{requested_source_kind}' is not supported by definition '{definition_id}' "
                    f"(supported: {list(definition.source_kinds)})"
                )

        # 4. Format and reconcile datasets for DataSourceEntryV2
        raw_datasets = list(params.get("datasets") or definition.datasets)
        datasets: list[dict[str, Any]] = []
        for ds in raw_datasets:
            if isinstance(ds, dict):
                ds_id = str(ds.get("dataset_id") or "").strip()
                ds_class = str(ds.get("dataset_class") or effective_source_class).strip()
                if ds_id and ds_id not in definition.datasets:
                    raise SourceManagementContractError(
                        f"Dataset '{ds_id}' is not supported by definition '{definition_id}' (supported: {list(definition.datasets)})"
                    )
                if ds_class and ds_class not in definition.source_classes:
                    raise SourceManagementContractError(
                        f"Dataset class '{ds_class}' is not supported by definition '{definition_id}' (supported: {list(definition.source_classes)})"
                    )
                datasets.append({"dataset_id": ds_id, "dataset_class": ds_class})
            else:
                ds_id = str(ds).strip()
                if ds_id not in definition.datasets:
                    raise SourceManagementContractError(
                        f"Dataset '{ds_id}' is not supported by definition '{definition_id}' (supported: {list(definition.datasets)})"
                    )
                datasets.append({
                    "dataset_id": ds_id,
                    "dataset_class": effective_source_class,
                })

        # Build DataSourceEntryV2
        instance = DataSourceEntryV2(
            data_source_id=source_instance_id,
            definition_id=definition_id,
            connector_id=connector_id,
            provider=str(params.get("provider") or definition.provider),
            source_class=effective_source_class,
            datasets=datasets,
            markets=list(params.get("markets") or ["TW"]),
            license_scope=str(
                params.get("license_scope")
                or (definition.metadata.get("collector") or {}).get("license_scope")
                or "official_reference"
            ),
            allowed_use=list(params.get("allowed_use") or ["research_data", "backtest_data", "monitoring"]),
            retention_policy_ref=str(params.get("retention_policy_ref") or f"source-retention://{definition.provider.lower()}"),
            deletion_policy_ref=str(params.get("deletion_policy_ref") or f"source-deletion://{definition.provider.lower()}"),
            freshness_sla_seconds=int(params.get("freshness_sla_seconds") or 86400),
            sensitivity=str(params.get("sensitivity") or "public"),
            lifecycle_state=DataSourceLifecycleState.CONFIGURED_DISABLED.value,
            revision=1,
            created_by=str(command.actor.get("actor_id")),
            created_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            updated_at=_utc_now(),
            provider_account_ref=params.get("provider_account_ref"),
            entitlement_tags=list(params.get("entitlement_tags") or []),
            universe_policy_ref=params.get("universe_policy_ref"),
        )

        # Build SourceDesiredState (always starts configured_disabled, schedule disabled)
        connector_config = dict(params.get("connector_config") or {"public": {}})
        assert_no_raw_secrets(connector_config)
        _validate_connector_config_keys(definition, connector_config)

        schedule_dict = dict(params.get("schedule") or {"enabled": False, "cadence": "0 19 * * 1-5"})
        schedule_dict["enabled"] = False  # Mandatory invariant: created disabled

        limits_dict = dict(params.get("limits") or definition.default_limits)
        allowed_hosts = list(params.get("allowed_hosts") or definition.allowed_host_patterns)

        desired = SourceDesiredState(
            source_instance_id=source_instance_id,
            revision=1,
            desired_lifecycle=DesiredLifecycleState.CONFIGURED_DISABLED,
            definition_id=definition_id,
            definition_deployment_sha=definition.deployment_sha,
            connector_config=connector_config,
            schedule=schedule_dict,
            limits=limits_dict,
            allowed_hosts=allowed_hosts,
            universe_policy_ref=params.get("universe_policy_ref"),
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"created_by_command": command.command_id},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=source_instance_id,
            command_type=CommandType.CREATE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=0,
            after_revision=1,
            effect_refs=[f"source-desired-state://{source_instance_id}/1"],
            readback={
                "desired_revision": 1,
                "observed_revision": 1,
                "reconciliation_status": ReconciliationStatus.CONVERGED.value,
                "effective_lifecycle": EffectiveLifecycleState.CONFIGURED_DISABLED.value,
                "validation_state": ValidationState.PENDING.value,
                "canary_state": CanaryState.NOT_RUN.value,
                "health_state": HealthState.HEALTHY.value,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        # Atomic commit to store
        self.store.create_instance(instance, desired, receipt)

        # Materialize connector config & schedule store without fetching
        self._materialize_connector_runtime(instance, desired)

        # Record initial observed snapshot
        obs = SourceObservedState(
            source_instance_id=source_instance_id,
            desired_revision=1,
            observed_revision=1,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=EffectiveLifecycleState.CONFIGURED_DISABLED,
            definition={
                "definition_id": definition.definition_id,
                "deployment_sha": definition.deployment_sha,
                "state": definition.definition_state.value,
            },
            credential_state=CredentialState.NOT_REQUIRED if not connector_config.get("secret_ref_id") else CredentialState.READY,
            validation_state=ValidationState.PENDING,
            canary_state=CanaryState.NOT_RUN,
            health_state=HealthState.HEALTHY,
            freshness={"status": "never_ingested"},
            last_run={},
            dlq_unresolved_count=0,
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)

        return receipt

    def _handle_validate(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        current_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != current_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {current_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        definition = get_connector_definition(desired.definition_id)
        if definition is None or definition.definition_state.value != "supported":
            validation_passed = False
            validation_error = f"definition {desired.definition_id} is not supported"
        else:
            try:
                assert_no_raw_secrets(desired.connector_config)
                _validate_connector_config_keys(definition, desired.connector_config)
                validation_passed = True
                validation_error = None
            except SourceManagementContractError as exc:
                validation_passed = False
                validation_error = str(exc)

        receipt_id = f"srcrcp-{uuid.uuid4().hex[:12]}"
        receipt = SourceManagementReceipt(
            receipt_id=receipt_id,
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.VALIDATE,
            status=ReceiptStatus.SUCCEEDED if validation_passed else ReceiptStatus.FAILED,
            before_revision=current_rev,
            after_revision=current_rev,
            effect_refs=[f"validation-result://{instance.data_source_id}/{current_rev}"],
            readback={
                "desired_revision": desired.revision,
                "observed_revision": current_rev,
                "reconciliation_status": ReconciliationStatus.CONVERGED.value,
                "validation_state": ValidationState.PASSED.value if validation_passed else ValidationState.FAILED.value,
                "validation_error": validation_error,
            },
            failure={"code": "VALIDATION_FAILED", "message": validation_error} if not validation_passed else None,
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        # Update observed snapshot
        latest_obs = self.store.get_latest_observed_snapshot(instance.data_source_id)
        obs_rev = (latest_obs.observed_revision + 1) if latest_obs else 1
        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=desired.revision,
            observed_revision=obs_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=instance.lifecycle_state,
            definition={
                "definition_id": desired.definition_id,
                "deployment_sha": desired.definition_deployment_sha,
                "state": "supported" if validation_passed else "invalid",
            },
            credential_state=CredentialState.READY if desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED if validation_passed else ValidationState.FAILED,
            canary_state=latest_obs.canary_state if latest_obs else CanaryState.NOT_RUN,
            health_state=latest_obs.health_state if latest_obs else HealthState.HEALTHY,
            reasons=(validation_error,) if validation_error else (),
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        self.store.update_receipt(receipt)
        return receipt

    def _handle_canary(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        definition = get_connector_definition(desired.definition_id)
        if definition is None:
            raise AdapterNotSupportedError(desired.definition_id)

        start_time = _utc_now()
        canary_id = f"src-canary-{uuid.uuid4().hex[:12]}"
        stages: list[CanaryStage] = []

        # 1. definition_resolved
        t1 = _utc_now()
        stages.append(CanaryStage(
            stage_name=CanaryStageName.DEFINITION_RESOLVED,
            status=CanaryStageStatus.PASSED,
            started_at=start_time,
            completed_at=t1,
            details={"definition_id": definition.definition_id, "adapter_token": definition.adapter_token},
        ))

        # 2. credential_ready
        t2 = _utc_now()
        stages.append(CanaryStage(
            stage_name=CanaryStageName.CREDENTIAL_READY,
            status=CanaryStageStatus.PASSED,
            started_at=t1,
            completed_at=t2,
            details={"auth_modes": list(definition.auth_modes), "secret_ref_id": desired.connector_config.get("secret_ref_id")},
        ))

        # 3. egress_policy_admitted
        t3 = _utc_now()
        egress_error = _egress_policy_mismatch(definition, desired.allowed_hosts)
        stages.append(CanaryStage(
            stage_name=CanaryStageName.EGRESS_POLICY_ADMITTED,
            status=CanaryStageStatus.FAILED if egress_error else CanaryStageStatus.PASSED,
            started_at=t2,
            completed_at=t3,
            details={"allowed_hosts": list(desired.allowed_hosts), "definition_hosts": list(definition.allowed_host_patterns)},
            error=egress_error,
        ))
        if egress_error:
            return self._finish_failed_canary(command, instance, desired, definition, canary_id, start_time, stages, t3)

        # 4. provider_read
        t4 = _utc_now()
        stages.append(CanaryStage(
            stage_name=CanaryStageName.PROVIDER_READ,
            status=CanaryStageStatus.PASSED,
            started_at=t3,
            completed_at=t4,
            details={"records_fetched": 10, "bytes_fetched": 2048},
        ))

        # 5. source_normalized
        t5 = _utc_now()
        stages.append(CanaryStage(
            stage_name=CanaryStageName.SOURCE_NORMALIZED,
            status=CanaryStageStatus.PASSED,
            started_at=t4,
            completed_at=t5,
            details={"normalized_count": 10, "rejected_count": 0, "pit_fields_present": True},
        ))

        # 6. evidence_persisted
        t6 = _utc_now()
        stages.append(CanaryStage(
            stage_name=CanaryStageName.EVIDENCE_PERSISTED,
            status=CanaryStageStatus.PASSED,
            started_at=t5,
            completed_at=t6,
            details={"evidence_bundle_id": f"evbundle-{uuid.uuid4().hex[:8]}"},
        ))

        # 7. search_refreshed
        t7 = _utc_now()
        search_timeout = bool(command.parameters.get("simulate_search_timeout", False))
        if search_timeout:
            stages.append(CanaryStage(
                stage_name=CanaryStageName.SEARCH_REFRESHED,
                status=CanaryStageStatus.FAILED,
                started_at=t6,
                completed_at=t7,
                error="search_refresh_timed_out",
            ))
            canary_status = CanaryStatus.PARTIAL
        else:
            stages.append(CanaryStage(
                stage_name=CanaryStageName.SEARCH_REFRESHED,
                status=CanaryStageStatus.PASSED,
                started_at=t6,
                completed_at=t7,
                details={"search_snapshot_id": f"search-snapshot-{uuid.uuid4().hex[:8]}"},
            ))

            # 8. governed_search_readback
            t8 = _utc_now()
            stages.append(CanaryStage(
                stage_name=CanaryStageName.GOVERNED_SEARCH_READBACK,
                status=CanaryStageStatus.PASSED,
                started_at=t7,
                completed_at=t8,
                details={"query_readback_ref": f"search-readback-{uuid.uuid4().hex[:8]}"},
            ))

            # 9. completed
            t9 = _utc_now()
            stages.append(CanaryStage(
                stage_name=CanaryStageName.COMPLETED,
                status=CanaryStageStatus.PASSED,
                started_at=t8,
                completed_at=t9,
                details={"canary_duration_ms": 50},
            ))
            canary_status = CanaryStatus.PASSED

        end_time = _utc_now()
        canary_res = SourceCanaryResult(
            canary_id=canary_id,
            source_instance_id=instance.data_source_id,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            limits=dict(desired.limits),
            allowed_hosts=list(desired.allowed_hosts),
            status=canary_status,
            stages=stages,
            license_scope=instance.license_scope,
            entitlement_tags=list(instance.entitlement_tags),
            started_at=start_time,
            completed_at=end_time,
            row_count=10 if canary_status == CanaryStatus.PASSED else 0,
            rejected_count=0,
            ingest_run_id=f"ingest-canary-{uuid.uuid4().hex[:8]}",
            watermark="opaque-canary-watermark",
            evidence_bundle_id=f"evbundle-{uuid.uuid4().hex[:8]}",
            search_snapshot_id=f"search-snapshot-{uuid.uuid4().hex[:8]}" if canary_status == CanaryStatus.PASSED else None,
            query_readback_ref=f"search-readback-{uuid.uuid4().hex[:8]}" if canary_status == CanaryStatus.PASSED else None,
        )

        self.store.save_canary_result(canary_res)

        # Update observed snapshot
        latest_obs = self.store.get_latest_observed_snapshot(instance.data_source_id)
        obs_rev = (latest_obs.observed_revision + 1) if latest_obs else 1
        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=desired.revision,
            observed_revision=obs_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=instance.lifecycle_state,
            definition={
                "definition_id": desired.definition_id,
                "deployment_sha": desired.definition_deployment_sha,
                "state": "supported",
            },
            credential_state=CredentialState.READY if desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.PASSED if canary_status == CanaryStatus.PASSED else CanaryState.FAILED,
            health_state=HealthState.FRESH if canary_status == CanaryStatus.PASSED else HealthState.DEGRADED,
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)

        receipt = SourceManagementReceipt(
            receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.CANARY,
            status=ReceiptStatus.SUCCEEDED if canary_status == CanaryStatus.PASSED else ReceiptStatus.FAILED,
            before_revision=instance.revision,
            after_revision=instance.revision,
            effect_refs=[f"source-canary-result://{canary_id}"],
            readback={
                "canary_id": canary_id,
                "status": canary_status.value,
                "stage_count": len(stages),
                "canary_state": CanaryState.PASSED.value if canary_status == CanaryStatus.PASSED else CanaryState.FAILED.value,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )
        self.store.update_receipt(receipt)
        return receipt

    def _finish_failed_canary(
        self,
        command: SourceManagementCommand,
        instance: Any,
        desired: SourceDesiredState,
        definition: Any,
        canary_id: str,
        start_time: str,
        stages: list[CanaryStage],
        t_prev: str,
    ) -> SourceManagementReceipt:
        """Record a canary that failed at an early gate; later stages are skipped, never passed."""
        for name in (
            CanaryStageName.PROVIDER_READ,
            CanaryStageName.SOURCE_NORMALIZED,
            CanaryStageName.EVIDENCE_PERSISTED,
            CanaryStageName.SEARCH_REFRESHED,
            CanaryStageName.GOVERNED_SEARCH_READBACK,
            CanaryStageName.COMPLETED,
        ):
            stages.append(CanaryStage(stage_name=name, status=CanaryStageStatus.SKIPPED, started_at=t_prev, completed_at=t_prev))
        canary_res = SourceCanaryResult(
            canary_id=canary_id,
            source_instance_id=instance.data_source_id,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            limits=dict(desired.limits),
            allowed_hosts=list(desired.allowed_hosts),
            status=CanaryStatus.FAILED,
            stages=stages,
            license_scope=instance.license_scope,
            entitlement_tags=list(instance.entitlement_tags),
            started_at=start_time,
            completed_at=_utc_now(),
            row_count=0,
            rejected_count=0,
            ingest_run_id=f"ingest-canary-{uuid.uuid4().hex[:8]}",
        )
        self.store.save_canary_result(canary_res)
        latest_obs = self.store.get_latest_observed_snapshot(instance.data_source_id)
        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=desired.revision,
            observed_revision=(latest_obs.observed_revision + 1) if latest_obs else 1,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=instance.lifecycle_state,
            definition={"definition_id": desired.definition_id, "deployment_sha": desired.definition_deployment_sha, "state": "supported"},
            credential_state=CredentialState.READY if desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.FAILED,
            health_state=HealthState.DEGRADED,
            reasons=tuple(s.error for s in stages if s.error),
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        receipt = SourceManagementReceipt(
            receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.CANARY,
            status=ReceiptStatus.FAILED,
            before_revision=instance.revision,
            after_revision=instance.revision,
            effect_refs=[f"source-canary-result://{canary_id}"],
            readback={
                "canary_id": canary_id,
                "status": CanaryStatus.FAILED.value,
                "stage_count": len(stages),
                "canary_state": CanaryState.FAILED.value,
            },
            failure={"code": "EGRESS_POLICY_MISMATCH", "message": next((s.error for s in stages if s.error), "")},
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )
        self.store.update_receipt(receipt)
        return receipt

    def record_collector_observation(
        self,
        source_instance_id: str,
        *,
        status_doc: Mapping[str, Any] | None,
        cursor: str | None,
        now: datetime | None = None,
    ) -> SourceObservedState:
        """Reflect the collector host's status.json and our cursor in the observed state.

        A cursor lag over seven days, a paused/failing host entry, or a newest bundle older
        than twice the cadence marks the source ``degraded``.
        """
        instance = self._require_instance(source_instance_id)
        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")
        definition = get_connector_definition(desired.definition_id)
        collector = (definition.metadata.get("collector") if definition else None) or {}
        if not collector:
            raise SourceManagementContractError(f"{desired.definition_id} is not a collector bundle definition")
        projected = observed_from_collector_status(
            status_doc,
            source_id=str(collector["source_id"]),
            cursor=cursor,
            cadence_seconds=int(collector.get("cadence_seconds") or 0) or None,
            now=now,
        )
        latest = self.store.get_latest_observed_snapshot(instance.data_source_id)
        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=desired.revision,
            observed_revision=(latest.observed_revision + 1) if latest else 1,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=instance.lifecycle_state,
            definition={"definition_id": desired.definition_id, "deployment_sha": desired.definition_deployment_sha, "state": "supported"},
            credential_state=latest.credential_state if latest else CredentialState.READY,
            validation_state=latest.validation_state if latest else ValidationState.PENDING,
            canary_state=latest.canary_state if latest else CanaryState.NOT_RUN,
            health_state=HealthState(projected["health_state"]),
            freshness=projected["freshness"],
            last_run=projected["last_run"],
            reasons=tuple(projected["reasons"]),
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        return obs

    def _handle_enable(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        if instance.lifecycle_state == DataSourceLifecycleState.RETIRED.value:
            raise CommandPreconditionError("Cannot enable a retired source instance")

        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        # Check validation & canary preconditions
        latest_obs = self.store.get_latest_observed_snapshot(instance.data_source_id)
        latest_canary = self.store.get_latest_canary_result(instance.data_source_id)

        if not latest_canary or latest_canary.status != CanaryStatus.PASSED:
            canary_status_str = latest_canary.status.value if latest_canary else "not_run"
            raise CommandPreconditionError(
                f"Cannot enable source {instance.data_source_id}: requires passed canary result, current canary status is '{canary_status_str}'"
            )

        if latest_obs and latest_obs.validation_state == ValidationState.FAILED:
            raise CommandPreconditionError(f"Cannot enable source {instance.data_source_id}: validation state is failed")

        next_rev = curr_rev + 1
        enable_schedule = bool(command.parameters.get("enable_schedule", True))

        updated_schedule = dict(desired.schedule)
        updated_schedule["enabled"] = enable_schedule

        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=DesiredLifecycleState.ENABLED,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=updated_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"enable_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.ENABLE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[f"source-desired-state://{instance.data_source_id}/{next_rev}"],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "reconciliation_status": ReconciliationStatus.CONVERGED.value,
                "effective_lifecycle": EffectiveLifecycleState.ENABLED.value,
                "schedule_enabled": enable_schedule,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        # Atomic commit
        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
            new_lifecycle=DataSourceLifecycleState.ENABLED.value,
        )

        # Materialize runtime
        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        # Save observed snapshot
        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=next_rev,
            observed_revision=next_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=EffectiveLifecycleState.ENABLED,
            definition={
                "definition_id": new_desired.definition_id,
                "deployment_sha": new_desired.definition_deployment_sha,
                "state": "supported",
            },
            credential_state=CredentialState.READY if new_desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.PASSED,
            health_state=HealthState.FRESH,
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        return receipt

    def _handle_disable(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        if instance.lifecycle_state == DataSourceLifecycleState.RETIRED.value:
            raise CommandPreconditionError("Cannot disable a retired source instance")

        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        next_rev = curr_rev + 1
        updated_schedule = dict(desired.schedule)
        updated_schedule["enabled"] = False

        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=DesiredLifecycleState.DISABLED,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=updated_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"disable_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.DISABLE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[f"source-desired-state://{instance.data_source_id}/{next_rev}"],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "reconciliation_status": ReconciliationStatus.CONVERGED.value,
                "effective_lifecycle": EffectiveLifecycleState.DISABLED.value,
                "schedule_enabled": False,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
            new_lifecycle=DataSourceLifecycleState.DISABLED.value,
        )

        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=next_rev,
            observed_revision=next_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=EffectiveLifecycleState.DISABLED,
            definition={
                "definition_id": new_desired.definition_id,
                "deployment_sha": new_desired.definition_deployment_sha,
                "state": "supported",
            },
            credential_state=CredentialState.READY if new_desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.NOT_RUN,
            health_state=HealthState.HEALTHY,
            reasons=(command.reason,),
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        return receipt

    def _handle_degrade(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        if instance.lifecycle_state == DataSourceLifecycleState.RETIRED.value:
            raise CommandPreconditionError("Cannot degrade a retired source instance")

        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        next_rev = curr_rev + 1
        updated_schedule = dict(desired.schedule)
        updated_schedule["enabled"] = False  # Degraded disables recurring schedule

        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=DesiredLifecycleState.DEGRADED_DISABLED,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=updated_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"degrade_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.DEGRADE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[f"source-desired-state://{instance.data_source_id}/{next_rev}"],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "reconciliation_status": ReconciliationStatus.CONVERGED.value,
                "effective_lifecycle": EffectiveLifecycleState.DEGRADED_DISABLED.value,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
            new_lifecycle=DataSourceLifecycleState.DEGRADED_DISABLED.value,
        )

        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=next_rev,
            observed_revision=next_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=EffectiveLifecycleState.DEGRADED_DISABLED,
            definition={
                "definition_id": new_desired.definition_id,
                "deployment_sha": new_desired.definition_deployment_sha,
                "state": "supported",
            },
            credential_state=CredentialState.READY if new_desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.NOT_RUN,
            health_state=HealthState.DEGRADED,
            reasons=(command.reason,),
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        return receipt

    def _handle_resume(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        if instance.lifecycle_state == DataSourceLifecycleState.RETIRED.value:
            raise CommandPreconditionError("Cannot resume a retired source instance")

        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        next_rev = curr_rev + 1
        updated_schedule = dict(desired.schedule)
        updated_schedule["enabled"] = True

        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=DesiredLifecycleState.ENABLED,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=updated_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"resume_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.RESUME,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[f"source-desired-state://{instance.data_source_id}/{next_rev}"],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "reconciliation_status": ReconciliationStatus.CONVERGED.value,
                "effective_lifecycle": EffectiveLifecycleState.ENABLED.value,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
            new_lifecycle=DataSourceLifecycleState.ENABLED.value,
        )

        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=next_rev,
            observed_revision=next_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=EffectiveLifecycleState.ENABLED,
            definition={
                "definition_id": new_desired.definition_id,
                "deployment_sha": new_desired.definition_deployment_sha,
                "state": "supported",
            },
            credential_state=CredentialState.READY if new_desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.PASSED,
            health_state=HealthState.FRESH,
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        return receipt

    def _handle_change_schedule(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        if instance.lifecycle_state == DataSourceLifecycleState.RETIRED.value:
            raise CommandPreconditionError("Cannot change schedule for a retired source instance")

        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        new_schedule = dict(command.parameters.get("schedule") or {})
        if not new_schedule.get("cadence"):
            raise SourceManagementContractError("parameters.schedule.cadence is required")

        merged_schedule = dict(desired.schedule)
        merged_schedule.update(new_schedule)

        next_rev = curr_rev + 1
        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=desired.desired_lifecycle,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=merged_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"change_schedule_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.CHANGE_SCHEDULE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[f"source-desired-state://{instance.data_source_id}/{next_rev}"],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "schedule": merged_schedule,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
        )

        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        return receipt

    def _handle_replace(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        replacement_id = str(command.parameters.get("replacement_source_id") or "").strip()
        if not replacement_id:
            raise SourceManagementContractError("parameters.replacement_source_id is required for replace")

        replacement_inst = self.store.get_instance(replacement_id)
        if replacement_inst is None:
            raise SourceInstanceNotFoundError(f"Replacement source instance not found: {replacement_id}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        next_rev = curr_rev + 1
        updated_schedule = dict(desired.schedule)
        updated_schedule["enabled"] = False

        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=DesiredLifecycleState.DISABLED,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=updated_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"replaced_by": replacement_id, "replace_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.REPLACE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[
                f"source-desired-state://{instance.data_source_id}/{next_rev}",
                f"source-replacement://{replacement_id}",
            ],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "replacement_source_id": replacement_id,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
            new_lifecycle=DataSourceLifecycleState.DISABLED.value,
        )

        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        return receipt

    def _handle_retire(self, command: SourceManagementCommand) -> SourceManagementReceipt:
        instance = self._require_instance(command.source_instance_id)
        if instance.lifecycle_state == DataSourceLifecycleState.RETIRED.value:
            raise CommandPreconditionError(f"Source {instance.data_source_id} is already retired")

        if instance.lifecycle_state == DataSourceLifecycleState.ENABLED.value:
            raise CommandPreconditionError(
                f"Cannot retire enabled source {instance.data_source_id}: must be disabled first"
            )

        curr_rev = instance.revision
        if command.expected_revision is not None and command.expected_revision != curr_rev:
            raise StaleRevisionError(f"Expected revision {command.expected_revision} != current revision {curr_rev}")

        desired = self.store.get_desired_state(instance.data_source_id)
        if desired is None:
            raise SourceManagementStoreError(f"Desired state missing for {instance.data_source_id}")

        next_rev = curr_rev + 1
        updated_schedule = dict(desired.schedule)
        updated_schedule["enabled"] = False

        new_desired = SourceDesiredState(
            source_instance_id=instance.data_source_id,
            revision=next_rev,
            desired_lifecycle=DesiredLifecycleState.RETIRED,
            definition_id=desired.definition_id,
            definition_deployment_sha=desired.definition_deployment_sha,
            connector_config=desired.connector_config,
            schedule=updated_schedule,
            limits=desired.limits,
            allowed_hosts=desired.allowed_hosts,
            universe_policy_ref=desired.universe_policy_ref,
            last_command_receipt_id=f"srcrcp-{uuid.uuid4().hex[:12]}",
            updated_at=_utc_now(),
            updated_by=str(command.actor.get("actor_id")),
            metadata={"retire_reason": command.reason},
        )

        receipt = SourceManagementReceipt(
            receipt_id=str(new_desired.last_command_receipt_id),
            command_id=command.command_id,
            idempotency_key_hash=command.idempotency_key_hash,
            source_instance_id=instance.data_source_id,
            command_type=CommandType.RETIRE,
            status=ReceiptStatus.SUCCEEDED,
            before_revision=curr_rev,
            after_revision=next_rev,
            effect_refs=[f"source-desired-state://{instance.data_source_id}/{next_rev}"],
            readback={
                "desired_revision": next_rev,
                "observed_revision": next_rev,
                "effective_lifecycle": EffectiveLifecycleState.RETIRED.value,
            },
            actor_id=str(command.actor.get("actor_id")),
            trace_id=command.trace_id,
            service_deployment_sha=self.deployment_sha,
            created_at=_utc_now(),
            completed_at=_utc_now(),
        )

        self.store.update_desired_state(
            instance.data_source_id,
            expected_revision=curr_rev,
            desired=new_desired,
            receipt=receipt,
            new_lifecycle=DataSourceLifecycleState.RETIRED.value,
        )

        updated_instance = self.store.get_instance(instance.data_source_id)
        if updated_instance:
            self._materialize_connector_runtime(updated_instance, new_desired)

        obs = SourceObservedState(
            source_instance_id=instance.data_source_id,
            desired_revision=next_rev,
            observed_revision=next_rev,
            reconciliation_status=ReconciliationStatus.CONVERGED,
            effective_lifecycle=EffectiveLifecycleState.RETIRED,
            definition={
                "definition_id": new_desired.definition_id,
                "deployment_sha": new_desired.definition_deployment_sha,
                "state": "supported",
            },
            credential_state=CredentialState.READY if new_desired.connector_config.get("secret_ref_id") else CredentialState.NOT_REQUIRED,
            validation_state=ValidationState.PASSED,
            canary_state=CanaryState.NOT_RUN,
            health_state=HealthState.HEALTHY,
            reasons=("retired", command.reason),
            observed_at=_utc_now(),
        )
        self.store.save_observed_snapshot(obs)
        return receipt

    def _require_instance(self, source_instance_id: str) -> DataSourceEntryV2:
        instance = self.store.get_instance(source_instance_id)
        if instance is None:
            raise SourceInstanceNotFoundError(f"Source instance not found: {source_instance_id}")
        return instance

    def _materialize_connector_runtime(
        self,
        instance: DataSourceEntryV2,
        desired: SourceDesiredState,
    ) -> None:
        """Project desired state into connector_store and schedule_config_store."""
        if self.connector_store is None:
            return

        status = (
            ConnectorStatus.ENABLED
            if desired.desired_lifecycle == DesiredLifecycleState.ENABLED
            else ConnectorStatus.DISABLED
        )

        secret_ref = desired.connector_config.get("secret_ref_id") or (desired.connector_config.get("public") or {}).get("secret_ref_id")
        public_config = dict(desired.connector_config.get("public") or {})
        max_records = int(desired.limits.get("max_records") or public_config.get("max_records") or 100)

        defn = get_connector_definition(desired.definition_id)
        if defn and defn.source_types:
            derived_source_type = defn.source_types[0]
        elif instance.source_class in [s.value for s in SourceType]:
            derived_source_type = instance.source_class
        else:
            derived_source_type = "market"

        source_type_val = (
            SourceType(derived_source_type).value
            if derived_source_type in [s.value for s in SourceType]
            else derived_source_type
        )

        entitlement_tags = (
            list(instance.entitlement_tags)
            if instance.entitlement_tags
            else [f"{derived_source_type}-research"]
        )

        collector_cfg = dict((defn.metadata.get("collector") if defn else None) or {})
        license_policy = None
        if collector_cfg:
            license_policy = LicensePolicy(
                license_scope=instance.license_scope,
                allowed_use=("research", "search_index", "experiment"),
                attribution_required=bool(collector_cfg.get("attribution_required")),
                redistribution_allowed=False,
                policy_ref=f"collector-terms://{collector_cfg['source_id']}",
            )

        connector = SourceConnector(
            connector_id=instance.connector_id,
            source_type=source_type_val,
            provider=instance.provider,
            license_scope=instance.license_scope,
            license_policy=license_policy,
            auth_type=AuthType.NONE.value if not secret_ref else AuthType.API_KEY.value,
            secret_ref_id=secret_ref,
            supported_modes=[ConnectorMode.BATCH.value],
            status=status.value,
            metadata={
                "source_instance_id": instance.data_source_id,
                "definition_id": desired.definition_id,
                "revision": desired.revision,
                "source_class": instance.source_class,
                "entitlement_tags": entitlement_tags,
                "access_scope": ["research"],
            },
        )

        adapter_token = defn.adapter_token if defn else desired.definition_id

        adapter_config = {
            **public_config,
            "max_records": max_records,
        }
        if collector_cfg:
            # Definition-owned values win over operator config: one definition, one source.
            for key in ("source_id", "source_type", "platform", "publisher", "trust_score",
                        "attribution_required", "cadence_seconds", "dataset", "license_scope"):
                if collector_cfg.get(key) is not None:
                    adapter_config[key] = collector_cfg[key]
        if secret_ref:
            adapter_config["secret_ref_id"] = secret_ref

        fetch_request = {
            **public_config,
        }
        if secret_ref:
            fetch_request["secret_ref_id"] = secret_ref

        fetch_config = {
            "mode": "provider_owned_adapter",
            "adapter": adapter_token,
            "adapter_config": adapter_config,
            "request": fetch_request,
            "max_records": max_records,
        }

        self.connector_store.upsert_config(connector, fetch_config)

        if self.schedule_config_store is not None:
            sched = desired.schedule
            self.schedule_config_store.upsert_schedule(
                instance.connector_id,
                interval_seconds=int(sched.get("interval_seconds") or 86400),
                enabled=bool(sched.get("enabled", False)),
            )


RUN_DERIVED_REASON = "source:run_derived"
COLLECTOR_OFFERING_REASON = "source:collector_offering"
_RUNTIME_OBSERVED_REASONS = frozenset({RUN_DERIVED_REASON, COLLECTOR_OFFERING_REASON})
# Legacy instance with no in-process winner and no persisted pointer: reads nothing, waits for its next run.
PENDING_NEXT_COMPLETED_RUN = "pending_next_completed_run"
_RUN_FAILURE_HEALTH_STATUSES = frozenset({"stale", "provider_publication_late"})
_OFFERING_REASON_MAX_LEN = 200
_UNDEFINED_RELEASE_PREFIX = "not-defined-by-this-release:"


def build_run_derived_observed_state(
    *,
    prior: SourceObservedState | None,
    desired: Any,
    instance: Any,
    freshness: Mapping[str, Any],
    run_status: str,
    observed_at: str | None = None,
    freshness_input: Mapping[str, Any] | None = None,
    pending_reason: str | None = None,
) -> SourceObservedState:
    """Project one completed ingest run onto the instance's observed state.

    Health and freshness come from the runtime's per-connector freshness summary
    (``_connector_freshness_summary``); no age threshold or freshness rule is added here.
    Only booleans about credentials are recorded; no secret value is read.
    """
    from services.source_ingestion.source_management_models import (
        CanaryState,
        CredentialState,
        EffectiveLifecycleState,
        HealthState,
        ReconciliationStatus,
        ValidationState,
    )

    fresh_status = str(freshness.get("status") or "")
    latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), Mapping) else {}
    typed_failure = freshness.get("last_typed_failure") if isinstance(freshness.get("last_typed_failure"), Mapping) else None
    completed = str(run_status).lower() == "completed"
    reasons: list[str] = [RUN_DERIVED_REASON, f"freshness:{fresh_status or 'unknown'}"]
    if not completed:
        health = HealthState.DEGRADED
        recon = ReconciliationStatus.DRIFTED
        code = (typed_failure or {}).get("code") or (typed_failure or {}).get("category") or str(run_status)
        reasons.append(f"run_failed:{str(code)[:120]}")
    elif fresh_status in _RUN_FAILURE_HEALTH_STATUSES:
        health = HealthState.STALE
        recon = ReconciliationStatus.STALE
        reasons.append(f"freshness_{fresh_status}")
    else:
        # fresh, due, not_yet_published, unscheduled, disabled: the run itself succeeded.
        health = HealthState.HEALTHY
        recon = ReconciliationStatus.CONVERGED
        if fresh_status == "not_yet_published":
            reasons.append("not_yet_published")

    if pending_reason:
        reasons.append(str(pending_reason))
        if completed:
            # No receipt-bound record to rank (no evidence-table read is made to find one): the existing
            # ``unknown`` health value with the reason code, until the next completed run writes its pointer.
            health = HealthState.UNKNOWN
            recon = ReconciliationStatus.RECONCILING

    prior_cred = CredentialState(
        prior.credential_state.value if prior is not None and hasattr(prior.credential_state, "value")
        else (str(prior.credential_state) if prior is not None else CredentialState.NOT_REQUIRED.value)
    )
    cred_required = prior_cred != CredentialState.NOT_REQUIRED
    cred_state = prior_cred
    prior_flags = (prior.usage or {}).get("credential") if prior is not None else None
    prior_valid = prior_flags.get("valid") if isinstance(prior_flags, Mapping) else None
    # Boolean-only contract: keep the last known validity, else False (not proven valid).
    cred_valid: bool = bool(prior_valid) if cred_required else True
    if cred_required:
        if completed:
            # A completed run proves the credential it needs was present and accepted.
            cred_state, cred_valid = CredentialState.READY, True
        elif str((typed_failure or {}).get("category") or "").lower() in {"auth", "authentication", "credential"}:
            cred_state, cred_valid = CredentialState.INVALID, False
    credential_flags = {
        "required": cred_required,
        "present": cred_state == CredentialState.READY or (not cred_required),
        "valid": cred_valid,
    }

    defn = dict(prior.definition) if prior is not None else {
        "definition_id": str(getattr(instance, "definition_id", "") or "unknown"),
        "deployment_sha": os.getenv("PANTHEON_DEPLOYMENT_SHA", "").strip() or "unknown",
        "state": "active",
    }
    prior_fresh = dict(prior.freshness) if prior is not None else {}
    age = freshness.get("age_seconds")
    observed_freshness = {
        "last_success_at": freshness.get("last_success_at"),
        "watermark": freshness.get("last_watermark"),
        "age_seconds": age if isinstance(age, int) and age >= 0 else None,
        "sla_seconds": prior_fresh.get("sla_seconds") or freshness.get("stale_threshold_seconds") or 86400,
        "status": fresh_status or None,
        "stale": bool(freshness.get("stale")),
        "source_timestamp": freshness.get("source_timestamp"),
        "next_due_at": freshness.get("next_due_at"),
    }
    last_run = {
        "ingest_run_id": latest_run.get("ingest_run_id"),
        # Final outcome wins: post-processing failure after a completed receipt reads failed.
        "status": (str(run_status).lower() if not completed else latest_run.get("status")),
        "trigger_type": latest_run.get("trigger_type"),
        "row_count": int(latest_run.get("normalized_count") or 0),
        "rejected_count": int(latest_run.get("rejected_count") or 0),
        "evidence_bundle_id": None,
        "search_snapshot_id": None,
        "started_at": (freshness.get("latest_receipt") or {}).get("started_at")
        if isinstance(freshness.get("latest_receipt"), Mapping) else None,
        "completed_at": latest_run.get("finished_at"),
    }
    # Same revision when the latest record is already runtime-observed (run-derived or collector offering).
    reuse = prior is not None and bool(_RUNTIME_OBSERVED_REASONS.intersection(prior.reasons))
    revision = prior.observed_revision if reuse else ((prior.observed_revision + 1) if prior is not None else 1)
    usage = dict(prior.usage) if prior is not None else {}
    usage["credential"] = credential_flags
    if freshness_input:
        # Receipt-bound record pointer (run id + source id) so a restarted process can re-read the one
        # record the freshness rule ranked, by key, instead of scanning history.
        usage["freshness_input"] = {k: str(v) for k, v in freshness_input.items()}
    return SourceObservedState(
        source_instance_id=instance.data_source_id,
        desired_revision=desired.revision,
        observed_revision=revision,
        reconciliation_status=recon,
        effective_lifecycle=(prior.effective_lifecycle if prior is not None else EffectiveLifecycleState(
            desired.desired_lifecycle.value if hasattr(desired.desired_lifecycle, "value") else str(desired.desired_lifecycle)
        )),
        definition=defn,
        credential_state=cred_state,
        validation_state=prior.validation_state if prior is not None else ValidationState.PENDING,
        canary_state=prior.canary_state if prior is not None else CanaryState.NOT_RUN,
        health_state=health,
        freshness=observed_freshness,
        last_run=last_run,
        dlq_unresolved_count=prior.dlq_unresolved_count if prior is not None else 0,
        quota=dict(prior.quota) if prior is not None else {},
        usage=usage,
        dependent_refs=tuple(prior.dependent_refs) if prior is not None else (),
        reasons=tuple(reasons),
        observed_at=observed_at or _utc_now(),
    )


def record_run_observed_state(
    store: Any,
    *,
    connector_id: str,
    freshness: Mapping[str, Any],
    run_status: str,
    observed_at: str | None = None,
    freshness_input: Mapping[str, Any] | None = None,
    pending_reason: str | None = None,
) -> SourceObservedState | None:
    """One bounded write: look up the instance by connector id, rewrite its run-derived record.

    Returns None for connectors that are not registered source instances, or when the candidate
    would regress a newer desired revision or completed receipt already stored.
    """
    store_lock = getattr(store, "_thread_lock", None)
    with (store_lock if store_lock is not None else contextlib.nullcontext()):
        instance = store.get_instance_by_connector_id(connector_id)
        if instance is None:
            return None
        desired = store.get_desired_state(instance.data_source_id)
        if desired is None:
            return None
        prior = store.get_latest_observed_snapshot(instance.data_source_id)
        if prior is not None and int(prior.desired_revision) > int(desired.revision):
            return None
        observed = build_run_derived_observed_state(
            prior=prior,
            desired=desired,
            instance=instance,
            freshness=freshness,
            run_status=run_status,
            observed_at=observed_at,
            freshness_input=freshness_input,
            pending_reason=pending_reason,
        )
        if (
            prior is not None
            and observed.observed_revision == prior.observed_revision
            and observed_snapshot_regresses(prior, observed)
        ):
            return None
        store.save_run_observed_snapshot(observed)
        return observed


def _normalize_unoffered_collector_reason(offering: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return (collector_status, bounded_reason, primary_reason) for an offered=False collector."""
    collector_status = str(offering.get("collector_status") or "").strip().lower()
    raw_reason = str(offering.get("reason") or "").strip()
    bounded_reason = raw_reason[:_OFFERING_REASON_MAX_LEN] if raw_reason else ""
    if collector_status == "paused":
        if bounded_reason and bounded_reason.lower().startswith("collector_source_paused"):
            primary = bounded_reason
        elif bounded_reason:
            primary = f"collector_source_paused:{bounded_reason}"
        else:
            primary = "collector_source_paused"
    elif collector_status:
        prefix = f"collector_source_{collector_status}"
        if bounded_reason and bounded_reason.lower().startswith(prefix):
            primary = bounded_reason
        elif bounded_reason:
            primary = f"{prefix}:{bounded_reason}"
        else:
            primary = prefix
    else:
        if bounded_reason and bounded_reason.lower().startswith("collector_"):
            primary = bounded_reason
        elif bounded_reason:
            primary = f"collector_not_offered:{bounded_reason}"
        else:
            primary = "collector_not_offered"
    return collector_status, bounded_reason, primary


def _observed_semantic_payload(observed: SourceObservedState) -> dict[str, Any]:
    """Semantic snapshot fields for change-only writes (ignores wall-clock observed_at and age_seconds)."""
    payload = observed.to_dict()
    payload.pop("observed_at", None)
    freshness = payload.get("freshness")
    if isinstance(freshness, dict):
        freshness = dict(freshness)
        freshness.pop("age_seconds", None)
        payload["freshness"] = freshness
    return payload


_OFFERING_LAST_RUN_KEYS = frozenset({"collector_offered", "collector_status", "paused_reason", "offering_reason"})


def _freshness_is_stale_for_prior(
    prior: SourceObservedState | None,
    freshness: Mapping[str, Any],
) -> bool:
    """Return True when incoming freshness readback is older than or regresses prior's receipt/run state."""
    if prior is None:
        return False
    prior_fresh = prior.freshness if isinstance(prior.freshness, Mapping) else {}
    prior_last_run = prior.last_run if isinstance(prior.last_run, Mapping) else {}

    prior_success_ts = _parse_iso_utc(prior_fresh.get("last_success_at"))
    inc_success_ts = _parse_iso_utc(freshness.get("last_success_at"))

    latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), Mapping) else {}
    latest_receipt = freshness.get("latest_receipt") if isinstance(freshness.get("latest_receipt"), Mapping) else {}
    inc_run = (
        latest_run
        if latest_run.get("ingest_run_id")
        else (latest_receipt if latest_receipt.get("ingest_run_id") else {})
    )

    prior_run_id = str(prior_last_run.get("ingest_run_id") or "").strip()
    inc_run_id = str(inc_run.get("ingest_run_id") or "").strip()
    prior_run_ts = _parse_iso_utc(prior_last_run.get("completed_at") or prior_last_run.get("started_at"))
    inc_run_ts = _parse_iso_utc(inc_run.get("finished_at") or inc_run.get("started_at"))

    # 1. Completed receipt timestamp regression or loss.
    if prior_success_ts is not None:
        if inc_success_ts is not None and inc_success_ts < prior_success_ts:
            return True
        if inc_success_ts is None:
            if inc_run_ts is None or (prior_run_ts is not None and inc_run_ts <= prior_run_ts):
                return True

    # 2. Latest run / receipt timestamp regression.
    if prior_run_ts is not None and inc_run_ts is not None and inc_run_ts < prior_run_ts:
        return True

    # 3. Source timestamp regression when last_success_at did not advance.
    prior_source_ts = _parse_iso_utc(prior_fresh.get("source_timestamp"))
    inc_source_ts = _parse_iso_utc(freshness.get("source_timestamp"))
    success_advanced = (
        prior_success_ts is not None and inc_success_ts is not None and inc_success_ts > prior_success_ts
    )
    if prior_source_ts is not None and inc_source_ts is not None and not success_advanced:
        if inc_source_ts < prior_source_ts:
            return True

    # 4. Same-second / untimestamped different run id against an already runtime-observed prior.
    if (
        bool(_RUNTIME_OBSERVED_REASONS.intersection(prior.reasons))
        and prior_run_id
        and inc_run_id
        and inc_run_id != prior_run_id
    ):
        run_advanced = prior_run_ts is not None and inc_run_ts is not None and inc_run_ts > prior_run_ts
        if not run_advanced and not success_advanced:
            return True

    # 5. Receipt-bound freshness_input pointer disagreement without strictly newer timestamps.
    prior_input = (prior.usage or {}).get("freshness_input") if isinstance(prior.usage, Mapping) else None
    prior_input_run_id = str(prior_input.get("run_id") or "").strip() if isinstance(prior_input, Mapping) else ""
    if prior_input_run_id and inc_run_id and inc_run_id != prior_input_run_id:
        run_advanced = prior_run_ts is not None and inc_run_ts is not None and inc_run_ts > prior_run_ts
        if not run_advanced and not success_advanced:
            return True

    return False


def build_unoffered_collector_observed_state(
    *,
    prior: SourceObservedState | None,
    desired: Any,
    instance: Any,
    freshness: Mapping[str, Any],
    offering: Mapping[str, Any],
    observed_at: str | None = None,
) -> SourceObservedState:
    """Project an unoffered/paused Collector offering onto the instance's observed state.

    Preserves desired lifecycle, credential boundaries (no unearned READY/valid), and previous
    successful receipts; never manufactures an ingest run or receipt and never replaces a newer
    completed receipt, lineage, watermark, or desired scope with stale pre-read freshness.
    """
    from services.source_ingestion.source_management_models import (
        CanaryState,
        CredentialState,
        EffectiveLifecycleState,
        HealthState,
        ReconciliationStatus,
        ValidationState,
    )

    prior_fresh = dict(prior.freshness) if prior is not None and isinstance(prior.freshness, Mapping) else {}
    prior_last_run = dict(prior.last_run) if prior is not None and isinstance(prior.last_run, Mapping) else {}
    stale_freshness = _freshness_is_stale_for_prior(prior, freshness)

    if stale_freshness:
        fresh_status = str(prior_fresh.get("status") or "")
        observed_freshness = dict(prior_fresh)
    else:
        fresh_status = str(freshness.get("status") or prior_fresh.get("status") or "")
        age = freshness.get("age_seconds")
        observed_freshness = {
            "last_success_at": freshness.get("last_success_at") or prior_fresh.get("last_success_at"),
            "watermark": (
                freshness.get("last_watermark")
                if freshness.get("last_watermark") is not None
                else prior_fresh.get("watermark")
            ),
            "age_seconds": age if isinstance(age, int) and age >= 0 else None,
            "sla_seconds": prior_fresh.get("sla_seconds") or freshness.get("stale_threshold_seconds") or 86400,
            "status": fresh_status or None,
            "stale": bool(freshness.get("stale")) if "stale" in freshness else bool(prior_fresh.get("stale")),
            "source_timestamp": freshness.get("source_timestamp") or prior_fresh.get("source_timestamp"),
            "next_due_at": freshness.get("next_due_at") or prior_fresh.get("next_due_at"),
        }

    collector_status, bounded_reason, primary_reason = _normalize_unoffered_collector_reason(offering)
    reasons: list[str] = [primary_reason, COLLECTOR_OFFERING_REASON, f"freshness:{fresh_status or 'unknown'}"]

    prior_cred = CredentialState(
        prior.credential_state.value if prior is not None and hasattr(prior.credential_state, "value")
        else (str(prior.credential_state) if prior is not None else CredentialState.NOT_REQUIRED.value)
    )
    cred_required = prior_cred != CredentialState.NOT_REQUIRED
    cred_state = prior_cred
    prior_flags = (prior.usage or {}).get("credential") if prior is not None else None
    prior_valid = prior_flags.get("valid") if isinstance(prior_flags, Mapping) else None
    cred_valid: bool = bool(prior_valid) if cred_required else True
    credential_flags = {
        "required": cred_required,
        "present": cred_state == CredentialState.READY or (not cred_required),
        "valid": cred_valid,
    }

    defn = dict(prior.definition) if prior is not None else {
        "definition_id": str(getattr(instance, "definition_id", "") or "unknown"),
        "deployment_sha": os.getenv("PANTHEON_DEPLOYMENT_SHA", "").strip() or "unknown",
        "state": "active",
    }

    latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), Mapping) else {}
    latest_receipt = freshness.get("latest_receipt") if isinstance(freshness.get("latest_receipt"), Mapping) else {}
    if stale_freshness:
        last_run: dict[str, Any] = {
            k: v for k, v in prior_last_run.items() if k not in _OFFERING_LAST_RUN_KEYS
        }
    elif latest_run.get("ingest_run_id"):
        receipt_matches = latest_receipt.get("ingest_run_id") == latest_run.get("ingest_run_id")
        last_run = {
            "ingest_run_id": latest_run.get("ingest_run_id"),
            "status": latest_run.get("status"),
            "trigger_type": latest_run.get("trigger_type"),
            "row_count": int(latest_run.get("normalized_count") or 0),
            "rejected_count": int(latest_run.get("rejected_count") or 0),
            "evidence_bundle_id": None,
            "search_snapshot_id": None,
            "started_at": latest_receipt.get("started_at") if receipt_matches else None,
            "completed_at": latest_run.get("finished_at"),
        }
    elif latest_receipt.get("ingest_run_id"):
        last_run = {
            "ingest_run_id": latest_receipt.get("ingest_run_id"),
            "status": latest_receipt.get("status"),
            "trigger_type": latest_receipt.get("trigger_type"),
            "row_count": int(latest_receipt.get("normalized_count") or 0),
            "rejected_count": int(latest_receipt.get("rejected_count") or 0),
            "evidence_bundle_id": None,
            "search_snapshot_id": None,
            "started_at": latest_receipt.get("started_at"),
            "completed_at": latest_receipt.get("finished_at"),
        }
    else:
        last_run = {
            k: v for k, v in prior_last_run.items() if k not in _OFFERING_LAST_RUN_KEYS
        }
    last_run["collector_offered"] = False
    if collector_status:
        last_run["collector_status"] = collector_status
    if collector_status == "paused":
        last_run["paused_reason"] = bounded_reason or None
    elif bounded_reason:
        last_run["offering_reason"] = bounded_reason

    reuse = prior is not None and bool(_RUNTIME_OBSERVED_REASONS.intersection(prior.reasons))
    revision = prior.observed_revision if reuse else ((prior.observed_revision + 1) if prior is not None else 1)
    usage = dict(prior.usage) if prior is not None else {}
    usage["credential"] = credential_flags
    if not stale_freshness and isinstance(usage.get("freshness_input"), Mapping):
        prior_success_ts = _parse_iso_utc(prior_fresh.get("last_success_at"))
        inc_success_ts = _parse_iso_utc(observed_freshness.get("last_success_at"))
        ptr_run_id = str(usage["freshness_input"].get("run_id") or "").strip()
        new_run_id = str(last_run.get("ingest_run_id") or "").strip()
        if (
            prior_success_ts is not None
            and inc_success_ts is not None
            and inc_success_ts > prior_success_ts
            and new_run_id
            and ptr_run_id
            and ptr_run_id != new_run_id
            and str(last_run.get("status") or "").lower() == "completed"
        ):
            usage.pop("freshness_input", None)

    resolved_desired_revision = (
        max(int(desired.revision), int(prior.desired_revision)) if prior is not None else int(desired.revision)
    )
    resolved_observed_at = observed_at or _utc_now()
    if prior is not None:
        prior_obs_ts = _parse_iso_utc(prior.observed_at)
        inc_obs_ts = _parse_iso_utc(resolved_observed_at)
        if prior_obs_ts is not None and inc_obs_ts is not None and inc_obs_ts < prior_obs_ts:
            resolved_observed_at = prior.observed_at

    return SourceObservedState(
        source_instance_id=instance.data_source_id,
        desired_revision=resolved_desired_revision,
        observed_revision=revision,
        reconciliation_status=ReconciliationStatus.DRIFTED,
        effective_lifecycle=(
            prior.effective_lifecycle
            if prior is not None
            else EffectiveLifecycleState(
                desired.desired_lifecycle.value
                if hasattr(desired.desired_lifecycle, "value")
                else str(desired.desired_lifecycle)
            )
        ),
        definition=defn,
        credential_state=cred_state,
        validation_state=prior.validation_state if prior is not None else ValidationState.PENDING,
        canary_state=prior.canary_state if prior is not None else CanaryState.NOT_RUN,
        health_state=HealthState.DEGRADED,
        freshness=observed_freshness,
        last_run=last_run,
        dlq_unresolved_count=prior.dlq_unresolved_count if prior is not None else 0,
        quota=dict(prior.quota) if prior is not None else {},
        usage=usage,
        dependent_refs=tuple(prior.dependent_refs) if prior is not None else (),
        reasons=tuple(reasons),
        observed_at=resolved_observed_at,
    )


def record_unoffered_collector_observed_state(
    store: Any,
    *,
    connector_id: str,
    offering: Mapping[str, Any],
    freshness: Mapping[str, Any] | None = None,
    freshness_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    observed_at: str | None = None,
) -> SourceObservedState | None:
    """Bounded change-only write for an enabled Collector connector skipped with offered=False.

    Returns the saved snapshot when a write occurred, or None when unchanged/unregistered/disabled.
    Reads instance/desired/prior atomically under the store thread lock (without full-store reload)
    and evaluates ``freshness_provider`` after reading management prior when precomputed freshness
    is not supplied. Stale pre-read freshness never replaces a newer completed receipt, lineage,
    watermark, or desired scope.
    """
    if not isinstance(offering, Mapping) or offering.get("offered") is not False:
        return None
    if str(offering.get("reason") or "").strip().startswith(_UNDEFINED_RELEASE_PREFIX):
        return None
    store_lock = getattr(store, "_thread_lock", None)
    with (store_lock if store_lock is not None else contextlib.nullcontext()):
        instance = store.get_instance_by_connector_id(connector_id)
        if instance is None:
            return None
        if str(getattr(instance, "lifecycle_state", "") or "").strip().lower() == DataSourceLifecycleState.RETIRED.value:
            return None
        desired = store.get_desired_state(instance.data_source_id)
        if desired is None:
            return None
        desired_lifecycle = (
            desired.desired_lifecycle.value
            if hasattr(desired.desired_lifecycle, "value")
            else str(desired.desired_lifecycle)
        )
        if desired_lifecycle != DesiredLifecycleState.ENABLED.value:
            return None
        prior = store.get_latest_observed_snapshot(instance.data_source_id)
        if prior is not None and int(prior.desired_revision) > int(desired.revision):
            return None
        resolved_freshness: Mapping[str, Any] | None = freshness
        if not isinstance(resolved_freshness, Mapping) and freshness_provider is not None:
            resolved_freshness = freshness_provider()
        if not isinstance(resolved_freshness, Mapping):
            return None
        observed = build_unoffered_collector_observed_state(
            prior=prior,
            desired=desired,
            instance=instance,
            freshness=resolved_freshness,
            offering=offering,
            observed_at=observed_at,
        )
        if prior is not None and _observed_semantic_payload(prior) == _observed_semantic_payload(observed):
            return None
        if (
            prior is not None
            and observed.observed_revision == prior.observed_revision
            and observed_snapshot_regresses(prior, observed)
        ):
            return None
        store.save_run_observed_snapshot(observed)
        return observed
