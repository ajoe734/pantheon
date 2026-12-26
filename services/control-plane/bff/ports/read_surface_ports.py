"""Unified Read Surface Ports container and factories.

This module provides `ReadSurfacePorts`, a unified port container combining all
six narrow domain ports (Operations/Consultation, Persona/Capital/Runtime,
OODA/Management, Research/Knowledge/Source, Lifecycle/Telemetry/Governance,
and Persona Training/Replay).

Crucially, this module does NOT import, instantiate, or delegate to `ReadSurfaceStore`.
Every method is cleanly resolved through its respective domain port.
"""
from __future__ import annotations
import copy
import json
import os
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
import urllib.error
import urllib.request

from services.control_plane.bff.command_adapters.base import ActionUnavailableError
from services.control_plane.bff.core.owner_reads import (
    authorization,
    cached_owner_call,
    request_read_cache,
    selected_tenant,
    shared_persona_directory_list,
)
from services.control_plane.bff.ports.operations_consultation import (
    CompositeOperationsConsultationPort,
    DomainConsultationPort,
    DomainOpenClawOperationsPort,
    DomainWorkflowCatalogPort,
    InMemoryOperationsConsultationPort,
    OperationsConsultationPort,
    create_in_memory_operations_consultation_port,
    create_operations_consultation_port,
)


def _ensure_consultation_port_preserves_tenant_id() -> None:
    orig_proj_service = DomainConsultationPort._project_service_request_record
    orig_proj_summary = DomainConsultationPort._project_consult_request_summary
    orig_proj_detail = DomainConsultationPort._project_consult_request_detail

    @classmethod
    def _project_service_request_record(cls: Any, req: Mapping[str, Any]) -> Dict[str, Any]:
        res = orig_proj_service(req)
        metadata = req.get("metadata") if isinstance(req.get("metadata"), dict) else {}
        tenant_id = req.get("tenant_id") or metadata.get("tenant_id")
        if tenant_id and "tenant_id" not in res:
            res["tenant_id"] = tenant_id
        return res

    def _project_consult_request_summary(self: Any, req: Mapping[str, Any]) -> Dict[str, Any]:
        res = orig_proj_summary(self, req)
        metadata = req.get("metadata") if isinstance(req.get("metadata"), dict) else {}
        tenant_id = req.get("tenant_id") or metadata.get("tenant_id")
        if tenant_id and "tenant_id" not in res:
            res["tenant_id"] = tenant_id
        return res

    def _project_consult_request_detail(self: Any, req: Mapping[str, Any]) -> Dict[str, Any]:
        res = orig_proj_detail(self, req)
        metadata = req.get("metadata") if isinstance(req.get("metadata"), dict) else {}
        tenant_id = req.get("tenant_id") or metadata.get("tenant_id")
        if tenant_id and "tenant_id" not in res:
            res["tenant_id"] = tenant_id
        return res

    DomainConsultationPort._project_service_request_record = _project_service_request_record
    DomainConsultationPort._project_consult_request_summary = _project_consult_request_summary
    DomainConsultationPort._project_consult_request_detail = _project_consult_request_detail


_ensure_consultation_port_preserves_tenant_id()

from services.control_plane.bff.ports.persona_capital_runtime import (
    CapitalPoolPort,
    CompositePersonaCapitalRuntimePort,
    CurrentRuntimeBindingResolution,
    DeploymentPlanPort,
    EvolutionProjectionPort,
    _is_unconfigured,
    PersonaCapitalRuntimeDomainPort,
    PersonaFleetPort,
    RankingProjectionPort,
    RuntimePort,
    create_in_memory_persona_capital_runtime_port,
    create_persona_capital_runtime_port,
    runtime_binding_matches_tenant,
    runtime_binding_tenant_id,
    select_current_runtime_binding,
)
from services.control_plane.bff.ports.ooda_management import (
    ManagementReviewQueuePort,
    OodaManagementDomainPort,
    OodaPacketsPort,
    SynthesisConflictLogsPort,
    create_ooda_packets_port,
)
from services.control_plane.bff.ports.research_knowledge_source import (
    DefaultResearchKnowledgeSourcePort,
    ResearchKnowledgeSourcePort,
)
from services.control_plane.bff.ports.job_read import (
    JobReadPort,
    JobSourceUnavailableError,
    create_job_read_port,
    sort_jobs_newest_first,
)
from services.control_plane.bff.ports.lifecycle_telemetry_governance import (
    CompositeLifecycleTelemetryGovernancePort,
    DomainGovernancePort,
    DomainIncidentPort,
    DomainLifecyclePort,
    DomainLineagePort,
    DomainTelemetryPort,
    InMemoryLifecycleTelemetryGovernancePort,
    create_in_memory_lifecycle_telemetry_governance_port,
    create_lifecycle_telemetry_governance_port,
)
from services.control_plane.bff.ports.reconciliation_drift_reads import (
    ReconciliationDriftReadsPort,
)
from services.control_plane.bff.ports.persona_training import (
    PersonaRegistryReadsPort,
    PersonaTrainingDomainPort,
    RapidEvaluationPort,
    TrainingSessionHttpStore,
    TrainingSessionTrainerPort,
)


class PaperReconcilerUnavailableError(RuntimeError):
    """The paper fleet reconciler is unconfigured, unreachable or returned an invalid state."""


class ReadSurfacePorts:
    """Unified container for all narrow read-surface domain ports.

    Decouples callers completely from ReadSurfaceStore by providing direct
    typed domain ports and ergonomic delegation to domain read methods.
    """

    _active_delegate: Optional[Any] = None

    def __init__(
        self,
        *,
        operations_consultation: Optional[OperationsConsultationPort] = None,
        persona_capital_runtime: Optional[Union[CompositePersonaCapitalRuntimePort, PersonaCapitalRuntimeDomainPort]] = None,
        ooda_management: Optional[OodaManagementDomainPort] = None,
        research_knowledge_source: Optional[ResearchKnowledgeSourcePort] = None,
        lifecycle_telemetry_governance: Optional[CompositeLifecycleTelemetryGovernancePort] = None,
        persona_training: Optional[PersonaTrainingDomainPort] = None,
        job_read: Optional[JobReadPort] = None,
        paper_runtime_monitoring_sessions_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        paper_fleet_reconciler_url: Optional[str] = None,
        paper_fleet_transport: Optional[Any] = None,
        reconciliation_drift_reads: Optional[ReconciliationDriftReadsPort] = None,
        latest_ranking_snapshot_reader: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
        persona_pool_versions_reader: Optional[Callable[[str, str], Any]] = None,
        registry_entry_reader: Optional[Callable[[str, str], Any]] = None,
    ) -> None:
        self._persona_pool_versions_reader = persona_pool_versions_reader
        self._registry_entry_reader = registry_entry_reader
        self._active_delegate = None
        self.operations_consultation = operations_consultation or create_operations_consultation_port()
        self.persona_capital_runtime = persona_capital_runtime or create_persona_capital_runtime_port()
        self.ooda_management = ooda_management or OodaManagementDomainPort()
        self.research_knowledge_source = research_knowledge_source or DefaultResearchKnowledgeSourcePort()
        if research_knowledge_source is None and type(self) is not ReadSurfacePorts:
            self.research_knowledge_source._has_injected_strategy_specs = True
        self.lifecycle_telemetry_governance = lifecycle_telemetry_governance or create_lifecycle_telemetry_governance_port()
        self.persona_training = persona_training or PersonaTrainingDomainPort()
        self.job_read = job_read or create_job_read_port()
        self._paper_runtime_monitoring_sessions_provider = paper_runtime_monitoring_sessions_provider
        self._paper_fleet_reconciler_url = paper_fleet_reconciler_url
        self._paper_fleet_transport = paper_fleet_transport
        self.reconciliation_drift_reads = reconciliation_drift_reads or ReconciliationDriftReadsPort()
        self._latest_ranking_snapshot_reader = latest_ranking_snapshot_reader


    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_ranking_snapshots":
            raise AttributeError(
                "ReadSurfacePorts._ranking_snapshots has been retired and deleted; "
                "use canonical ranking write owner and projection ports."
            )
        if name in (
            "_active_delegate",
            "operations_consultation",
            "persona_capital_runtime",
            "ooda_management",
            "research_knowledge_source",
            "lifecycle_telemetry_governance",
            "persona_training",
            "job_read",
            "_paper_runtime_monitoring_sessions_provider",
            "_paper_fleet_reconciler_url",
            "_paper_fleet_transport",
            "reconciliation_drift_reads",
            "_latest_ranking_snapshot_reader",
        ):
            super().__setattr__(name, value)
            return
        if name == "_trade_journey_projection_reader_override":
            if hasattr(self, "lifecycle_telemetry_governance") and hasattr(self.lifecycle_telemetry_governance, "lifecycle"):
                setattr(self.lifecycle_telemetry_governance.lifecycle, "_projection_reader_override", value)
                setattr(self.lifecycle_telemetry_governance, "_projection_reader_override", value)
        super().__setattr__(name, value)

    def __getattribute__(self, name: str) -> Any:
        if name == "_ranking_snapshots":
            raise AttributeError(
                "ReadSurfacePorts._ranking_snapshots has been retired and deleted; "
                "use canonical ranking write owner and projection ports."
            )
        if name.startswith("__") or name in (
            "_active_delegate",
            "_trade_journey_projection_reader_override",
            "operations_consultation",
            "persona_capital_runtime",
            "ooda_management",
            "research_knowledge_source",
            "lifecycle_telemetry_governance",
            "persona_training",
            "job_read",
            "_paper_runtime_monitoring_sessions_provider",
            "_paper_fleet_reconciler_url",
            "_paper_fleet_transport",
            "reconciliation_drift_reads",
            "_latest_ranking_snapshot_reader",
        ):
            return super().__getattribute__(name)

        delegate = super().__getattribute__("_active_delegate")
        if delegate is not None and delegate is not self and not name.startswith("_"):
            delegate_cls = type(delegate)
            if name in delegate.__dict__ or (hasattr(delegate_cls, name) and name in delegate_cls.__dict__):
                return getattr(delegate, name)
            if not isinstance(delegate, ReadSurfacePorts) and hasattr(delegate, name):
                return getattr(delegate, name)
        return super().__getattribute__(name)

    # -------------------------------------------------------------------------
    # Surface Status & Diagnostics
    # -------------------------------------------------------------------------
    def get_surface_status(self) -> Dict[str, Any]:
        """Aggregate diagnostics across all six narrow domain ports."""
        status_ops = (
            self.operations_consultation.get_surface_status()
            if hasattr(self.operations_consultation, "get_surface_status")
            else {"status": "ok"}
        )
        status_pcr = (
            self.persona_capital_runtime.get_surface_status()
            if hasattr(self.persona_capital_runtime, "get_surface_status")
            else {"status": "ok"}
        )
        status_ooda = {
            "ooda": (
                self.ooda_management.ooda.get_surface_status()
                if hasattr(self.ooda_management, "ooda") and hasattr(self.ooda_management.ooda, "get_surface_status")
                else {"status": "ok"}
            ),
        }
        status_ltg = (
            self.lifecycle_telemetry_governance.get_surface_status()
            if hasattr(self.lifecycle_telemetry_governance, "get_surface_status")
            else {"status": "ok"}
        )
        return {
            "operations_consultation": status_ops,
            "persona_capital_runtime": status_pcr,
            "ooda_management": status_ooda,
            "research_knowledge_source": {"status": "ok"},
            "lifecycle_telemetry_governance": status_ltg,
            "persona_training": {"status": "ok"},
        }

    # -------------------------------------------------------------------------
    # Operations & Consultation Delegates
    # -------------------------------------------------------------------------
    def list_workflow_templates(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_workflow_templates(**kwargs)

    def list_hook_registry(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_hook_registry(**kwargs)

    def list_governance_permissions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_governance_permissions(**kwargs)

    def list_memory_governance_rules(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_memory_governance_rules(**kwargs)

    def list_consult_rules(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_consult_rules(**kwargs)

    def list_route_policies(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_route_policies(**kwargs)

    def list_skills(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_skills(**kwargs)

    def list_tools(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_tools(**kwargs)

    def list_mcp_servers(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_mcp_servers(**kwargs)

    def list_mcp_tools(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_mcp_tools(**kwargs)

    def get_openclaw_ops_snapshot(self, **kwargs: Any) -> Dict[str, Any]:
        return self.operations_consultation.get_openclaw_ops_snapshot(**kwargs)

    def get_openclaw_broker_adapter_readiness(self, **kwargs: Any) -> Dict[str, Any]:
        return self.operations_consultation.get_openclaw_broker_adapter_readiness(**kwargs)

    def get_research_oss_preactivation_snapshot(self, **kwargs: Any) -> Dict[str, Any]:
        return self.operations_consultation.get_research_oss_preactivation_snapshot(**kwargs)

    def list_consult_requests(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_consult_requests(**kwargs)

    def get_consult_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.get_consult_request(request_id)

    def create_consult_request(self, **kwargs: Any) -> Dict[str, Any]:
        return self.operations_consultation.create_consult_request(**kwargs)

    def cancel_consult_request(self, request_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.cancel_consult_request(request_id, **kwargs)

    def list_consult_memos(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_consult_memos(**kwargs)

    def get_consult_memo(self, memo_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.get_consult_memo(memo_id)

    def list_consultations_for_persona(self, persona_id: str, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_consultations_for_persona(persona_id, **kwargs)

    def get_consultation(self, session_id: str) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.get_consultation(session_id)

    def get_consultation_participants(self, session_id: str) -> List[Dict[str, Any]]:
        return self.operations_consultation.get_consultation_participants(session_id)

    def get_consultation_outcome(self, session_id: str) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.get_consultation_outcome(session_id)

    def get_consultation_evidence(self, session_id: str) -> List[Dict[str, Any]]:
        return self.operations_consultation.get_consultation_evidence(session_id)

    def get_consult_transcript(self, session_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self.operations_consultation.get_consult_transcript(session_id, **kwargs)

    # -------------------------------------------------------------------------
    # Persona, Capital, and Runtime Delegates
    # -------------------------------------------------------------------------
    def list_personas(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_personas(**kwargs)

    def get_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_persona(persona_id)

    def list_operational_personas(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_operational_personas()

    def list_capital_pools(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """Forward capital pool queries (including status and risk_policy_ref) to the domain port."""
        return self.persona_capital_runtime.list_capital_pools(**kwargs)

    def get_capital_pool(self, pool_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_capital_pool(pool_id)

    def list_bindings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_bindings(**kwargs)

    def get_binding(self, binding_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_binding(binding_id)

    def get_bindings_for_pool(self, pool_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.get_bindings_for_pool(pool_id)

    def get_bindings_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.get_bindings_for_persona(persona_id)

    def read_bindings_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.read_bindings_for_persona(persona_id)

    def list_deployment_plans(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_deployment_plans(**kwargs)

    def get_deployment_plan(self, plan_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_deployment_plan(plan_id)

    def list_runtime_bindings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_runtime_bindings(**kwargs)

    def get_runtime_binding(self, binding_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_runtime_binding(binding_id)

    def resolve_current_runtime_binding(
        self,
        runtime_id: Optional[str],
        *,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[Sequence[str]] = None,
    ) -> CurrentRuntimeBindingResolution:
        clean_id = str(runtime_id or "").strip()
        effective_tenant = (
            str(tenant_id or "").strip()
            or (None if allowed_tenants is not None else str(selected_tenant.get() or "").strip() or None)
        )
        if "get_runtime_binding_by_runtime_id" in self.__dict__ and "list_runtime_bindings" not in self.__dict__:
            try:
                record = self.get_runtime_binding_by_runtime_id(clean_id)
            except Exception as exc:
                return CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source="unavailable",
                    error=str(exc),
                )
            if isinstance(record, Mapping):
                return select_current_runtime_binding(
                    [record],
                    clean_id,
                    tenant_id=effective_tenant,
                    allowed_tenants=allowed_tenants,
                    source="override",
                )
            return CurrentRuntimeBindingResolution(
                runtime_id=clean_id,
                status="not_found",
                source="override",
            )
        if (
            (type(self) is not ReadSurfacePorts and type(self).list_runtime_bindings is not ReadSurfacePorts.list_runtime_bindings)
            or "list_runtime_bindings" in self.__dict__
        ):
            try:
                src = str(self.dataset_source("runtime_bindings") or "missing")
            except Exception as exc:
                return CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source="unavailable",
                    error=str(exc),
                )
            if src in ("missing", "unavailable"):
                return CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source=src,
                    error="Runtime binding store is unavailable or unconfigured.",
                )
            try:
                records = self.list_runtime_bindings()
            except Exception as exc:
                return CurrentRuntimeBindingResolution(
                    runtime_id=clean_id,
                    status="unavailable",
                    source="unavailable",
                    error=str(exc),
                )
            return select_current_runtime_binding(
                records or [],
                clean_id,
                tenant_id=effective_tenant,
                allowed_tenants=allowed_tenants,
                source=src,
            )
        return self.persona_capital_runtime.resolve_current_runtime_binding(
            runtime_id,
            tenant_id=tenant_id,
            allowed_tenants=allowed_tenants,
        )

    def get_runtime_binding_by_runtime_id(self, runtime_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_runtime_binding_by_runtime_id(runtime_id)

    def list_rankings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_rankings(**kwargs)

    def get_ranking(self, ranking_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_ranking(ranking_id)

    def get_latest_ranking_snapshot(self, *, surface: str = "quarterly") -> Optional[Dict[str, Any]]:
        if self._latest_ranking_snapshot_reader is not None:
            return self._latest_ranking_snapshot_reader(surface=surface)
        if hasattr(self.persona_capital_runtime, "get_latest_ranking_snapshot"):
            return self.persona_capital_runtime.get_latest_ranking_snapshot(surface=surface)
        from services.control_plane.bff.core.owner_reads import latest_ranking_snapshot

        return latest_ranking_snapshot(None, surface=surface)

    def list_ranking_formulas(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_ranking_formulas(**kwargs)

    def list_persona_league(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_persona_league(**kwargs)

    def get_persona_league_entry(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_persona_league_entry(persona_id)

    def list_rebalances(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_rebalances(**kwargs)

    def get_rebalance(self, rebalance_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_rebalance(rebalance_id)

    def list_capital_allocations(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_capital_allocations(**kwargs)

    def list_containments(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_containments(**kwargs)

    def get_persona_containment(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_persona_containment(persona_id)

    def build_persona_capital_ranking_view(self, persona_id: Optional[str]) -> Dict[str, Any]:
        return self.persona_capital_runtime.build_persona_capital_ranking_view(persona_id)

    def list_evolution_programs(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_evolution_programs(**kwargs)

    def get_evolution_program(self, program_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_capital_runtime.get_evolution_program(program_id)

    def list_evolution_decisions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_evolution_decisions(**kwargs)

    def get_evolution_qualification(self, **kwargs: Any) -> Dict[str, Any]:
        return self.persona_capital_runtime.get_evolution_qualification(**kwargs)

    def read_persona_pool_versions(self, persona_id: str, tenant_id: str) -> List[Dict[str, Any]]:
        """Owner strategy pool versions of one persona (read-only, one owner read)."""
        if self._persona_pool_versions_reader is None:
            raise ActionUnavailableError("Persona pool versions reader is unconfigured", downstream_status=503)
        payload = self._persona_pool_versions_reader(persona_id, tenant_id)
        versions = payload.get("versions") if isinstance(payload, dict) else payload
        if not isinstance(versions, list) or any(not isinstance(v, dict) for v in versions):
            raise ActionUnavailableError("Persona pool versions payload is malformed", downstream_status=503)
        return copy.deepcopy(versions)

    def read_registry_entry(self, registry_id: str, tenant_id: str) -> Any:
        """Registry owner entry of one artifact; ``{}`` when the owner has none."""
        if self._registry_entry_reader is None:
            raise ActionUnavailableError("Registry entry reader is unconfigured", downstream_status=503)
        return self._registry_entry_reader(registry_id, tenant_id)

    def list_evolution_program_runs(self, program_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_evolution_program_runs(program_id)

    def list_evolution_program_candidates(self, program_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.persona_capital_runtime.list_evolution_program_candidates(program_id)

    # -------------------------------------------------------------------------
    # OODA & Management Delegates
    # -------------------------------------------------------------------------
    def list_ooda_packets(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ooda_management.list_ooda_packets(**kwargs)

    def get_ooda_packet(self, packet_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ooda_management.get_ooda_packet(packet_id)

    def list_ooda_packets_for_strategy(self, strategy_id: str) -> List[Dict[str, Any]]:
        return self.ooda_management.list_ooda_packets_for_strategy(strategy_id)

    def list_ooda_packets_for_runtime(self, runtime_id: str) -> List[Dict[str, Any]]:
        return self.ooda_management.list_ooda_packets_for_runtime(runtime_id)

    def list_ooda_packets_for_evolution_program(self, program_id: str) -> List[Dict[str, Any]]:
        return self.ooda_management.list_ooda_packets_for_evolution_program(program_id)

    def list_synthesis_conflict_logs(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ooda_management.list_synthesis_conflict_logs(**kwargs)

    def get_synthesis_conflict_log(self, log_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ooda_management.get_synthesis_conflict_log(log_id)

    def list_governance_review_queue_items(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ooda_management.list_governance_review_queue_items(**kwargs)

    def list_approval_queue_items(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.ooda_management.list_approval_queue_items(**kwargs)

    def get_deployment_diff(self, plan_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.ooda_management.get_deployment_diff(plan_id)

    # -------------------------------------------------------------------------
    # Research, Knowledge, and Source Delegates
    # -------------------------------------------------------------------------
    _OPERATIONS_CONSULTATION_OWNED_DATASETS = frozenset(
        (
            "consult_requests",
            "consult_memos",
            "consult_rules",
            "route_policies",
            "workflow_templates",
            "hook_registry",
            "governance_permissions",
            "memory_governance_rules",
            "skills",
            "tools",
            "mcp_servers",
            "mcp_tools",
        )
    )

    def dataset_source(self, dataset: str) -> str:
        res = self.research_knowledge_source.dataset_source(dataset)
        if res != "missing":
            return res
        if dataset in self._OPERATIONS_CONSULTATION_OWNED_DATASETS:
            # Route to the actual owning port's truthful client/store/missing
            # state instead of a blanket "typed_store" default, so a missing
            # consultation client/store or catalog backend surfaces as
            # unavailable rather than a false healthy default.
            return self.operations_consultation.dataset_source(dataset)
        if dataset == "lineage_edges":
            # Real registry-owner read outcome (service_client / unavailable), never a constant.
            return self.lifecycle_telemetry_governance.dataset_source(dataset)
        if dataset in ("freeze_orders", "all_rollbacks"):
            # Real Governance owner read outcome (service / unavailable / missing).
            return self.lifecycle_telemetry_governance.dataset_source(dataset)
        if dataset in ("incidents", "postmortems"):
            # The incident/postmortem owners can be down while list_*() swallows
            # the outage and returns []; surface their real availability.
            return self.lifecycle_telemetry_governance.dataset_source(dataset)
        if dataset == "paper_runtime_monitoring_sessions":
            provider = self._paper_runtime_monitoring_sessions_provider
            base_url = self._paper_fleet_reconciler_url or os.getenv(
                "PANTHEON_PAPER_FLEET_RECONCILER_URL", ""
            )
            if provider is None and not str(base_url or "").strip():
                return "missing"
            try:
                self.list_authoritative_paper_runtime_monitoring_sessions()
                return "service"
            except Exception:
                return "unavailable"
        if dataset == "telemetry_summaries":
            telemetry = getattr(self.lifecycle_telemetry_governance, "telemetry", None)
            if telemetry is not None and hasattr(telemetry, "dataset_source"):
                return telemetry.dataset_source()
            try:
                self.lifecycle_telemetry_governance.list_telemetry_summaries()
                return "typed_store"
            except Exception:
                return "unavailable"
        if dataset in ("persona_sessions", "sessions"):
            store = getattr(getattr(self, "persona_training", None), "persona", None)
            if store is None or getattr(store, "_store", None) is None:
                return "missing"
            try:
                self.list_persona_sessions("")
                return "store"
            except Exception as exc:
                return "missing" if _is_unconfigured(exc) else "unavailable"
        owner_ports = {
            "personas": self.persona_capital_runtime.persona,
            "capability_snapshots": self.persona_capital_runtime.persona,
            "capital_pools": self.persona_capital_runtime.capital,
            "bindings": self.persona_capital_runtime.capital,
            "persona_bindings": self.persona_capital_runtime.capital,
            "deployment_plans": self.persona_capital_runtime.deployment,
            "runtime_bindings": self.persona_capital_runtime.runtime,
        }
        if dataset in owner_ports:
            status = owner_ports[dataset].get_surface_status()
            source = status.get("bindings_source") if dataset in {"bindings", "persona_bindings"} else status["source"]
            return "missing" if source in {None, "missing"} else source
        if dataset in {"rankings", "ranking_formulas", "rebalances", "capital_allocations", "containments", "evolution_programs", "evolution_decisions"}:
            port = self.persona_capital_runtime.evolution if dataset.startswith("evolution_") else self.persona_capital_runtime.ranking
            status = port.get_dataset_status(dataset)
            source = status.get("source")
            return "missing" if source in {None, "missing"} else source
        if dataset in {"approval_decisions", "approval_queue_items", "governance_review_queue_items"}:
            rq = getattr(self.ooda_management, "review_queue", None)
            if rq is not None and hasattr(rq, "approval_decisions_dataset_source"):
                return rq.approval_decisions_dataset_source(dataset)
            reader = getattr(rq, "_approval_decisions_reader", None)
            try:
                if reader is None:
                    return "missing"
                reader()
                return "service"
            except Exception:
                return "missing"
        if dataset == "paper_live_drift_reports":
            if self.reconciliation_drift_reads is not None:
                return self.reconciliation_drift_reads.get_surface_status()
            return "typed_store"
        if dataset == "ooda_packets":
            ooda = getattr(self.ooda_management, "ooda", None)
            if ooda is not None and hasattr(ooda, "get_surface_status"):
                source = ooda.get_surface_status().get("source")
                return "missing" if source in {None, "missing"} else str(source)
            return "missing"
        if dataset in (
            "deployment_plans",
            "personas",
            "capital_pools",
            "runtime_bindings",
            "bindings",
            "loop_runs",
            "incidents",
            "postmortems",
            "kill_switch",
            "drift_reports",
            "telemetry_events",
            "governance_audit_events",
            "approval_decisions",
            "evolution_decisions",
            "ooda_packets",
            "synthesis_conflict_logs",
            "approval_queue_items",
            "governance_review_queue_items",
            "trainer_sessions",
            "persona_sessions",
            "teaching_sessions",
            "trainer_replays",
        ):
            return "typed_store"
        return "missing"

    def dataset_surface_status(self, dataset: str, **kwargs: Any) -> Dict[str, Any]:
        return self.research_knowledge_source.dataset_surface_status(dataset, **kwargs)

    def list_research_notes(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_notes(**kwargs)

    def get_research_note(self, note_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_note(note_id)

    def list_evidence_refs(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_evidence_refs(**kwargs)

    def read_evidence_refs(self, **kwargs: Any) -> Any:
        return self.research_knowledge_source.read_evidence_refs(**kwargs)

    def read_evidence_ref_item(self, ref_id: Optional[str]) -> Any:
        return self.research_knowledge_source.read_evidence_ref_item(ref_id)

    def read_evidence_ref_detail(self, ref_id: Optional[str]) -> Any:
        return self.research_knowledge_source.read_evidence_ref_detail(ref_id)

    def get_evidence_ref(self, evidence_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_evidence_ref(evidence_id)

    def list_insight_cards(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_insight_cards(**kwargs)

    def get_insight_card(self, card_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_insight_card(card_id)

    def list_strategy_specs(self, **kwargs: Any) -> List[Dict[str, Any]]:
        if not kwargs:
            return cached_owner_call(
                ("rsp_strategy_specs", id(self), selected_tenant.get()),
                lambda: list(self.research_knowledge_source.list_strategy_specs() or []),
            )
        return self.research_knowledge_source.list_strategy_specs(**kwargs)

    def list_strategy_specs_page(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if getattr(self, "allow_local_snapshot_fallback", False):
            return None
        cls = type(self)
        if (
            cls is not ReadSurfacePorts
            and "list_strategy_specs_page" not in getattr(self, "__dict__", {})
            and "list_strategy_summaries_page" not in getattr(self, "__dict__", {})
            and (
                getattr(cls, "list_strategies", None) is not ReadSurfacePorts.list_strategies
                or getattr(cls, "list_strategy_summaries", None) is not ReadSurfacePorts.list_strategy_summaries
                or getattr(cls, "list_strategy_specs", None) is not ReadSurfacePorts.list_strategy_specs
                or "list_strategies" in getattr(self, "__dict__", {})
                or "list_strategy_summaries" in getattr(self, "__dict__", {})
                or "list_strategy_specs" in getattr(self, "__dict__", {})
            )
            and not (os.getenv("PANTHEON_REGISTRY_API_URL") or os.getenv("PANTHEON_REGISTRY_URL"))
            and not getattr(self.research_knowledge_source, "_strategy_specs", None)
        ):
            return None
        return self.research_knowledge_source.list_strategy_specs_page(**kwargs)

    def list_strategy_summaries_page(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.list_strategy_specs_page(**kwargs)

    def count_strategy_persona_bindings(self) -> Dict[str, int]:
        def _read() -> Dict[str, int]:
            counts = self.research_knowledge_source.count_strategy_persona_bindings()
            if not isinstance(counts, dict):
                raise TypeError("count_strategy_persona_bindings must return a dict")
            return dict(counts)

        return cached_owner_call(
            ("rsp_strategy_persona_binding_counts", id(self), selected_tenant.get()),
            _read,
        )

    def get_strategy_labels(self) -> Dict[str, Dict[str, str]]:
        """Bounded owner label read (no cache): ``{strategy_id: {"title", "name"}}``."""
        labels = self.research_knowledge_source.get_strategy_labels()
        if not isinstance(labels, dict):
            raise TypeError("get_strategy_labels must return a dict")
        return dict(labels)

    def list_strategy_summaries(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.list_strategy_specs(**kwargs)

    def list_strategies(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.list_strategy_summaries(**kwargs)

    def get_strategy_spec(self, spec_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_strategy_spec(spec_id)

    def list_institutional_memory(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_institutional_memory(**kwargs)

    def get_institutional_memory(self, entry_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_institutional_memory(entry_id)

    def list_research_ticket_page(
        self,
        *,
        statuses: Optional[List[str]] = None,
        owner: Optional[str] = None,
        meeting_type: Optional[str] = None,
        subject_ref: Optional[str] = None,
        action_state: Optional[str] = None,
        due_before: Optional[str] = None,
        submitted_after: Optional[str] = None,
        updated_after: Optional[str] = None,
        human_actionable: Optional[Union[bool, str]] = None,
        page_token: Optional[str] = None,
        page_size: int = 100,
    ) -> Dict[str, Any]:
        return self.research_knowledge_source.list_research_ticket_page(
            statuses=statuses, owner=owner,
            meeting_type=meeting_type, subject_ref=subject_ref,
            action_state=action_state, due_before=due_before,
            submitted_after=submitted_after, updated_after=updated_after,
            human_actionable=human_actionable, page_token=page_token,
            page_size=page_size
        )

    def list_research_tickets(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_tickets(**kwargs)

    def get_research_ticket(self, ticket_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_ticket(ticket_id, **kwargs)

    def list_research_analyses(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_analyses(**kwargs)

    def get_research_analysis(self, analysis_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_analysis(analysis_id)

    def list_research_experiments(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_experiments(**kwargs)

    def get_research_experiment(self, experiment_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_experiment(experiment_id)

    # NOTE: create_research_experiment/cancel_research_experiment are
    # deliberately NOT exposed here. Per
    # tests/test_read_surface_caller_migration.py's
    # RETAINED_WRITES_DEFERRED_FROM_READ_SURFACE static regression,
    # ReadSurfacePorts is a read-only facade; mutation APIs must be reached
    # via ``self.research_knowledge_source.create_research_experiment(...)``/
    # ``.cancel_research_experiment(...)`` directly (see
    # research/routes/experiments.py), never re-exposed as a ReadSurfacePorts
    # pass-through.

    def get_experiment_logs(self, experiment_id: str) -> List[Dict[str, Any]]:
        """Real stage/execution logs for an experiment's runs.

        BFF-RESEARCH-JOBS-OWNER-BINDING-CORRECTIVE-001 (5.2 KEEP mapping):
        ``ResearchExperiment`` (owned by ``ResearchWriteOwner``) does not
        itself persist a structured log stream — logs belong to the
        ``OrchestratorRun`` aggregate, a distinct owner this port does not
        cross-join without an explicit run linkage on the experiment record.
        Returns ``[]`` when the experiment genuinely has no attached run logs
        yet (e.g. still queued), never a hardcoded synthetic value.
        """
        experiment = self.research_knowledge_source.get_research_experiment(experiment_id)
        if not experiment:
            return []
        logs = experiment.get("logs")
        return list(logs) if isinstance(logs, list) else []

    def get_experiment_metrics(self, experiment_id: str) -> Dict[str, Any]:
        """Real execution metrics for an experiment, when the owner has any.

        Returns ``{}`` for a pending/running experiment with no metrics yet,
        per the accepted negative-case contract; never a hardcoded value.
        """
        experiment = self.research_knowledge_source.get_research_experiment(experiment_id)
        if not experiment:
            return {}
        metrics = experiment.get("metrics")
        return dict(metrics) if isinstance(metrics, dict) else {}

    def get_experiment_artifacts(self, experiment_id: str) -> List[Dict[str, Any]]:
        """Real artifacts produced by an experiment, resolved via RW-05.

        Reads ``experiment.artifact_ids`` (owned by ``ResearchWriteOwner``)
        and resolves each id through the existing RW-05 artifact port
        (``get_research_artifact``) rather than a second, invented store.
        """
        experiment = self.research_knowledge_source.get_research_experiment(experiment_id)
        if not experiment:
            return []
        artifact_ids = experiment.get("artifact_ids") or []
        artifacts = []
        for artifact_id in artifact_ids:
            artifact = self.research_knowledge_source.get_research_artifact(str(artifact_id))
            if artifact:
                artifacts.append(artifact)
        return artifacts

    def list_research_artifact_comparisons(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_artifact_comparisons(**kwargs)

    def get_research_artifact_comparison(self, comparison_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_artifact_comparison(comparison_id)

    def list_data_sources(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_data_sources(**kwargs)

    def get_data_source(self, source_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_data_source(source_id)

    def search(self, **kwargs: Any) -> Dict[str, Any]:
        return self.research_knowledge_source.search(**kwargs)

    def compare_research_artifacts(self, artifact_ids: List[str]) -> Dict[str, Any]:
        return self.research_knowledge_source.compare_research_artifacts(artifact_ids)

    def compare_strategy_spec_versions(self, strategy_id: Optional[str], *, left_selector: str, right_selector: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.compare_strategy_spec_versions(strategy_id, left_selector=left_selector, right_selector=right_selector)

    def get_evidence_ref_detail(self, ref_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_evidence_ref_detail(ref_id)

    def get_insight_card_detail(self, insight_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_insight_card_detail(insight_id)

    def get_institutional_memory_entry(self, entry_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_institutional_memory_entry(entry_id)

    def get_last_governed_search_refs(self) -> Dict[str, Dict[str, Any]]:
        return self.research_knowledge_source.get_last_governed_search_refs()

    def get_research_artifact(self, artifact_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_artifact(artifact_id)

    def read_registry_strategy_artifacts(self) -> Any:
        return self.research_knowledge_source.read_registry_strategy_artifacts()

    def read_registry_strategy_artifact_detail(self, artifact_id: Optional[str]) -> Any:
        return self.research_knowledge_source.read_registry_strategy_artifact_detail(artifact_id)

    def read_registry_entry_strategy(self, entry_id: Optional[str]) -> Any:
        return self.research_knowledge_source.read_registry_entry_strategy(entry_id)

    def read_registry_strategy_artifacts_for_strategy(self, strategy_id: Optional[str]) -> Any:
        return self.research_knowledge_source.read_registry_strategy_artifacts_for_strategy(strategy_id)

    def read_research_artifact_catalog_rows(self) -> Any:
        if "list_research_artifacts" in self.__dict__:
            from .research_knowledge_source import ArtifactOwnerReadResult, normalize_research_catalog_row

            try:
                rows = self.list_research_artifacts() or []
                return ArtifactOwnerReadResult(
                    [normalize_research_catalog_row(r) for r in rows if isinstance(r, dict)],
                    "ok",
                    "typed_store",
                )
            except Exception as exc:
                return ArtifactOwnerReadResult([], "failed", "unavailable", str(exc))
        return self.research_knowledge_source.read_research_artifact_catalog_rows()

    def get_research_search_index(self) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_search_index()

    def get_search_ops_snapshot(self, *, pipeline_run_limit: int = 50) -> Dict[str, Any]:
        return self.research_knowledge_source.get_search_ops_snapshot(pipeline_run_limit=pipeline_run_limit)

    def get_source_change_proposals(self, *, status: Optional[str] = None, proposal_type: Optional[str] = None, source_kind: Optional[str] = None) -> Dict[str, Any]:
        return self.research_knowledge_source.get_source_change_proposals(status=status, proposal_type=proposal_type, source_kind=source_kind)

    def get_source_connector_registry(self) -> Dict[str, Any]:
        return self.research_knowledge_source.get_source_connector_registry()

    def get_source_health_usage_snapshot(self) -> Dict[str, Any]:
        return self.research_knowledge_source.get_source_health_usage_snapshot()

    def get_source_ops_snapshot(self, *, crawl_run_limit: int = 50, dlq_status: Optional[str] = None, frontier_status: Optional[str] = None, audit_limit: int = 20) -> Dict[str, Any]:
        return self.research_knowledge_source.get_source_ops_snapshot(crawl_run_limit=crawl_run_limit, dlq_status=dlq_status, frontier_status=frontier_status, audit_limit=audit_limit)

    def get_strategy_spec_detail(self, strategy_id: Optional[str], *, version_selector: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_strategy_spec_detail(strategy_id, version_selector=version_selector)

    def list_institutional_memory_entries(self) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_institutional_memory_entries()

    def list_research_artifacts(self, *, artifact_type: Optional[str] = None, status: Optional[str] = None, tags: Optional[List[str]] = None, author: Optional[str] = None, date_range: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_artifacts(artifact_type=artifact_type, status=status, tags=tags, author=author, date_range=date_range)

    def list_research_search_results(self, *, query: str, match_type: str = "all", status: Optional[str] = None, date_range: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_research_search_results(query=query, match_type=match_type, status=status, date_range=date_range)

    def list_strategy_spec_versions(self, strategy_id: Optional[str]) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_strategy_spec_versions(strategy_id)

    # -------------------------------------------------------------------------
    # Lifecycle, Telemetry, and Governance Delegates
    # -------------------------------------------------------------------------
    def list_incidents(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_incidents(**kwargs)

    def get_incident(self, incident_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_incident(incident_id)

    def list_postmortems(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_postmortems(**kwargs)

    def list_postmortems_page(self, **kwargs: Any) -> Dict[str, Any]:
        return self.lifecycle_telemetry_governance.list_postmortems_page(**kwargs)

    def get_postmortem(self, report_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_postmortem(report_id)

    def list_loop_runs(self) -> Tuple[bool, List[Dict[str, Any]]]:
        return self.lifecycle_telemetry_governance.list_loop_runs()

    def get_kill_switch_status(self) -> Dict[str, Any]:
        return self.lifecycle_telemetry_governance.get_kill_switch_status()

    def get_kill_switch(self) -> Dict[str, Any]:
        return self.lifecycle_telemetry_governance.get_kill_switch_status()

    def list_governance_audit_events(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_governance_audit_events(**kwargs)

    def list_lineage_edges(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_lineage_edges(**kwargs)

    def get_lineage_graph(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_lineage_graph(**kwargs)

    def list_telemetry_events(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_telemetry_events(**kwargs)

    def list_telemetry_events_with_source(self, **kwargs: Any) -> Tuple[str, List[Dict[str, Any]]]:
        return self.lifecycle_telemetry_governance.list_telemetry_events_with_source(**kwargs)

    def get_telemetry_events_source(self) -> str:
        return self.lifecycle_telemetry_governance.get_telemetry_events_source()

    def get_telemetry_summary(self, runtime_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_telemetry_summary(runtime_id)

    def get_telemetry_performance(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_telemetry_performance(artifact_id)

    def list_paper_live_drift_reports(self) -> List[Dict[str, Any]]:
        if self.reconciliation_drift_reads is not None:
            return self.reconciliation_drift_reads.list_paper_live_drift_reports()
        return []

    def artifact_exists(self, artifact_id: str) -> bool:
        return self.lifecycle_telemetry_governance.artifact_exists(artifact_id)

    def get_evolution_decision_by_id(self, decision_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(decision_id or "").strip()
        if not clean_id:
            return None
        for decision in self.list_evolution_decisions():
            if str(decision.get("decision_id") or decision.get("id") or "").strip() == clean_id:
                return decision
        return None

    def get_evolution_decisions_by_incident(self, incident_id: Optional[str]) -> List[Dict[str, Any]]:
        clean_id = str(incident_id or "").strip()
        if not clean_id:
            return []
        return [
            d
            for d in self.list_evolution_decisions()
            if str(d.get("linked_incident_id") or d.get("incident_ref") or "").strip() == clean_id
        ]

    def get_inspiration_graph(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_inspiration_graph(artifact_id)

    def get_lineage_edge(self, edge_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_lineage_edge(edge_id)

    def get_lineage_graph_nodes(self, edges: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        return self.lifecycle_telemetry_governance.get_lineage_graph_nodes(edges)

    def lineage_has_more(self) -> bool:
        return self.lifecycle_telemetry_governance.lineage_has_more()

    def get_loop_run(self, loop_run_id: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        return self.lifecycle_telemetry_governance.get_loop_run(loop_run_id)

    def get_postmortem_by_incident(self, incident_id: str) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_postmortem_by_incident(incident_id)

    def get_rollback_review(self, rollback_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_rollback_review(rollback_id)

    def get_rollbacks_by_incident(self, incident_id: str) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.get_rollbacks_by_incident(incident_id)

    def list_freeze_orders(self, status: Optional[str] = None, scope: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_freeze_orders(status=status, scope=scope)

    def list_lineage_records(self, artifact_id: Optional[str] = None, include_fixture_pack: bool = True) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_lineage_records(artifact_id=artifact_id, include_fixture_pack=include_fixture_pack)

    def list_telemetry_summaries(self) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_telemetry_summaries()

    # -------------------------------------------------------------------------
    # Persona Training & Replay Delegates
    # -------------------------------------------------------------------------
    def _all_persona_sessions(self) -> List[Dict[str, Any]]:
        return cached_owner_call(("rsp_sessions", id(self), selected_tenant.get()), lambda: list(self.persona_training.list_persona_sessions(None) or []))

    def list_persona_sessions(self, persona_id: Optional[str], **kwargs: Any) -> List[Dict[str, Any]]:
        if not kwargs and request_read_cache.get() is not None and getattr(getattr(self.persona_training, "persona", None), "_store", None) is not None:
            all_sessions = self._all_persona_sessions()
            clean_id = str(persona_id or "").strip()
            return [s for s in all_sessions if isinstance(s, Mapping) and (str(s.get("persona_id") or "").strip() == clean_id or clean_id in (s.get("personas") or []))] if clean_id else list(all_sessions)
        return self.persona_training.list_persona_sessions(persona_id, **kwargs)

    def list_persona_teaching_sessions(self, persona_id: str, **kwargs: Any) -> List[Dict[str, Any]]:
        if not kwargs and request_read_cache.get() is not None:
            store = getattr(getattr(self.persona_training, "persona", None), "_store", None)
            if store is not None and hasattr(store, "list_teaching_sessions"):
                all_t = cached_owner_call(("rsp_all_teaching", id(self), selected_tenant.get()), lambda: list(store.list_teaching_sessions() or []))
                cid = str(persona_id or "").strip()
                return [s for s in all_t if isinstance(s, Mapping) and str(s.get("persona_id") or "").strip() == cid] if cid else list(all_t)
            return cached_owner_call(("rsp_teaching", id(self), str(persona_id or "").strip(), selected_tenant.get()), lambda: list(self.persona_training.list_persona_teaching_sessions(persona_id) or []))
        return self.persona_training.list_persona_teaching_sessions(persona_id, **kwargs)

    def get_persona_capabilities(self, persona_id: str) -> Optional[Dict[str, Any]]:
        return self.persona_training.get_persona_capabilities(persona_id)

    def create_trainer_session(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.create_trainer_session(**kwargs)

    def list_trainer_sessions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_training.list_trainer_sessions(**kwargs)

    def get_trainer_session(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.persona_training.get_trainer_session(session_id)

    def get_trainer_controls(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.get_trainer_controls(session_id, **kwargs)

    def patch_trainer_controls(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.patch_trainer_controls(session_id, **kwargs)

    def append_trainer_message(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.append_trainer_message(session_id, **kwargs)

    def get_trainer_preview(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.get_trainer_preview(session_id, **kwargs)

    def refresh_trainer_preview(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.refresh_trainer_preview(session_id, **kwargs)

    def list_trainer_replays(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.persona_training.list_trainer_replays(**kwargs)

    def get_trainer_replay(self, session_id: Optional[str], **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.get_trainer_replay(session_id, **kwargs)

    def commit_trainer_replay(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.commit_trainer_replay(session_id, **kwargs)

    def discard_trainer_replay(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.discard_trainer_replay(session_id, **kwargs)

    def create_rapid_eval(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.create_rapid_eval(session_id, **kwargs)

    def get_rapid_eval(self, eval_id: Optional[str], **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.persona_training.get_rapid_eval(eval_id, **kwargs)

    def get_capability_snapshot(self, snapshot_id: Optional[str]) -> Optional[Dict[str, Any]]:
        try:
            if hasattr(self.persona_training, "get_capability_snapshot"):
                return self.persona_training.get_capability_snapshot(snapshot_id)
        except Exception:
            return None
        return None

    def get_capability_snapshot_for_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_id = str(persona_id or "").strip()
        if not clean_id:
            return None
        try:
            p_port = getattr(self.persona_training, "persona", None)
            store = getattr(p_port, "_store", None) if p_port is not None else None
            if hasattr(self.persona_training, "list_capability_snapshots") or hasattr(p_port, "list_capability_snapshots") or hasattr(store, "list_capability_snapshots") or hasattr(store, "_request"):
                def _load_batch() -> Dict[str, Dict[str, Any]]:
                    by_pid = {str(p.get("persona_id") or p.get("id") or "").strip(): copy.deepcopy(dict(snap)) for p in (shared_persona_directory_list(self, self.list_personas) or []) for snap in [p.get("capability_snapshot") or (p.get("metadata") or {}).get("capability_snapshot")] if str(p.get("persona_id") or p.get("id") or "").strip() and isinstance(snap, Mapping)}
                    raw_snaps: Any = []
                    for obj in (self.persona_training, p_port, store):
                        if obj is not None and hasattr(obj, "list_capability_snapshots"):
                            raw_snaps = obj.list_capability_snapshots()
                            break
                    else:
                        if store is not None and hasattr(store, "_request"):
                            try:
                                resp = store._request("GET", "/api/capability-snapshots", dependency="persona_capability_write_owner")
                                items = resp.get("snapshots") or resp.get("items") if isinstance(resp, Mapping) else resp
                                raw_snaps = [store._snapshot_payload(s) if hasattr(store, "_snapshot_payload") else dict(s) for s in (items or []) if isinstance(s, Mapping)] if isinstance(items, list) else []
                            except Exception:
                                raw_snaps = []
                    for s in raw_snaps or []:
                        if isinstance(s, Mapping) and str(s.get("persona_id") or "").strip():
                            by_pid[str(s.get("persona_id")).strip()] = dict(s)
                    return by_pid
                return cached_owner_call(("rsp_cap_snaps", id(self), selected_tenant.get()), _load_batch).get(clean_id)
            if hasattr(self.persona_training, "get_capability_snapshot_for_persona"):
                return cached_owner_call(("rsp_cap_snap", id(self), clean_id, selected_tenant.get()), lambda: self.persona_training.get_capability_snapshot_for_persona(clean_id))
            if hasattr(self.persona_training, "get_persona_capabilities"):
                return self.persona_training.get_persona_capabilities(clean_id)
        except Exception:
            return None
        return None

    def trade_journey_projection_reader(self) -> Any:
        override = getattr(self, "_trade_journey_projection_reader_override", None)
        if override is not None:
            return override
        if hasattr(self.lifecycle_telemetry_governance, "trade_journey_projection_reader"):
            return self.lifecycle_telemetry_governance.trade_journey_projection_reader()
        return None

    # -------------------------------------------------------------------------
    # Domain-Owned Read Projections
    # -------------------------------------------------------------------------
    def get_ranking_formula(self, formula_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not formula_id:
            return None
        if hasattr(self.persona_capital_runtime, "get_ranking_formula"):
            return self.persona_capital_runtime.get_ranking_formula(formula_id)
        for formula in self.persona_capital_runtime.list_ranking_formulas():
            if formula.get("formula_id") == formula_id or formula.get("id") == formula_id:
                return formula
        return None

    def get_ranking_snapshot(self, ranking_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not ranking_id:
            return None
        return self.persona_capital_runtime.get_ranking(ranking_id)

    def get_allocation_evaluation(self, alloc_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not alloc_id:
            return None
        for item in self.persona_capital_runtime.list_capital_allocations():
            if item.get("id") == alloc_id or item.get("allocation_id") == alloc_id:
                return item
        return None

    def get_approval_decision(self, decision_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not decision_id:
            return None
        did_str = str(decision_id).strip()
        if hasattr(self.ooda_management, "review_queue"):
            rq = self.ooda_management.review_queue
            by_id_reader = getattr(rq, "_approval_decisions_by_id_reader", None)
            if callable(by_id_reader):
                try:
                    for item in by_id_reader([did_str]) or []:
                        if isinstance(item, dict) and str(item.get("decision_id") or item.get("id") or "").strip() == did_str:
                            return item
                except Exception:
                    pass
            reader = getattr(rq, "_approval_decisions_reader", None)
            if callable(reader):
                for item in reader() or []:
                    if str(item.get("decision_id") or item.get("id") or "").strip() == did_str:
                        return item
        for item in self.ooda_management.list_approval_queue_items():
            if str(item.get("decision_id") or item.get("id") or item.get("item_id") or "").strip() in {did_str, f"review-{did_str}"}:
                return item
        return None

    def get_approval_decisions(self, decision_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Resolve a page's decisions with the same precedence as the item read.

        Read each owner/store at most once, including the legacy queue fallback.
        The returned mapping is a caller-owned projection, not retained state.
        """
        pending = {str(value).strip() for value in decision_ids if str(value).strip()}
        found: Dict[str, Dict[str, Any]] = {}
        if not pending:
            return found

        def take(records: Any, *, queue: bool = False) -> None:
            for item in records or []:
                if not isinstance(item, dict):
                    continue
                key = str(
                    item.get("decision_id") or item.get("id")
                    or (item.get("item_id") if queue else "") or ""
                ).strip()
                candidates = (key, key.removeprefix("review-")) if queue else (key,)
                for candidate in candidates:
                    if candidate in pending:
                        found[candidate] = item
                        pending.remove(candidate)

        rq = getattr(self.ooda_management, "review_queue", None)
        by_id_reader = getattr(rq, "_approval_decisions_by_id_reader", None)
        if callable(by_id_reader):
            try:
                take(by_id_reader(sorted(pending)))
            except Exception:
                pass
        reader = getattr(rq, "_approval_decisions_reader", None)
        if pending and callable(reader):
            take(reader())
        if pending:
            take(self.ooda_management.list_approval_queue_items(), queue=True)
        return found

    def list_approval_decisions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        if not kwargs and hasattr(self.ooda_management, "review_queue"):
            reader = getattr(self.ooda_management.review_queue, "_approval_decisions_reader", None)
            if callable(reader):
                raw_decisions = [item for item in (reader() or []) if isinstance(item, dict)]
                if raw_decisions:
                    seen_ids = {
                        str(item.get("decision_id") or item.get("id") or "").strip()
                        for item in raw_decisions
                    } - {""}
                    queue_items = [
                        item
                        for item in (self.ooda_management.list_approval_queue_items() or [])
                        if isinstance(item, dict)
                        and str(item.get("decision_id") or item.get("id") or item.get("item_id") or "").strip() not in seen_ids
                    ]
                    return [*raw_decisions, *queue_items]
        return self.ooda_management.list_approval_queue_items(**kwargs)

    def get_review_summary(
        self,
        plan_id: Optional[str] = None,
        *,
        plan: Optional[Dict[str, Any]] = None,
        decision: Any = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """Return review summary for a deployment plan or diagnostic surface status."""
        if plan_id is None and plan is None and decision is None:
            if hasattr(self.ooda_management, "get_surface_status"):
                return self.ooda_management.get_surface_status(**kwargs)
            return {"status": "ok"}
        if plan is None and plan_id:
            plan = self.get_deployment_plan(plan_id)
        if decision is None and plan:
            decision = self.get_approval_decision(plan.get("approval_decision_id"))
        if plan or decision:
            return ManagementReviewQueuePort.derive_review_summary_for_plan(plan or {}, decision)
        return None

    def get_route_policy_for_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not persona_id:
            return None
        policies = cached_owner_call(
            ("rsp_route_policies", id(self), selected_tenant.get()),
            lambda: list(self.operations_consultation.list_route_policies() or []),
        )
        for policy in policies:
            if policy.get("persona_id") == persona_id or policy.get("id") == persona_id:
                return policy
        return None

    def get_consult_policy(
        self,
        persona_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """Return consult policy for a persona or first available consult rule."""
        if persona_id:
            pid_str = str(persona_id).strip()
            for rule in self.operations_consultation.list_consult_rules(**kwargs):
                if str(rule.get("persona_id") or rule.get("id") or "").strip() == pid_str:
                    return rule
            return None
        rules = self.operations_consultation.list_consult_rules(**kwargs)
        return rules[0] if rules else None

    def get_persona_consult_policy(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.get_consult_policy(persona_id)

    def get_allowed_actions(
        self,
        plan_id: Optional[str] = None,
        *,
        plan: Optional[Dict[str, Any]] = None,
        decision: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Derive allowed actions for deployment plans."""
        if plan is None and plan_id:
            plan = self.get_deployment_plan(plan_id)
        if decision is None and plan:
            decision = self.get_approval_decision(plan.get("approval_decision_id"))
        if plan:
            return ManagementReviewQueuePort.derive_allowed_actions_for_plan(plan, decision)
        return {
            "canApprove": False,
            "canReject": False,
            "canPromoteToPaper": False,
        }

    def get_persona_allowed_actions(
        self,
        persona_id: Optional[str],
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """Derive allowed actions for a persona based on lifecycle state and active sessions."""
        if not persona_id:
            return None
        persona = self.get_persona(persona_id)
        if not persona:
            return None

        lifecycle_state = persona.get("lifecycle_state", "unknown")
        sessions = self.get_sessions_for_persona(persona_id) or []
        active_sessions = [s for s in sessions if s.get("status") == "active"]

        actions: Dict[str, Any] = {}

        if lifecycle_state == "draft":
            actions["canActivate"] = True
            actions["canEdit"] = True
            actions["canDelete"] = True
        elif lifecycle_state == "active":
            actions["canActivate"] = False
            actions["canEdit"] = True
            actions["canDelete"] = False
            actions["canRetire"] = True
            actions["canPause"] = len(active_sessions) == 0
        elif lifecycle_state == "retired":
            actions["canActivate"] = False
            actions["canEdit"] = False
            actions["canDelete"] = False
            actions["canRetire"] = False
            actions["canPause"] = False

        if active_sessions:
            actions["canTerminateSession"] = True
            actions["canPauseSession"] = True

        teaching_sessions = self.get_teaching_sessions_for_persona(persona_id) or []
        if teaching_sessions:
            actions["canViewTeachingHistory"] = True

        return actions

    def get_rollbacks(self, runtime_id: Optional[str] = None) -> List[Dict[str, Any]]:
        # Canonical Governance rollback ledger. An unavailable/unconfigured
        # owner raises so callers never mistake it for a healthy empty list.
        gov = getattr(self.lifecycle_telemetry_governance, "governance", None)
        strict = getattr(gov, "read_rollbacks_strict", None)
        if callable(strict):
            return strict(runtime_id)
        return self.lifecycle_telemetry_governance.list_all_rollbacks(runtime_id=runtime_id)

    def list_all_rollbacks(self, **kwargs: Any) -> List[Dict[str, Any]]:
        # Canonical Governance rollback ledger (not loop_runs / incident-derived
        # pseudo-rollbacks). Owner failures are reported through
        # dataset_source("all_rollbacks"), not as a healthy zero.
        return self.lifecycle_telemetry_governance.list_all_rollbacks(**kwargs)

    def list_authoritative_paper_runtime_monitoring_sessions(self) -> List[Dict[str, Any]]:
        return cached_owner_call(("rsp_paper_monitoring", id(self), selected_tenant.get()), self._load_paper_runtime_monitoring_sessions)

    def _load_paper_runtime_monitoring_sessions(self) -> List[Dict[str, Any]]:
        provider = getattr(self, "_paper_runtime_monitoring_sessions_provider", None)
        if provider is not None:
            raw_sessions = provider()
            if not isinstance(raw_sessions, list):
                raise RuntimeError("injected monitoring sessions provider must return a list")
            return [dict(item) for item in raw_sessions if isinstance(item, Mapping)]

        base_url = (
            getattr(self, "_paper_fleet_reconciler_url", None)
            or os.getenv("PANTHEON_PAPER_FLEET_RECONCILER_URL", "")
        ).strip().rstrip("/")
        if not base_url:
            raise PaperReconcilerUnavailableError(
                "PANTHEON_PAPER_FLEET_RECONCILER_URL is not configured"
            )

        url = f"{base_url}/api/fleet/state"
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json"},
            method="GET",
        )
        transport = getattr(self, "_paper_fleet_transport", None) or urllib.request.urlopen
        try:
            with transport(request, timeout=10.0) as resp:
                status_code = getattr(resp, "status", None) or getattr(resp, "status_code", None) or 200
                if int(status_code) != 200:
                    raise PaperReconcilerUnavailableError(
                        f"paper fleet reconciler returned HTTP {status_code}"
                    )
                raw = resp.read()
                data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise PaperReconcilerUnavailableError(
                f"paper fleet reconciler query failed: {exc}"
            ) from exc

        if not isinstance(data, Mapping):
            raise PaperReconcilerUnavailableError(
                "paper fleet reconciler state response must be a JSON object"
            )
        monitoring_sessions = data.get("monitoring_sessions")
        if not isinstance(monitoring_sessions, list):
            raise PaperReconcilerUnavailableError(
                "paper fleet reconciler state response missing 'monitoring_sessions' list"
            )
        return [dict(item) for item in monitoring_sessions if isinstance(item, Mapping)]

    def list_paper_runtime_monitoring_sessions(self) -> List[Dict[str, Any]]:
        return self.list_authoritative_paper_runtime_monitoring_sessions()

    def get_paper_runtime_monitoring_session(
        self,
        session_id: Optional[str] = None,
        *,
        runtime_id: Optional[str] = None,
        binding_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        session_id_str = str(session_id or "").strip()
        runtime_id_str = str(runtime_id or "").strip()
        binding_id_str = str(binding_id or "").strip()
        if not session_id_str and not runtime_id_str and not binding_id_str:
            return None
        sessions = self.list_paper_runtime_monitoring_sessions()
        for session in sessions:
            if session_id_str and (
                str(session.get("session_id") or session.get("id") or "").strip() == session_id_str
            ):
                return session
            s_runtime_id = str(session.get("runtime_id") or "").strip()
            s_binding_id = str(
                session.get("binding_id") or session.get("runtime_binding_id") or ""
            ).strip()
            if binding_id_str and s_binding_id == binding_id_str:
                return session
            if runtime_id_str and s_runtime_id == runtime_id_str:
                return session
        return None

    def _lookup_runtime_binding_for_drift(
        self,
        binding_id: str,
        runtime_id: str,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        if "get_runtime_binding_by_runtime_id" in self.__dict__ and "list_runtime_bindings" not in self.__dict__:
            try:
                record = self.get_runtime_binding_by_runtime_id(runtime_id)
            except Exception:
                return "unavailable", None
            if isinstance(record, Mapping):
                candidate_ids = {
                    str(record.get("binding_id") or "").strip(),
                    str(record.get("runtime_binding_id") or "").strip(),
                    str(record.get("id") or "").strip(),
                }
                if binding_id in candidate_ids:
                    return "override", dict(record)
            return "override", None
        get_overridden = (
            (type(self) is not ReadSurfacePorts and type(self).get_runtime_binding is not ReadSurfacePorts.get_runtime_binding)
            or "get_runtime_binding" in self.__dict__
        )
        list_overridden = (
            (type(self) is not ReadSurfacePorts and type(self).list_runtime_bindings is not ReadSurfacePorts.list_runtime_bindings)
            or "list_runtime_bindings" in self.__dict__
        )
        try:
            src = str(self.dataset_source("runtime_bindings") or "missing")
        except Exception:
            return "unavailable", None
        if src in ("missing", "unavailable"):
            return "unavailable", None
        if list_overridden and not get_overridden:
            try:
                records = self.list_runtime_bindings()
            except Exception:
                return "unavailable", None
            for record in records or []:
                if not isinstance(record, Mapping):
                    continue
                candidate_ids = {
                    str(record.get("binding_id") or "").strip(),
                    str(record.get("runtime_binding_id") or "").strip(),
                    str(record.get("id") or "").strip(),
                }
                if binding_id in candidate_ids:
                    return src, dict(record)
            return src, None
        try:
            record = self.get_runtime_binding(binding_id)
        except Exception:
            return "unavailable", None
        return src, dict(record) if isinstance(record, Mapping) else None

    def get_paper_live_drift_report(
        self,
        runtime_id: Optional[str],
        *,
        binding_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        allowed_tenants: Optional[Sequence[str]] = None,
        resolve_binding: bool = True,
    ) -> Optional[Dict[str, Any]]:
        if not runtime_id:
            return None
        rid_str = str(runtime_id).strip()
        if self.reconciliation_drift_reads is not None:
            clean_tenant = str(tenant_id or "").strip() or None
            ctx_tenant = str(selected_tenant.get() or "").strip() or None
            effective_tenant = clean_tenant or (None if allowed_tenants is not None else ctx_tenant)
            scope_active = bool(effective_tenant) or (allowed_tenants is not None)

            if allowed_tenants is not None:
                normalized_allowed = [str(t).strip() for t in allowed_tenants if str(t).strip()]
                if not normalized_allowed:
                    return None
                if effective_tenant:
                    if effective_tenant == "*":
                        return None
                    if "*" not in normalized_allowed and effective_tenant not in normalized_allowed:
                        return None
            elif effective_tenant == "*":
                return None

            resolved_binding_id = str(binding_id or "").strip() or None
            binding_verified_in_scope = False
            if resolved_binding_id is not None:
                if scope_active:
                    src, explicit_binding = self._lookup_runtime_binding_for_drift(resolved_binding_id, rid_str)
                    if src == "unavailable" or explicit_binding is None:
                        return None
                    rec_rid = str(explicit_binding.get("runtime_id") or explicit_binding.get("runtimeId") or "").strip()
                    if rec_rid and rec_rid != rid_str:
                        return None
                    if not runtime_binding_matches_tenant(
                        explicit_binding,
                        tenant_id=effective_tenant,
                        allowed_tenants=allowed_tenants,
                    ):
                        return None
                    binding_verified_in_scope = True
            elif resolve_binding:
                try:
                    resolution = self.resolve_current_runtime_binding(
                        rid_str,
                        tenant_id=tenant_id,
                        allowed_tenants=allowed_tenants,
                    )
                except Exception:
                    return None
                if resolution.status in ("no_current_binding", "conflict", "unavailable"):
                    return None
                if resolution.status == "found" and isinstance(resolution.binding, dict):
                    resolved_binding_id = (
                        str(
                            resolution.binding.get("binding_id")
                            or resolution.binding.get("runtime_binding_id")
                            or resolution.binding.get("id")
                            or ""
                        ).strip()
                        or None
                    )
                    binding_verified_in_scope = scope_active
                elif resolution.status == "not_found" and scope_active:
                    return None

            if (
                scope_active
                and not authorization.get()
                and not selected_tenant.get()
                and hasattr(self.reconciliation_drift_reads, "_default_tenant_id")
            ):
                effective_default = str(
                    getattr(self.reconciliation_drift_reads, "_default_tenant_id", None) or "default"
                ).strip()
                if not runtime_binding_matches_tenant(
                    {"tenant_id": effective_default},
                    tenant_id=effective_tenant,
                    allowed_tenants=allowed_tenants,
                ):
                    return None

            tenant_token = None
            if authorization.get() and effective_tenant and selected_tenant.get() != effective_tenant:
                tenant_token = selected_tenant.set(effective_tenant)
            try:
                report = self.reconciliation_drift_reads.get_paper_live_drift_report(
                    binding_id=resolved_binding_id,
                    runtime_id=rid_str,
                )
            finally:
                if tenant_token is not None:
                    selected_tenant.reset(tenant_token)

            if isinstance(report, Mapping):
                if resolved_binding_id:
                    report_bid = str(
                        report.get("binding_id")
                        or report.get("runtime_binding_id")
                        or ""
                    ).strip()
                    if report_bid and report_bid != resolved_binding_id:
                        return None
                report_rid = str(report.get("runtime_id") or "").strip()
                if report_rid and report_rid != rid_str:
                    return None
                if scope_active:
                    report_tenant = runtime_binding_tenant_id(report)
                    if report_tenant:
                        if not runtime_binding_matches_tenant(
                            report,
                            tenant_id=effective_tenant,
                            allowed_tenants=allowed_tenants,
                        ):
                            return None
                    elif not binding_verified_in_scope:
                        return None
            return report
        return None

    def get_latest_run(
        self,
        plan_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        _, runs = self.lifecycle_telemetry_governance.list_loop_runs()
        if plan_id:
            pid_str = str(plan_id).strip()
            for r in runs:
                if str(r.get("plan_id") or r.get("id") or "").strip() == pid_str:
                    return r
            return {"progress": 0.0}
        return runs[0] if runs else None

    def get_experiment_bff(self, exp_id: str) -> Optional[Dict[str, Any]]:
        return self.research_knowledge_source.get_research_experiment(exp_id)

    def get_job_bff(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Typed Job read composition (BFF-RESEARCH-JOBS-OWNER-BINDING-CORRECTIVE-001).

        ``ResearchTicket != Job``: this no longer calls
        ``get_research_ticket``. Dispatches to the qualified domain owner by
        the ``job_id`` native-ID prefix via ``JobReadPort``. Raises
        ``JobSourceUnavailableError`` (mapped to HTTP 503 by callers) when the
        owning source cannot be reached, instead of silently returning None.
        """
        return self.job_read.get_job_bff(job_id)

    def list_jobs_bff(
        self,
        *,
        status: Optional[str] = None,
        job_type: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Typed Job read composition across the six qualified sources.

        ``ResearchTicket`` records are never returned here; see
        ``get_job_bff`` docstring.
        """
        return sort_jobs_newest_first(
            self.job_read.list_jobs_bff(
                status=status, job_type=job_type, diagnostics=diagnostics, **kwargs
            )
        )

    def get_job_logs_bff(self, job_id: str) -> List[Dict[str, Any]]:
        return self.job_read.get_job_logs_bff(job_id)

    def list_events_bff(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.lifecycle_telemetry_governance.list_telemetry_events(**kwargs)

    def get_session(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        try:
            return self.persona_training.get_trainer_session(session_id)
        except Exception:
            return None

    def get_sessions_for_persona(self, persona_id: Optional[str]) -> List[Dict[str, Any]]:
        try:
            return self.list_persona_sessions(persona_id)
        except Exception:
            return []

    def list_sessions_for_persona(self, persona_id: Optional[str], **kwargs: Any) -> List[Dict[str, Any]]:
        try:
            return self.list_persona_sessions(persona_id, **kwargs)
        except Exception:
            return []

    def get_teaching_sessions_for_persona(self, persona_id: str) -> List[Dict[str, Any]]:
        try:
            return self.list_persona_teaching_sessions(persona_id)
        except Exception:
            return []

    def list_teaching_sessions_for_persona(self, persona_id: str, **kwargs: Any) -> List[Dict[str, Any]]:
        try:
            return self.list_persona_teaching_sessions(persona_id, **kwargs)
        except Exception:
            return []

    def build_trainer_preview_unavailable(self, session_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if hasattr(self.persona_training, "build_trainer_preview_unavailable"):
            return self.persona_training.build_trainer_preview_unavailable(session_id, **kwargs)
        return self.persona_training.get_trainer_preview(session_id, **kwargs)

    def list_decision_journal_entries(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_decision_journal_entries(**kwargs)

    def get_decision_journal_entry(self, entry_id: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.get_decision_journal_entry(entry_id, **kwargs)

    def list_registry_entries(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.research_knowledge_source.list_data_sources(**kwargs)

    def list_committees(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return self.operations_consultation.list_committees(**kwargs)

    def get_committee(self, committee_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self.operations_consultation.get_committee(committee_id or "")

    def list_committee_session_memos(
        self,
        session_id: Optional[str] = None,
        **kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """ASK-004: list memos linked to a committee session."""
        if hasattr(self.operations_consultation, "list_committee_session_memos") and session_id:
            res = self.operations_consultation.list_committee_session_memos(str(session_id))
            if res:
                return res
        memos = self.operations_consultation.list_consult_memos(**kwargs)
        if session_id:
            sid_str = str(session_id).strip()
            return [
                m for m in memos
                if str(
                    m.get("linked_session_id")
                    or (m.get("session_to_memo_mapping") or {}).get("session_id")
                    or ""
                ).strip() == sid_str
            ]
        return memos

    def get_committee_session_memo(
        self,
        *args: Any,
        session_id: Optional[str] = None,
        memo_id: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """ASK-004: get a memo linked to a committee session."""
        if len(args) == 2:
            session_id, memo_id = args[0], args[1]
        elif len(args) == 1:
            if session_id is None:
                memo_id = args[0]
            else:
                memo_id = args[0]
        if not memo_id:
            return None
        if hasattr(self.operations_consultation, "get_committee_session_memo") and session_id:
            res = self.operations_consultation.get_committee_session_memo(str(session_id), str(memo_id))
            if res is not None:
                return res
        memo = self.operations_consultation.get_consult_memo(str(memo_id))
        if memo is None:
            return None
        if session_id:
            linked_session = str(
                memo.get("linked_session_id")
                or (memo.get("session_to_memo_mapping") or {}).get("session_id")
                or ""
            ).strip()
            if linked_session and linked_session != str(session_id).strip():
                return None
        return memo


def create_read_surface_ports(
    *,
    operations_consultation: Optional[OperationsConsultationPort] = None,
    persona_capital_runtime: Optional[Union[CompositePersonaCapitalRuntimePort, PersonaCapitalRuntimeDomainPort]] = None,
    persona_registry_store: Optional[Any] = None,
    ranking_store: Optional[Any] = None,
    ooda_management: Optional[OodaManagementDomainPort] = None,
    ooda_port: Optional[OodaPacketsPort] = None,
    research_knowledge_source: Optional[ResearchKnowledgeSourcePort] = None,
    lifecycle_telemetry_governance: Optional[CompositeLifecycleTelemetryGovernancePort] = None,
    persona_training: Optional[PersonaTrainingDomainPort] = None,
    job_read: Optional[JobReadPort] = None,
    paper_runtime_monitoring_sessions_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    paper_fleet_reconciler_url: Optional[str] = None,
    paper_fleet_transport: Optional[Any] = None,
    reconciliation_drift_reads: Optional[ReconciliationDriftReadsPort] = None,
    **kwargs: Any,
) -> ReadSurfacePorts:
    """Factory creating a production-grade composite ReadSurfacePorts instance."""
    from ..core.owner_reads import (
        approval_records,
        approval_records_by_ids,
        create_owner_domain_ports,
        decidable_evolution_records,
        latest_ranking_snapshot,
        read_persona_pool_versions,
        read_registry_entry,
        pending_approval_records,
        telemetry_summaries,
    )
    if lifecycle_telemetry_governance is None:
        lifecycle_telemetry_governance = create_lifecycle_telemetry_governance_port(
            telemetry_port=DomainTelemetryPort(telemetry_summaries_reader=telemetry_summaries),
        )
    default_pcr = persona_capital_runtime is None
    if persona_capital_runtime is None:
        persona_capital_runtime = create_owner_domain_ports(
            persona_registry_store, ranking_store,
        )
    if ooda_management is None:
        ooda_management = OodaManagementDomainPort(
            ooda_port=ooda_port or create_ooda_packets_port(),
            review_queue_port=ManagementReviewQueuePort(
                deployment_plans_reader=persona_capital_runtime.list_deployment_plans,
                evolution_decisions_reader=persona_capital_runtime.list_evolution_decisions,
                approval_decisions_reader=approval_records,
                pending_approval_decisions_reader=pending_approval_records,
                approval_decisions_by_id_reader=approval_records_by_ids,
                decidable_evolution_decisions_reader=(
                    (lambda: decidable_evolution_records(persona_registry_store))
                    if default_pcr
                    else None
                ),
            ),
        )
    if persona_training is None:
        persona_port = (
            PersonaRegistryReadsPort(store=persona_registry_store)
            if persona_registry_store is not None
            else None
        )
        trainer_port = TrainingSessionTrainerPort(training=TrainingSessionHttpStore())
        persona_training = PersonaTrainingDomainPort(
            persona_port=persona_port,
            trainer_port=trainer_port,
        )
    if research_knowledge_source is None and persona_registry_store is not None:
        research_knowledge_source = getattr(persona_registry_store, "research_knowledge_source", None)
    return ReadSurfacePorts(
        operations_consultation=operations_consultation,
        persona_capital_runtime=persona_capital_runtime,
        ooda_management=ooda_management,
        research_knowledge_source=research_knowledge_source,
        lifecycle_telemetry_governance=lifecycle_telemetry_governance,
        persona_training=persona_training,
        job_read=job_read,
        paper_runtime_monitoring_sessions_provider=paper_runtime_monitoring_sessions_provider,
        paper_fleet_reconciler_url=paper_fleet_reconciler_url,
        paper_fleet_transport=paper_fleet_transport,
        reconciliation_drift_reads=reconciliation_drift_reads,
        persona_pool_versions_reader=read_persona_pool_versions,
        registry_entry_reader=read_registry_entry,
        latest_ranking_snapshot_reader=lambda surface="quarterly": latest_ranking_snapshot(
            ranking_store, surface=surface
        ),
    )


def create_in_memory_read_surface_ports(
    *,
    operations_consultation_kwargs: Optional[Dict[str, Any]] = None,
    persona_capital_runtime_kwargs: Optional[Dict[str, Any]] = None,
    ooda_management_kwargs: Optional[Dict[str, Any]] = None,
    research_knowledge_source_kwargs: Optional[Dict[str, Any]] = None,
    lifecycle_telemetry_governance_kwargs: Optional[Dict[str, Any]] = None,
    persona_training_kwargs: Optional[Dict[str, Any]] = None,
    job_read: Optional[JobReadPort] = None,
    paper_runtime_monitoring_sessions_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    paper_fleet_reconciler_url: Optional[str] = None,
    paper_fleet_transport: Optional[Any] = None,
    reconciliation_drift_reads: Optional[ReconciliationDriftReadsPort] = None,
    **generic_kwargs: Any,
) -> ReadSurfacePorts:
    """Factory creating an in-memory test double ReadSurfacePorts instance."""
    ops_port = create_in_memory_operations_consultation_port(**(operations_consultation_kwargs or {}))
    pcr_port = create_in_memory_persona_capital_runtime_port(**(persona_capital_runtime_kwargs or {}))
    ooda_kw = dict(ooda_management_kwargs or {})
    ooda_p = ooda_kw.get("ooda_port") or (
        OodaPacketsPort(records_provider=lambda: list(ooda_kw.get("ooda_packets") or []))
        if ooda_kw.get("ooda_packets") is not None
        else create_ooda_packets_port()
    )
    scl_p = ooda_kw.get("synthesis_conflict_logs_port") or SynthesisConflictLogsPort(records_provider=lambda: list(ooda_kw.get("synthesis_conflict_logs") or []))
    rq_p = ooda_kw.get("review_queue_port") or ManagementReviewQueuePort(
        deployment_plans_reader=lambda: list(ooda_kw.get("deployment_plans") or []),
        evolution_decisions_reader=lambda: list(ooda_kw.get("evolution_decisions") or []),
        approval_decisions_reader=lambda: list(ooda_kw.get("approval_decisions") or []),
        deployment_diffs_reader=lambda pid: (ooda_kw.get("deployment_diffs") or {}).get(pid),
    )
    ooda_port = OodaManagementDomainPort(
        ooda_port=ooda_p,
        synthesis_conflict_logs_port=scl_p,
        review_queue_port=rq_p,
    )
    rks_port = DefaultResearchKnowledgeSourcePort(**(research_knowledge_source_kwargs or {}))
    rks_port._has_injected_strategy_specs = True
    ltg_port = create_in_memory_lifecycle_telemetry_governance_port(**(lifecycle_telemetry_governance_kwargs or {}))
    pt_port = PersonaTrainingDomainPort(**(persona_training_kwargs or {}))
    paper_provider = paper_runtime_monitoring_sessions_provider
    if (
        paper_provider is None
        and paper_fleet_reconciler_url is None
        and paper_fleet_transport is None
    ):
        paper_provider = lambda: []
    if reconciliation_drift_reads is None and "reconciliation_records_provider" in generic_kwargs:
        reconciliation_drift_reads = ReconciliationDriftReadsPort(
            records_provider=generic_kwargs.get("reconciliation_records_provider")
        )
    return ReadSurfacePorts(
        operations_consultation=ops_port,
        persona_capital_runtime=pcr_port,
        ooda_management=ooda_port,
        research_knowledge_source=rks_port,
        lifecycle_telemetry_governance=ltg_port,
        persona_training=pt_port,
        job_read=job_read,
        paper_runtime_monitoring_sessions_provider=paper_provider,
        paper_fleet_reconciler_url=paper_fleet_reconciler_url,
        paper_fleet_transport=paper_fleet_transport,
        reconciliation_drift_reads=reconciliation_drift_reads,
        persona_pool_versions_reader=generic_kwargs.get("persona_pool_versions_reader"),
        registry_entry_reader=generic_kwargs.get("registry_entry_reader"),
    )
