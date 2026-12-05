"""Typed read and application service for the Research router.

Part of BFF-ROUTER-USECASE-CORRECTIVE-001.
Encapsulates data store / port accesses, validation, and domain use cases
for Knowledge Workbench, Research Notes, Evidence, Insights, Strategy Specs,
Institutional Memory, Conflict Logs, and Search away from HTTP route handlers.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, Set

from fastapi import HTTPException

try:
    from services.control_plane.bff.models import (
        ErrorCode,
        redact_evidence_refs,
    )
    from services.control_plane.bff.ports.research_knowledge_source import (
        ArtifactOwnerPageResult,
        ArtifactOwnerReadResult,
        EvidenceReadResult,
        ResearchKnowledgeSourcePort,
        ResearchWriteOwnerUnavailableError,
        _naive_utc,
        _parse_rfc3339,
        artifact_catalog_key,
        encode_artifact_owner_token,
        normalize_registry_catalog_row,
        normalize_research_catalog_row,
    )
    from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts
except (ImportError, ValueError):
    from ..models import (  # type: ignore[no-redef]
        ErrorCode,
        redact_evidence_refs,
    )
    from ..ports.research_knowledge_source import (  # type: ignore[no-redef]
        ArtifactOwnerPageResult,
        ArtifactOwnerReadResult,
        EvidenceReadResult,
        ResearchKnowledgeSourcePort,
        ResearchWriteOwnerUnavailableError,
        _naive_utc,
        _parse_rfc3339,
        artifact_catalog_key,
        encode_artifact_owner_token,
        normalize_registry_catalog_row,
        normalize_research_catalog_row,
    )
    from ..ports.read_surface_ports import ReadSurfacePorts  # type: ignore[no-redef]

from .client import ResearchCommandError

log = logging.getLogger(__name__)

_CATALOG_CURSOR_PREFIX = "m1:"


def _encode_catalog_cursor(state: Dict[str, Dict[str, Any]]) -> str:
    import base64
    import zlib

    raw = json.dumps(state, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    compressed = zlib.compress(raw, level=9, wbits=-15)
    payload = compressed if len(compressed) < len(raw) else raw
    return _CATALOG_CURSOR_PREFIX + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_catalog_cursor(token: Optional[str]) -> Optional[Dict[str, Dict[str, Any]]]:
    """Per-owner ``{token, done, total}`` anchors; ``None`` for no token or one that is not a merge cursor."""
    import base64
    import zlib

    text = str(token or "").strip()
    if not text.startswith(_CATALOG_CURSOR_PREFIX):
        return None
    body = text[len(_CATALOG_CURSOR_PREFIX):]
    try:
        raw_bytes = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (ValueError, UnicodeError):
        return None
    for wbits in (None, -15, 15):
        if wbits is not None and raw_bytes.startswith(b"{"):
            continue
        try:
            unpacked = raw_bytes if wbits is None else zlib.decompress(raw_bytes, wbits)
            decoded = json.loads(unpacked.decode("ascii"))
            if isinstance(decoded, dict):
                return decoded
        except Exception:  # noqa: BLE001
            continue
    return None


PageSlice = Callable[[List[Dict[str, Any]], Optional[str], int], Tuple[List[Dict[str, Any]], Optional[str]]]
SnapshotMeta = Callable[[str], Dict[str, Any]]
UtcNow = Callable[[], str]

_ANALYSIS_STATUSES = frozenset({"queued", "running", "completed", "failed"})
_DATE_RANGES = frozenset({"24h", "7d", "30d", "90d"})
_ARTIFACT_STATUSES = frozenset({"pending", "sealed", "superseded", "failed"})

_KW02_ATTACHMENT_TYPES = frozenset({"research_ticket", "persona", "strategy_spec", "free_standing"})
_KW02_ATTACHMENT_ID_PATTERNS = {
    "research_ticket": re.compile(r"^tkt-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"),
    "persona": re.compile(r"^persona-[A-Za-z0-9][A-Za-z0-9_-]*$"),
    "strategy_spec": re.compile(r"^strat-[A-Za-z0-9-]+$"),
}
_KW02_MEMORY_ANCHOR_PATTERN = re.compile(
    r"^mem-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_KW03_LINKED_ENTITY_TYPES = frozenset({
    "memory_entry", "research_note", "insight_card", "strategy_spec", "experiment", "artifact",
})
_KW03_LINK_TYPES = frozenset({
    "supporting_evidence", "counter_evidence", "citation", "provenance", "corroboration",
})
_KW03_CREDIBILITY_TIERS = frozenset({"primary", "secondary", "tertiary", "unverified"})
_KW04_STATUSES = frozenset({"active", "superseded", "archived", "all"})
_KW04_LINKED_ENTITY_TYPES = frozenset({
    "memory_entry", "research_note", "evidence_ref", "strategy_spec", "experiment",
})
_KW04_RECENCY_VALUES = frozenset({"7d", "30d", "90d", "all"})
_KW05_LIFECYCLE_STATES = frozenset({"draft", "candidate", "approved", "retired", "all"})

_ENTITY_TYPE_EVIDENCE_KIND: Dict[str, str] = {
    "strategy_spec": "strategy",
    "strategy": "strategy",
    "persona": "persona",
    "deployment_plan": "deployment",
    "deployment": "deployment",
    "runtime": "runtime",
    "runtime_binding": "runtime",
    "alert": "alert",
    "incident": "incident",
    "job": "job",
    "audit": "audit",
    "metric": "metric",
    "policy": "policy",
    "approval": "approval",
    "artifact": "artifact",
    "signal": "signal",
    "journal": "journal",
    "postmortem": "postmortem",
}


class ResearchValidationError(ValueError):
    """A client input error that the HTTP adapter turns into a BFF error."""

    def __init__(
        self,
        message: str,
        *,
        field: str,
        status_code: int = 422,
        error_code: str = "VALIDATION_FAILED",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.field = field
        self.status_code = status_code
        self.error_code = error_code
        self.details = dict(details) if details else {}


class ResearchNotFoundError(LookupError):
    """Raised when a durable typed record is absent."""

    def __init__(self, label: str, entity_id: str) -> None:
        super().__init__(f"{label} {entity_id} does not exist")
        self.label = label
        self.entity_id = entity_id


def _filter_by_status_csv(records: List[Dict[str, Any]], status: Optional[str]) -> List[Dict[str, Any]]:
    if not status:
        return list(records)
    requested = {s.strip().lower() for s in status.split(",") if s.strip()}
    return [r for r in records if str(r.get("status") or "").strip().lower() in requested]


def _legacy_artifact_reference_values(record: Dict[str, Any], field: str) -> set[str]:
    candidates: List[Any] = [record.get(field)]
    linkage = record.get("research_linkage")
    if isinstance(linkage, dict):
        candidates.extend(
            linkage.get(key)
            for key in (field, f"{field}_ref", f"linked_{field}")
        )
    if field == "experiment_id":
        candidates.append(record.get("produced_by_experiment_id"))
        candidates.append(record.get("experiment_refs"))
    if field == "lineage_id":
        lineage = record.get("lineage")
        if isinstance(lineage, dict):
            candidates.append(lineage.get("lineage_id"))

    values: set[str] = set()
    for candidate in candidates:
        if isinstance(candidate, dict):
            candidate = (
                candidate.get(field)
                or candidate.get("id")
                or candidate.get("ref")
            )
        elif isinstance(candidate, list):
            for item in candidate:
                if isinstance(item, dict):
                    item = item.get(field) or item.get("id") or item.get("ref")
                if item not in (None, ""):
                    values.add(str(item))
            continue
        if candidate not in (None, ""):
            values.add(str(candidate))
    return values


def _filter_legacy_artifacts(
    records: List[Dict[str, Any]],
    *,
    experiment_id: Optional[str],
    ticket_id: Optional[str],
    lineage_id: Optional[str],
    status: Optional[str],
) -> List[Dict[str, Any]]:
    requested = {
        "experiment_id": experiment_id,
        "ticket_id": ticket_id,
        "lineage_id": lineage_id,
    }
    filtered = list(records)
    for field, expected in requested.items():
        if expected not in (None, ""):
            filtered = [
                record
                for record in filtered
                if str(expected) in _legacy_artifact_reference_values(record, field)
            ]
    if status is not None:
        filtered = [
            record
            for record in filtered
            if str(record.get("status") or "").strip().lower() == status
        ]
    return filtered



class ResearchPortWiring(ResearchKnowledgeSourcePort):
    """Explicit domain-specific typed dependency wiring for Research domain.

    Binds declared research operations directly to typed owner dependencies
    (ReadSurfacePorts, ResearchKnowledgeSourcePort) with concrete parameter signatures
    and explicit owner bindings, without generic runtime forwarding.
    """

    def __init__(
        self,
        read_surface: Optional[ReadSurfacePorts] = None,
        knowledge_source: Optional[ResearchKnowledgeSourcePort] = None,
    ) -> None:
        self._read_surface: Optional[ReadSurfacePorts] = read_surface
        self._ks: Optional[ResearchKnowledgeSourcePort] = knowledge_source

    # -------------------------------------------------------------------------
    # Surface & Dataset metadata
    # -------------------------------------------------------------------------
    def dataset_source(self, dataset: str) -> str:
        if self._read_surface is not None and hasattr(self._read_surface, "dataset_source"):
            try:
                res = self._read_surface.dataset_source(dataset)
                if res and res != "missing":
                    return res
            except (AttributeError, NotImplementedError):
                pass
        if self._ks is not None and hasattr(self._ks, "dataset_source"):
            try:
                res = self._ks.dataset_source(dataset)
                if res:
                    return res
            except (AttributeError, NotImplementedError):
                pass
        return "missing"

    def dataset_surface_status(
        self,
        dataset: str,
        *,
        snapshot_at: str,
        source: Optional[str] = None,
        has_data: bool = True,
        missing_message: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "dataset_surface_status"):
            return self._read_surface.dataset_surface_status(
                dataset,
                snapshot_at=snapshot_at,
                source=source,
                has_data=has_data,
                missing_message=missing_message,
            )
        if self._ks is not None and hasattr(self._ks, "dataset_surface_status"):
            return self._ks.dataset_surface_status(
                dataset,
                snapshot_at=snapshot_at,
                source=source,
                has_data=has_data,
                missing_message=missing_message,
            )
        raise AttributeError("Research port operation 'dataset_surface_status' not implemented")

    # -------------------------------------------------------------------------
    # Knowledge & Evidence (KW-02, KW-03, KW-04, KW-05)
    # -------------------------------------------------------------------------
    def list_research_notes(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_research_notes"):
            return self._read_surface.list_research_notes()
        if self._ks is not None and hasattr(self._ks, "list_research_notes"):
            return self._ks.list_research_notes()
        raise AttributeError("Research port operation 'list_research_notes' not implemented")

    def get_research_note(self, note_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_note"):
            return self._read_surface.get_research_note(note_id)
        if self._ks is not None and hasattr(self._ks, "get_research_note"):
            return self._ks.get_research_note(note_id)
        raise AttributeError("Research port operation 'get_research_note' not implemented")

    def create_research_note(self, note: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "create_research_note"):
            return self._read_surface.create_research_note(note)
        if self._ks is not None and hasattr(self._ks, "create_research_note"):
            return self._ks.create_research_note(note)
        raise AttributeError("Research port operation 'create_research_note' not implemented")

    def list_evidence_refs(
        self,
        *,
        tenant_id: Optional[str] = None,
        include_tenant_agnostic: bool = True,
        linked_entities: Optional[set[tuple[str, str]]] = None,
        source_types: Optional[set[str]] = None,
        include_scope_metadata: bool = False,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_evidence_refs"):
            return self._read_surface.list_evidence_refs(
                tenant_id=tenant_id,
                include_tenant_agnostic=include_tenant_agnostic,
                linked_entities=linked_entities,
                source_types=source_types,
                include_scope_metadata=include_scope_metadata,
            )
        if self._ks is not None and hasattr(self._ks, "list_evidence_refs"):
            return self._ks.list_evidence_refs(
                tenant_id=tenant_id,
                include_tenant_agnostic=include_tenant_agnostic,
                linked_entities=linked_entities,
                source_types=source_types,
                include_scope_metadata=include_scope_metadata,
            )
        raise AttributeError("Research port operation 'list_evidence_refs' not implemented")

    def read_evidence_refs(
        self,
        *,
        tenant_id: Optional[str] = None,
        include_tenant_agnostic: bool = True,
        linked_entities: Optional[set[tuple[str, str]]] = None,
        source_types: Optional[set[str]] = None,
        include_scope_metadata: bool = False,
        page_token: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> EvidenceReadResult:
        read_args = dict(
            tenant_id=tenant_id,
            include_tenant_agnostic=include_tenant_agnostic,
            linked_entities=linked_entities,
            source_types=source_types,
            include_scope_metadata=include_scope_metadata,
            page_token=page_token,
            page_size=page_size,
        )
        if self._read_surface is not None and hasattr(self._read_surface, "read_evidence_refs"):
            return self._read_surface.read_evidence_refs(**read_args)
        if self._ks is not None and hasattr(self._ks, "read_evidence_refs"):
            return self._ks.read_evidence_refs(**read_args)
        # Port without per-read availability: infer from the list call itself.
        items = self.list_evidence_refs()
        owner = self._ks if self._ks is not None else self._read_surface
        source_fn = getattr(owner, "dataset_source", None)
        source = source_fn("evidence_refs") if callable(source_fn) else "missing"
        return EvidenceReadResult(
            list(items or []),
            len(items or []),
            "unavailable" if source in ("missing", "unavailable") else "ok",
            source,
        )

    def get_evidence_ref(self, ref_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_evidence_ref"):
            return self._read_surface.get_evidence_ref(ref_id)
        if self._ks is not None and hasattr(self._ks, "get_evidence_ref"):
            return self._ks.get_evidence_ref(ref_id)
        raise AttributeError("Research port operation 'get_evidence_ref' not implemented")

    def read_evidence_ref_detail(self, ref_id: Optional[str]) -> Any:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_evidence_ref_detail"):
                return owner.read_evidence_ref_detail(ref_id)
        record = self.get_evidence_ref_detail(ref_id)
        source = self.dataset_source("evidence_refs")
        return record, EvidenceReadResult(
            [record] if record else [],
            1 if record else 0,
            "unavailable" if source in ("missing", "unavailable") else "ok",
            source,
        )

    def read_evidence_ref_item(self, ref_id: Optional[str]) -> Any:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_evidence_ref_item"):
                return owner.read_evidence_ref_item(ref_id)
        raise AttributeError("Research port operation 'read_evidence_ref_item' not implemented")

    def get_evidence_ref_detail(self, ref_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_evidence_ref_detail"):
            return self._read_surface.get_evidence_ref_detail(ref_id)
        if self._ks is not None and hasattr(self._ks, "get_evidence_ref_detail"):
            return self._ks.get_evidence_ref_detail(ref_id)
        raise AttributeError("Research port operation 'get_evidence_ref_detail' not implemented")

    def list_insight_cards(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_insight_cards"):
            return self._read_surface.list_insight_cards()
        if self._ks is not None and hasattr(self._ks, "list_insight_cards"):
            return self._ks.list_insight_cards()
        raise AttributeError("Research port operation 'list_insight_cards' not implemented")

    def get_insight_card(self, insight_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_insight_card"):
            return self._read_surface.get_insight_card(insight_id)
        if self._ks is not None and hasattr(self._ks, "get_insight_card"):
            return self._ks.get_insight_card(insight_id)
        raise AttributeError("Research port operation 'get_insight_card' not implemented")

    def get_insight_card_detail(self, insight_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_insight_card_detail"):
            return self._read_surface.get_insight_card_detail(insight_id)
        if self._ks is not None and hasattr(self._ks, "get_insight_card_detail"):
            return self._ks.get_insight_card_detail(insight_id)
        raise AttributeError("Research port operation 'get_insight_card_detail' not implemented")

    def list_strategy_specs(
        self,
        *,
        lifecycle_state: Optional[str] = None,
        source_kind: Optional[str] = None,
        persona_id: Optional[str] = None,
        include_retired: bool = False,
        include_fixture_pack: bool = False,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_strategy_specs"):
            return self._read_surface.list_strategy_specs(
                lifecycle_state=lifecycle_state,
                source_kind=source_kind,
                persona_id=persona_id,
                include_retired=include_retired,
                include_fixture_pack=include_fixture_pack,
            )
        if self._ks is not None and hasattr(self._ks, "list_strategy_specs"):
            return self._ks.list_strategy_specs(
                lifecycle_state=lifecycle_state,
                source_kind=source_kind,
                persona_id=persona_id,
                include_retired=include_retired,
                include_fixture_pack=include_fixture_pack,
            )
        raise AttributeError("Research port operation 'list_strategy_specs' not implemented")

    def get_strategy_spec(self, strategy_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_strategy_spec"):
            return self._read_surface.get_strategy_spec(strategy_id)
        if self._ks is not None and hasattr(self._ks, "get_strategy_spec"):
            return self._ks.get_strategy_spec(strategy_id)
        raise AttributeError("Research port operation 'get_strategy_spec' not implemented")

    def get_strategy_spec_detail(
        self,
        strategy_id: Optional[str],
        *,
        version_selector: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_strategy_spec_detail"):
            return self._read_surface.get_strategy_spec_detail(strategy_id, version_selector=version_selector)
        if self._ks is not None and hasattr(self._ks, "get_strategy_spec_detail"):
            return self._ks.get_strategy_spec_detail(strategy_id, version_selector=version_selector)
        raise AttributeError("Research port operation 'get_strategy_spec_detail' not implemented")

    def list_strategy_spec_versions(self, strategy_id: Optional[str]) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_strategy_spec_versions"):
            return self._read_surface.list_strategy_spec_versions(strategy_id)
        if self._ks is not None and hasattr(self._ks, "list_strategy_spec_versions"):
            return self._ks.list_strategy_spec_versions(strategy_id)
        raise AttributeError("Research port operation 'list_strategy_spec_versions' not implemented")

    def compare_strategy_spec_versions(
        self,
        strategy_id: Optional[str],
        *,
        left_selector: str,
        right_selector: str,
    ) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "compare_strategy_spec_versions"):
            return self._read_surface.compare_strategy_spec_versions(
                strategy_id, left_selector=left_selector, right_selector=right_selector
            )
        if self._ks is not None and hasattr(self._ks, "compare_strategy_spec_versions"):
            return self._ks.compare_strategy_spec_versions(
                strategy_id, left_selector=left_selector, right_selector=right_selector
            )
        raise AttributeError("Research port operation 'compare_strategy_spec_versions' not implemented")

    # -------------------------------------------------------------------------
    # Institutional Memory
    # -------------------------------------------------------------------------
    def list_institutional_memory_entries(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_institutional_memory_entries"):
            return self._read_surface.list_institutional_memory_entries()
        if self._ks is not None and hasattr(self._ks, "list_institutional_memory_entries"):
            return self._ks.list_institutional_memory_entries()
        raise AttributeError("Research port operation 'list_institutional_memory_entries' not implemented")

    def get_institutional_memory_entry(self, entry_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_institutional_memory_entry"):
            return self._read_surface.get_institutional_memory_entry(entry_id)
        if self._ks is not None and hasattr(self._ks, "get_institutional_memory_entry"):
            return self._ks.get_institutional_memory_entry(entry_id)
        raise AttributeError("Research port operation 'get_institutional_memory_entry' not implemented")

    # -------------------------------------------------------------------------
    # Research Tickets (RW-01)
    # -------------------------------------------------------------------------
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
        for source in (self._read_surface, self._ks):
            if source is not None and hasattr(source, "list_research_ticket_page"):
                return source.list_research_ticket_page(
                    statuses=statuses, owner=owner,
                    meeting_type=meeting_type, subject_ref=subject_ref,
                    action_state=action_state, due_before=due_before,
                    submitted_after=submitted_after, updated_after=updated_after,
                    human_actionable=human_actionable, page_token=page_token,
                    page_size=page_size
                )
        raise ResearchWriteOwnerUnavailableError("Paged Research ticket owner unavailable")

    def list_research_tickets(
        self,
        *,
        statuses: Optional[List[str]] = None,
        owner: Optional[str] = None,
        include_fixture_pack: bool = False,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_research_tickets"):
            return self._read_surface.list_research_tickets(
                statuses=statuses, owner=owner, include_fixture_pack=include_fixture_pack
            )
        if self._ks is not None and hasattr(self._ks, "list_research_tickets"):
            return self._ks.list_research_tickets(
                statuses=statuses, owner=owner, include_fixture_pack=include_fixture_pack
            )
        raise AttributeError("Research port operation 'list_research_tickets' not implemented")

    def get_research_ticket(self, ticket_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_ticket"):
            return self._read_surface.get_research_ticket(ticket_id)
        if self._ks is not None and hasattr(self._ks, "get_research_ticket"):
            return self._ks.get_research_ticket(ticket_id)
        raise AttributeError("Research port operation 'get_research_ticket' not implemented")

    def create_research_ticket(
        self,
        *,
        title: str,
        description: str,
        priority: str,
        owner: str,
        actor_id: str,
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "create_research_ticket"):
            return self._read_surface.create_research_ticket(
                title=title,
                description=description,
                priority=priority,
                owner=owner,
                actor_id=actor_id,
                created_at=created_at,
            )
        if self._ks is not None and hasattr(self._ks, "create_research_ticket"):
            return self._ks.create_research_ticket(
                title=title,
                description=description,
                priority=priority,
                owner=owner,
                actor_id=actor_id,
                created_at=created_at,
            )
        raise AttributeError("Research port operation 'create_research_ticket' not implemented")

    def patch_research_ticket(
        self,
        ticket_id: str,
        *,
        patch: Dict[str, Any],
        actor_id: str,
        updated_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "patch_research_ticket"):
            return self._read_surface.patch_research_ticket(
                ticket_id, patch=patch, actor_id=actor_id, updated_at=updated_at
            )
        if self._ks is not None and hasattr(self._ks, "patch_research_ticket"):
            return self._ks.patch_research_ticket(
                ticket_id, patch=patch, actor_id=actor_id, updated_at=updated_at
            )
        raise AttributeError("Research port operation 'patch_research_ticket' not implemented")

    # -------------------------------------------------------------------------
    # Research Analyses (RW-03)
    # -------------------------------------------------------------------------
    def list_research_analyses(
        self,
        *,
        ticket_id: Optional[str] = None,
        experiment_id: Optional[str] = None,
        statuses: Optional[List[str]] = None,
        date_range: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_research_analyses"):
            return self._read_surface.list_research_analyses(
                ticket_id=ticket_id, experiment_id=experiment_id, statuses=statuses, date_range=date_range
            )
        if self._ks is not None and hasattr(self._ks, "list_research_analyses"):
            return self._ks.list_research_analyses(
                ticket_id=ticket_id, experiment_id=experiment_id, statuses=statuses, date_range=date_range
            )
        raise AttributeError("Research port operation 'list_research_analyses' not implemented")

    def get_research_analysis(self, analysis_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_analysis"):
            return self._read_surface.get_research_analysis(analysis_id)
        if self._ks is not None and hasattr(self._ks, "get_research_analysis"):
            return self._ks.get_research_analysis(analysis_id)
        raise AttributeError("Research port operation 'get_research_analysis' not implemented")

    # -------------------------------------------------------------------------
    # Research Experiments (RW-04)
    # -------------------------------------------------------------------------
    def list_research_experiments(
        self,
        *,
        ticket_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_research_experiments"):
            return self._read_surface.list_research_experiments(ticket_id=ticket_id, status=status)
        if self._ks is not None and hasattr(self._ks, "list_research_experiments"):
            return self._ks.list_research_experiments(ticket_id=ticket_id, status=status)
        raise AttributeError("Research port operation 'list_research_experiments' not implemented")

    def get_research_experiment(self, experiment_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_experiment"):
            return self._read_surface.get_research_experiment(experiment_id)
        if self._ks is not None and hasattr(self._ks, "get_research_experiment"):
            return self._ks.get_research_experiment(experiment_id)
        raise AttributeError("Research port operation 'get_research_experiment' not implemented")

    def create_research_experiment(
        self,
        *,
        ticket_id: str,
        experiment_name: str,
        strategy_selector: Dict[str, Any],
        parameter_set: Dict[str, Any],
        run_config: Dict[str, Any],
        launch_context: Dict[str, Any],
        queued_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "create_research_experiment"):
            return self._read_surface.create_research_experiment(
                ticket_id=ticket_id,
                experiment_name=experiment_name,
                strategy_selector=strategy_selector,
                parameter_set=parameter_set,
                run_config=run_config,
                launch_context=launch_context,
                queued_at=queued_at,
            )
        if self._ks is not None and hasattr(self._ks, "create_research_experiment"):
            return self._ks.create_research_experiment(
                ticket_id=ticket_id,
                experiment_name=experiment_name,
                strategy_selector=strategy_selector,
                parameter_set=parameter_set,
                run_config=run_config,
                launch_context=launch_context,
                queued_at=queued_at,
            )
        raise AttributeError("Research port operation 'create_research_experiment' not implemented")

    def cancel_research_experiment(
        self,
        experiment_id: str,
        *,
        completed_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "cancel_research_experiment"):
            return self._read_surface.cancel_research_experiment(experiment_id, completed_at=completed_at)
        if self._ks is not None and hasattr(self._ks, "cancel_research_experiment"):
            return self._ks.cancel_research_experiment(experiment_id, completed_at=completed_at)
        raise AttributeError("Research port operation 'cancel_research_experiment' not implemented")

    # -------------------------------------------------------------------------
    # Research Artifacts (RW-05)
    # -------------------------------------------------------------------------
    def list_research_artifacts(
        self,
        *,
        artifact_type: Optional[str] = None,
        status: Optional[str] = None,
        tags: Optional[List[str]] = None,
        author: Optional[str] = None,
        date_range: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_research_artifacts"):
            return self._read_surface.list_research_artifacts(
                artifact_type=artifact_type, status=status, tags=tags, author=author, date_range=date_range
            )
        if self._ks is not None and hasattr(self._ks, "list_research_artifacts"):
            return self._ks.list_research_artifacts(
                artifact_type=artifact_type, status=status, tags=tags, author=author, date_range=date_range
            )
        raise AttributeError("Research port operation 'list_research_artifacts' not implemented")

    def get_research_artifact(self, artifact_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_artifact"):
            return self._read_surface.get_research_artifact(artifact_id)
        if self._ks is not None and hasattr(self._ks, "get_research_artifact"):
            return self._ks.get_research_artifact(artifact_id)
        raise AttributeError("Research port operation 'get_research_artifact' not implemented")

    def read_registry_strategy_artifacts(self) -> ArtifactOwnerReadResult:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_registry_strategy_artifacts"):
                return owner.read_registry_strategy_artifacts()
        return ArtifactOwnerReadResult([], "unconfigured", "missing")

    def read_registry_strategy_artifact_detail(
        self, artifact_id: Optional[str]
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_registry_strategy_artifact_detail"):
                return owner.read_registry_strategy_artifact_detail(artifact_id)
        return None, "unconfigured"

    def read_research_artifact_catalog_rows(self) -> ArtifactOwnerReadResult:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_research_artifact_catalog_rows"):
                return owner.read_research_artifact_catalog_rows()
        try:
            rows = self.list_research_artifacts() or []
        except Exception as exc:
            return ArtifactOwnerReadResult([], "failed", "unavailable", str(exc))
        owner = self._ks if self._ks is not None else self._read_surface
        source_fn = getattr(owner, "dataset_source", None)
        source = str(source_fn("research_artifacts") or "missing") if callable(source_fn) else "missing"
        if source in ("missing", "unavailable") and not rows:
            return ArtifactOwnerReadResult(
                [],
                "failed" if source == "unavailable" else "unconfigured",
                source,
            )
        return ArtifactOwnerReadResult(
            [normalize_research_catalog_row(r) for r in rows if isinstance(r, dict)],
            "ok",
            source if source not in ("missing", "unavailable") else "typed_store",
        )

    def read_registry_strategy_artifacts_page(self, *, page_size: int, page_token: Optional[str] = None):
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_registry_strategy_artifacts_page"):
                return owner.read_registry_strategy_artifacts_page(page_size=page_size, page_token=page_token)
        raise NotImplementedError("read_registry_strategy_artifacts_page")

    def read_research_artifact_catalog_page(self, *, page_size: int, page_token: Optional[str] = None):
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "read_research_artifact_catalog_page"):
                return owner.read_research_artifact_catalog_page(page_size=page_size, page_token=page_token)
        raise NotImplementedError("read_research_artifact_catalog_page")

    def compare_research_artifacts(self, artifact_ids: List[str]) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "compare_research_artifacts"):
            return self._read_surface.compare_research_artifacts(artifact_ids)
        if self._ks is not None and hasattr(self._ks, "compare_research_artifacts"):
            return self._ks.compare_research_artifacts(artifact_ids)
        raise AttributeError("Research port operation 'compare_research_artifacts' not implemented")

    # -------------------------------------------------------------------------
    # Search & Governed Search (RW-02)
    # -------------------------------------------------------------------------
    def get_research_search_index(self) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_search_index"):
            return self._read_surface.get_research_search_index()
        if self._ks is not None and hasattr(self._ks, "get_research_search_index"):
            return self._ks.get_research_search_index()
        raise AttributeError("Research port operation 'get_research_search_index' not implemented")

    def get_last_governed_search_refs(self) -> Dict[str, Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_last_governed_search_refs"):
            return self._read_surface.get_last_governed_search_refs()
        if self._ks is not None and hasattr(self._ks, "get_last_governed_search_refs"):
            return self._ks.get_last_governed_search_refs()
        raise AttributeError("Research port operation 'get_last_governed_search_refs' not implemented")

    def list_research_search_results(
        self,
        *,
        query: str,
        match_type: str = "all",
        status: Optional[str] = None,
        date_range: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_research_search_results"):
            return self._read_surface.list_research_search_results(
                query=query, match_type=match_type, status=status, date_range=date_range
            )
        if self._ks is not None and hasattr(self._ks, "list_research_search_results"):
            return self._ks.list_research_search_results(
                query=query, match_type=match_type, status=status, date_range=date_range
            )
        raise AttributeError("Research port operation 'list_research_search_results' not implemented")

    def get_search_ops_snapshot(
        self,
        *,
        pipeline_run_limit: int = 50,
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_search_ops_snapshot"):
            return self._read_surface.get_search_ops_snapshot(pipeline_run_limit=pipeline_run_limit)
        if self._ks is not None and hasattr(self._ks, "get_search_ops_snapshot"):
            return self._ks.get_search_ops_snapshot(pipeline_run_limit=pipeline_run_limit)
        raise AttributeError("Research port operation 'get_search_ops_snapshot' not implemented")

    # -------------------------------------------------------------------------
    # Source Ingestion & Ops (SVC-SOURCE-SEARCH-OPS-BFF)
    # -------------------------------------------------------------------------
    def get_source_connector_registry(self) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_source_connector_registry"):
            return self._read_surface.get_source_connector_registry()
        if self._ks is not None and hasattr(self._ks, "get_source_connector_registry"):
            return self._ks.get_source_connector_registry()
        raise AttributeError("Research port operation 'get_source_connector_registry' not implemented")

    def get_source_change_proposals(
        self,
        *,
        status: Optional[str] = None,
        proposal_type: Optional[str] = None,
        source_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_source_change_proposals"):
            return self._read_surface.get_source_change_proposals(
                status=status, proposal_type=proposal_type, source_kind=source_kind
            )
        if self._ks is not None and hasattr(self._ks, "get_source_change_proposals"):
            return self._ks.get_source_change_proposals(
                status=status, proposal_type=proposal_type, source_kind=source_kind
            )
        raise AttributeError("Research port operation 'get_source_change_proposals' not implemented")

    def get_source_ops_snapshot(
        self,
        *,
        crawl_run_limit: int = 50,
        dlq_status: Optional[str] = None,
        frontier_status: Optional[str] = None,
        audit_limit: int = 20,
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_source_ops_snapshot"):
            return self._read_surface.get_source_ops_snapshot(
                crawl_run_limit=crawl_run_limit,
                dlq_status=dlq_status,
                frontier_status=frontier_status,
                audit_limit=audit_limit,
            )
        if self._ks is not None and hasattr(self._ks, "get_source_ops_snapshot"):
            return self._ks.get_source_ops_snapshot(
                crawl_run_limit=crawl_run_limit,
                dlq_status=dlq_status,
                frontier_status=frontier_status,
                audit_limit=audit_limit,
            )
        raise AttributeError("Research port operation 'get_source_ops_snapshot' not implemented")

    def get_source_health_usage_snapshot(self) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_source_health_usage_snapshot"):
            return self._read_surface.get_source_health_usage_snapshot()
        if self._ks is not None and hasattr(self._ks, "get_source_health_usage_snapshot"):
            return self._ks.get_source_health_usage_snapshot()
        raise AttributeError("Research port operation 'get_source_health_usage_snapshot' not implemented")

    # -------------------------------------------------------------------------
    # Optional Surface & Host Bindings
    # -------------------------------------------------------------------------
    def get_experiment_bff(self, exp_id: str) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_experiment_bff"):
            return self._read_surface.get_experiment_bff(exp_id)
        if self._ks is not None and hasattr(self._ks, "get_research_experiment"):
            return self._ks.get_research_experiment(exp_id)
        raise AttributeError("Research port operation 'get_experiment_bff' not implemented")

    def list_experiments_bff(self, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_experiments_bff"):
            return self._read_surface.list_experiments_bff(status=status)
        return self.list_research_experiments(status=status)

    def create_experiment_bff(
        self,
        *,
        name: str,
        actor_id: Optional[str] = None,
        created_at: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        status: str = "active",
    ) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "create_experiment_bff"):
            return self._read_surface.create_experiment_bff(
                name=name,
                actor_id=actor_id,
                created_at=created_at,
                params=params,
                status=status,
            )
        ticket_id = str((params or {}).get("ticket_id") or "")
        return self.create_research_experiment(
            ticket_id=ticket_id,
            experiment_name=name,
            strategy_selector=(params or {}).get("strategy_selector") or {},
            parameter_set=(params or {}).get("parameter_set") or {},
            run_config=(params or {}).get("run_config") or {},
            launch_context=(params or {}).get("launch_context") or {"actor_id": actor_id or "system"},
            queued_at=created_at,
        )

    def get_experiment_logs(self, experiment_id: str) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_experiment_logs"):
            return self._read_surface.get_experiment_logs(experiment_id)
        return []

    def get_experiment_metrics(self, experiment_id: str) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_experiment_metrics"):
            return self._read_surface.get_experiment_metrics(experiment_id)
        return {}

    def get_experiment_artifacts(self, experiment_id: str) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_experiment_artifacts"):
            return self._read_surface.get_experiment_artifacts(experiment_id)
        return []

    def get_research_oss_preactivation_snapshot(self, *, activity_limit: int = 20) -> Dict[str, Any]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_research_oss_preactivation_snapshot"):
            return self._read_surface.get_research_oss_preactivation_snapshot(activity_limit=activity_limit)
        raise AttributeError("Research port operation 'get_research_oss_preactivation_snapshot' not implemented")

    def list_synthesis_conflict_logs(
        self,
        *,
        capital_pool_id: Optional[str] = None,
        scope_ref: Optional[str] = None,
        proposal_id: Optional[str] = None,
        sponsor_persona_id: Optional[str] = None,
        synthesis_method: Optional[str] = None,
        committee_ref: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_synthesis_conflict_logs"):
            return self._read_surface.list_synthesis_conflict_logs(
                capital_pool_id=capital_pool_id,
                scope_ref=scope_ref,
                proposal_id=proposal_id,
                sponsor_persona_id=sponsor_persona_id,
                synthesis_method=synthesis_method,
                committee_ref=committee_ref,
            )
        if self._ks is not None and hasattr(self._ks, "list_synthesis_conflict_logs"):
            return self._ks.list_synthesis_conflict_logs(
                capital_pool_id=capital_pool_id,
                scope_ref=scope_ref,
                proposal_id=proposal_id,
                sponsor_persona_id=sponsor_persona_id,
                synthesis_method=synthesis_method,
                committee_ref=committee_ref,
            )
        return []

    def get_synthesis_conflict_log(self, log_id: str) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_synthesis_conflict_log"):
            return self._read_surface.get_synthesis_conflict_log(log_id)
        if self._ks is not None and hasattr(self._ks, "get_synthesis_conflict_log"):
            return self._ks.get_synthesis_conflict_log(log_id)
        return None

    def list_strategies(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_strategies"):
            return self._read_surface.list_strategies()
        raise AttributeError("Research port operation 'list_strategies' not implemented")

    def list_strategy_summaries(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_strategy_summaries"):
            return self._read_surface.list_strategy_summaries()
        raise AttributeError("Research port operation 'list_strategy_summaries' not implemented")

    def _read_surface_uses_custom_unpaged_strategy_list(self) -> bool:
        if self._read_surface is None:
            return False
        if getattr(self._read_surface, "allow_local_snapshot_fallback", False):
            return True
        from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts

        if isinstance(self._read_surface, ReadSurfacePorts):
            return False
        rs_dict = getattr(self._read_surface, "__dict__", {}) or {}
        rs_cls = type(self._read_surface)
        has_page_method = (
            "list_strategy_summaries_page" in rs_dict
            or "list_strategy_specs_page" in rs_dict
            or hasattr(rs_cls, "list_strategy_summaries_page")
            or hasattr(rs_cls, "list_strategy_specs_page")
        )
        if has_page_method:
            return False
        has_unpaged_method = (
            "list_strategies" in rs_dict
            or "list_strategy_summaries" in rs_dict
            or "list_strategy_specs" in rs_dict
            or hasattr(rs_cls, "list_strategies")
            or hasattr(rs_cls, "list_strategy_summaries")
            or hasattr(rs_cls, "list_strategy_specs")
        )
        if not has_unpaged_method:
            return False
        has_registry_url = bool(
            os.getenv("PANTHEON_REGISTRY_API_URL") or os.getenv("PANTHEON_REGISTRY_URL")
        )
        has_ks_injected = bool(getattr(self._ks, "_strategy_specs", None))
        return not (has_registry_url or has_ks_injected)

    def list_strategy_specs_page(
        self,
        *,
        state: Optional[str] = None,
        exclude_state: Optional[str] = None,
        persona_id: Optional[str] = None,
        query: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
    ) -> Optional[Dict[str, Any]]:
        if self._read_surface_uses_custom_unpaged_strategy_list():
            return None
        if self._read_surface is not None and hasattr(self._read_surface, "list_strategy_specs_page"):
            return self._read_surface.list_strategy_specs_page(
                state=state,
                exclude_state=exclude_state,
                persona_id=persona_id,
                query=query,
                page_token=page_token,
                page_size=page_size,
            )
        if self._ks is not None and hasattr(self._ks, "list_strategy_specs_page"):
            return self._ks.list_strategy_specs_page(
                state=state,
                exclude_state=exclude_state,
                persona_id=persona_id,
                query=query,
                page_token=page_token,
                page_size=page_size,
            )
        return None

    def list_strategy_summaries_page(
        self,
        *,
        state: Optional[str] = None,
        exclude_state: Optional[str] = None,
        persona_id: Optional[str] = None,
        query: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
    ) -> Optional[Dict[str, Any]]:
        if self._read_surface_uses_custom_unpaged_strategy_list():
            return None
        if self._read_surface is not None and hasattr(self._read_surface, "list_strategy_summaries_page"):
            return self._read_surface.list_strategy_summaries_page(
                state=state,
                exclude_state=exclude_state,
                persona_id=persona_id,
                query=query,
                page_token=page_token,
                page_size=page_size,
            )
        return self.list_strategy_specs_page(
            state=state,
            exclude_state=exclude_state,
            persona_id=persona_id,
            query=query,
            page_token=page_token,
            page_size=page_size,
        )

    def list_personas(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_personas"):
            return self._read_surface.list_personas()
        raise AttributeError("Research port operation 'list_personas' not implemented")

    def list_capital_pools(self) -> List[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "list_capital_pools"):
            return self._read_surface.list_capital_pools()
        raise AttributeError("Research port operation 'list_capital_pools' not implemented")

    def get_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._read_surface is not None and hasattr(self._read_surface, "get_persona"):
            return self._read_surface.get_persona(persona_id)
        return None

    def get_strategy_labels(self) -> Dict[str, Dict[str, str]]:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "get_strategy_labels"):
                return owner.get_strategy_labels()
        raise AttributeError("Research port operation 'get_strategy_labels' not implemented")

    def get_strategy_persona_bindings(self) -> Dict[str, List[str]]:
        for owner in (self._read_surface, self._ks):
            if owner is not None and hasattr(owner, "get_strategy_persona_bindings"):
                return owner.get_strategy_persona_bindings()
            nested_ks = getattr(owner, "research_knowledge_source", None)
            if nested_ks is not None and hasattr(nested_ks, "get_strategy_persona_bindings"):
                return nested_ks.get_strategy_persona_bindings()
        raise AttributeError("Research port operation 'get_strategy_persona_bindings' not implemented")



@dataclass
class ResearchRouterService:
    """Projections and domain application logic for Research router."""

    port_getter: Callable[[], ResearchKnowledgeSourcePort]
    utc_now: UtcNow
    snapshot_meta: SnapshotMeta
    page_slice: PageSlice
    bff_error: Optional[Callable[..., HTTPException]] = None
    dataset_surface_status: Optional[Callable[..., Dict[str, Any]]] = None
    get_capabilities: Optional[Callable[[Any], Optional[List[str]]]] = None
    list_synthesis_conflict_logs_reader: Optional[Callable[..., Any]] = None
    get_synthesis_conflict_log_reader: Optional[Callable[[str], Any]] = None
    build_knowledge_workbench: Optional[Callable[[], Any]] = None
    cross_entity_search_fn: Optional[Callable[..., Any]] = None
    persona_reader: Optional[Callable[[Optional[str]], Optional[Dict[str, Any]]]] = None
    persona_directory_snapshot: Optional[Callable[..., Any]] = None
    failed_chair_review_reader: Optional[Callable[[str, List[Dict[str, Any]]], Dict[str, Any]]] = None
    _experiment_idempotency: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def _port(self) -> ResearchKnowledgeSourcePort:
        port = self.port_getter() if callable(getattr(self, "port_getter", None)) else getattr(self, "port_getter", None)
        if port is None:
            return None  # type: ignore[return-value]
        ks = getattr(port, "research_knowledge_source", None)
        if ks is not None and ks is not port:
            return ResearchPortWiring(read_surface=port, knowledge_source=ks)
        return port

    @contextmanager
    def _map_port_errors(self, operation: str = "operation"):
        try:
            yield
        except (HTTPException, ResearchNotFoundError, ResearchValidationError, TypeError):
            raise
        except ResearchCommandError as exc:
            self._raise_error(exc.status_code, ErrorCode.FORBIDDEN if exc.status_code == 403 else
                              ErrorCode.RESOURCE_NOT_FOUND if exc.status_code == 404 else
                              ErrorCode.OPERATION_NOT_ALLOWED if exc.status_code == 409 else
                              ErrorCode.DEPENDENCY_UNAVAILABLE if exc.status_code >= 500 else
                              ErrorCode.VALIDATION_FAILED, "Research owner rejected request", str(exc))
        except ResearchWriteOwnerUnavailableError as exc:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research experiment write owner unavailable",
                str(exc),
            )
        except AttributeError as exc:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                f"Research store port missing {operation}",
                f"Port does not implement {operation}: {exc}",
            )
        except Exception as exc:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                f"Research port {operation} failed",
                str(exc),
            )

    def _get_dataset_source(self, dataset: str) -> str:
        raw_port = self.port_getter() if callable(getattr(self, "port_getter", None)) else None
        if raw_port is not None:
            fn = getattr(raw_port, "dataset_source", None)
            if callable(fn):
                try:
                    src = fn(dataset)
                    if src and src != "missing":
                        return src
                except (AttributeError, NotImplementedError):
                    pass
        port = self._port()
        fn = getattr(port, "dataset_source", None)
        if callable(fn):
            try:
                src = fn(dataset)
                if src:
                    return src
            except (AttributeError, NotImplementedError):
                pass
        return "missing"

    def _get_persona(self, persona_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not persona_id:
            return None
        if self.persona_reader is not None:
            try:
                res = self.persona_reader(persona_id)
                if res is not None:
                    return res
            except Exception:
                pass
        raw_port = self.port_getter() if callable(getattr(self, "port_getter", None)) else None
        if raw_port is not None:
            reader = getattr(raw_port, "get_persona", None)
            if callable(reader):
                try:
                    res = reader(persona_id)
                    if res is not None:
                        return res
                except Exception:
                    pass
            pcr = getattr(raw_port, "persona_capital_runtime", None)
            if pcr is not None:
                reader = getattr(pcr, "get_persona", None)
                if callable(reader):
                    try:
                        res = reader(persona_id)
                        if res is not None:
                            return res
                    except Exception:
                        pass
        port = self._port()
        reader = getattr(port, "get_persona", None)
        if callable(reader):
            try:
                res = reader(persona_id)
                if res is not None:
                    return res
            except Exception:
                pass
        return None

    def dataset_surface(self, dataset: str, *, snapshot_at: str, has_data: bool) -> Dict[str, Any]:
        return self._surface(dataset, snapshot_at=snapshot_at, has_data=has_data)

    def _raise_error(self, status_code: int, error_code: Any, message: str, reason: str, **kwargs: Any) -> None:
        surfaces = kwargs.pop("surfaces", None)
        if self.bff_error is not None:
            err = self.bff_error(status_code, error_code, message, reason, **kwargs)
            if surfaces is not None and isinstance(getattr(err, "detail", None), dict):
                err.detail["surfaces"] = surfaces
            raise err
        exc = HTTPException(status_code=status_code, detail=reason)
        if surfaces is not None:
            exc.detail = {"message": reason, "surfaces": surfaces}
        raise exc

    def _not_found(self, label: str, entity_id: str) -> None:
        self._raise_error(
            404,
            ErrorCode.RESOURCE_NOT_FOUND,
            f"{label} not found",
            f"{label} {entity_id} does not exist",
        )

    def _bad_request(self, message: str, reason: str, field: str) -> None:
        self._raise_error(
            400,
            ErrorCode.VALIDATION_FAILED,
            message,
            reason,
            precondition_failed=field,
        )

    def _knowledge_surface_state(
        self,
        dataset: str,
        *,
        snapshot_at: str,
        has_data: bool,
        missing_message: Optional[str] = None,
    ) -> str:
        source = self._get_dataset_source(dataset)
        raw_port = self.port_getter() if callable(getattr(self, "port_getter", None)) else None
        surface_fn = (
            self.dataset_surface_status
            or getattr(raw_port, "dataset_surface_status", None)
            or getattr(self._port(), "dataset_surface_status", None)
        )
        if surface_fn is not None:
            surface = surface_fn(
                dataset,
                snapshot_at=snapshot_at,
                source=source,
                has_data=has_data,
                missing_message=missing_message,
            )
            if isinstance(surface, str):
                return surface
            status = str((surface or {}).get("status") or "")
            if status == "unavailable":
                return "unavailable"
            if status == "degraded" or (surface or {}).get("source") == "local_snapshot":
                return "degraded"
            return "ok"
        if source == "missing" or not has_data:
            return "unavailable"
        return "ok"

    def _evidence_read_surface_state(self, read: Any, *, snapshot_at: str) -> str:
        """Surface state decided by the read that produced the rows, with no
        extra dataset_source probe against the owner."""
        if not getattr(read, "available", False):
            return "unavailable"
        raw_port = self.port_getter() if callable(getattr(self, "port_getter", None)) else None
        surface_fn = (
            self.dataset_surface_status
            or getattr(raw_port, "dataset_surface_status", None)
            or getattr(self._port(), "dataset_surface_status", None)
        )
        if surface_fn is None:
            return "ok"
        surface = surface_fn(
            "evidence_refs",
            snapshot_at=snapshot_at,
            source=getattr(read, "source", "service_client"),
            has_data=True,
            missing_message=None,
        )
        if isinstance(surface, str):
            return surface
        status = str((surface or {}).get("status") or "")
        if status == "unavailable":
            return "unavailable"
        if status == "degraded" or (surface or {}).get("source") == "local_snapshot":
            return "degraded"
        return "ok"

    def _get_capabilities_for(self, identity: Any) -> Optional[List[str]]:
        if self.get_capabilities is not None:
            try:
                res = self.get_capabilities(identity)
                if res is not None:
                    return res
            except Exception:
                pass
        try:
            from services.control_plane.bff.auth.policy import capabilities_for_identity
            return capabilities_for_identity(identity)
        except Exception:
            pass
        if identity is not None:
            caps = getattr(identity, "capabilities", None)
            if isinstance(caps, list):
                return caps
        return None

    def _surface(self, dataset: str, *, snapshot_at: str, has_data: bool) -> Dict[str, Any]:
        source = self._get_dataset_source(dataset)
        raw_port = self.port_getter() if callable(getattr(self, "port_getter", None)) else None
        surface_fn = (
            self.dataset_surface_status
            or getattr(raw_port, "dataset_surface_status", None)
            or getattr(self._port(), "dataset_surface_status", None)
        )
        if callable(surface_fn):
            try:
                res = surface_fn(
                    dataset,
                    snapshot_at=snapshot_at,
                    source=source,
                    has_data=has_data,
                    utc_now=self.utc_now,
                )
            except TypeError:
                res = surface_fn(
                    dataset,
                    snapshot_at=snapshot_at,
                    source=source,
                    has_data=has_data,
                )
            if isinstance(res, dict):
                return dict(res)
            if isinstance(res, str):
                return {"status": res, "source": source}
        if source in {"missing", "unavailable"} or not has_data:
            return {
                "status": "unavailable",
                "source": source,
                "message": f"{dataset} has no readable source records.",
            }
        return {"status": "ok", "source": source}

    @staticmethod
    def _validate_optional(value: Optional[str], *, allowed: frozenset[str], field: str) -> Optional[str]:
        if value in (None, ""):
            return None
        normalized = str(value).strip().lower()
        if normalized not in allowed:
            raise ResearchValidationError(
                f"{field} must be one of {sorted(allowed)}", field=field
            )
        return normalized

    @staticmethod
    def _validate_statuses(status_csv: Optional[str]) -> Optional[List[str]]:
        if status_csv in (None, ""):
            return None
        statuses = [str(value).strip().lower() for value in str(status_csv).split(",") if str(value).strip()]
        if not statuses:
            return None
        invalid = [value for value in statuses if value not in _ANALYSIS_STATUSES]
        if invalid:
            raise ResearchValidationError(
                f"status must contain only values from {sorted(_ANALYSIS_STATUSES)}",
                field="status",
            )
        return statuses

    # --- Analyses use cases ---
    def list_analyses(
        self,
        *,
        ticket_id: Optional[str] = None,
        experiment_id: Optional[str] = None,
        status: Optional[str] = None,
        date_range: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        detail_path: str = "/api/v1/research/analyses",
    ) -> Dict[str, Any]:
        statuses = self._validate_statuses(status)
        normalized_date_range = self._validate_optional(
            date_range, allowed=_DATE_RANGES, field="date_range"
        )
        snapshot_at = self.utc_now()
        port = self._port()
        records = list(
            port.list_research_analyses(
                ticket_id=ticket_id,
                experiment_id=experiment_id,
                statuses=statuses,
                date_range=normalized_date_range,
            )
            or []
        )
        surface = self._surface(
            "research_analyses", snapshot_at=snapshot_at, has_data=bool(records)
        )
        if surface.get("status") == "unavailable":
            page_items: List[Dict[str, Any]] = []
            next_page_token = None
            total = 0
        else:
            total = len(records)
            page_items, next_page_token = self.page_slice(records, page_token, page_size)
        items = [self._analysis_summary_with_links(item, detail_path=detail_path) for item in page_items]
        meta = self.snapshot_meta(snapshot_at)
        meta["surfaces"] = {"analysis_results": surface}
        return {
            "data": items,
            "page_info": {"next_page_token": next_page_token, "total": total},
            "meta": meta,
        }

    def get_analysis(
        self,
        analysis_id: str,
        *,
        detail_path: str = "/api/v1/research/analyses",
    ) -> Dict[str, Any]:
        clean_id = str(analysis_id or "").strip()
        port = self._port()
        with self._map_port_errors("get_research_analysis"):
            record = port.get_research_analysis(clean_id)
        if not record:
            raise ResearchNotFoundError("Research analysis", clean_id)
        snapshot_at = self.utc_now()
        payload = dict(record)
        ticket_ref = str(payload.get("ticket_id") or "")
        experiment_ref = payload.get("experiment_id")
        payload["links"] = {
            "self": f"{detail_path}/{clean_id}",
            "workbench_detail": f"/research/analyze/{clean_id}",
            "linked_ticket_detail": f"/research/tickets/{ticket_ref}",
            "linked_experiment_detail": (
                f"/research/experiments/{experiment_ref}" if experiment_ref else None
            ),
        }
        meta = self.snapshot_meta(snapshot_at)
        meta["surfaces"] = {
            "analysis_results": self._surface(
                "research_analyses", snapshot_at=snapshot_at, has_data=True
            )
        }
        payload["meta"] = meta
        return payload

    @staticmethod
    def _analysis_summary_with_links(
        item: Dict[str, Any], *, detail_path: str
    ) -> Dict[str, Any]:
        payload = dict(item)
        analysis_id = str(payload.get("analysis_id") or "")
        ticket_ref = str(payload.get("ticket_id") or "")
        payload["links"] = {
            "self": f"{detail_path}/{analysis_id}",
            "workbench_detail": f"/research/analyze/{analysis_id}",
            "linked_ticket_detail": f"/research/tickets/{ticket_ref}",
        }
        return payload

    # --- Artifacts use cases ---
    def list_artifacts(
        self,
        *,
        artifact_type: Optional[str] = None,
        status: Optional[str] = None,
        tags: Optional[str] = None,
        author: Optional[str] = None,
        date_range: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        normalized_status = self._validate_optional(
            status, allowed=_ARTIFACT_STATUSES, field="status"
        )
        normalized_date_range = self._validate_optional(
            date_range, allowed=_DATE_RANGES, field="date_range"
        )
        tag_values = [value.strip() for value in str(tags or "").split(",") if value.strip()] or None
        snapshot_at = self.utc_now()
        port = self._port()
        with self._map_port_errors("list_research_artifacts"):
            records = list(
                port.list_research_artifacts(
                    artifact_type=artifact_type,
                    status=normalized_status,
                    tags=tag_values,
                    author=author,
                    date_range=normalized_date_range,
                )
                or []
            )
        # An owner-backed read that succeeded and returned nothing is a genuine empty collection.
        surface = self._surface(
            "research_artifacts",
            snapshot_at=snapshot_at,
            has_data=bool(records) or self._get_dataset_source("research_artifacts") == "service_client",
        )
        if surface.get("status") == "unavailable":
            page_items: List[Dict[str, Any]] = []
            next_page_token = None
            total = 0
        else:
            total = len(records)
            page_items, next_page_token = self.page_slice(records, page_token, page_size)
        meta = self.snapshot_meta(snapshot_at)
        meta["surfaces"] = {"artifact_list": surface}
        return {
            "artifacts": [dict(item) for item in page_items],
            "next_page_token": next_page_token,
            "total_count": total,
            "meta": meta,
        }

    def get_artifact(self, artifact_id: str) -> Dict[str, Any]:
        clean_id = str(artifact_id or "").strip()
        port = self._port()
        with self._map_port_errors("get_research_artifact"):
            record = port.get_research_artifact(clean_id)
        if not record:
            raise ResearchNotFoundError("Research artifact", clean_id)
        snapshot_at = self.utc_now()
        payload = dict(record)
        meta = self.snapshot_meta(snapshot_at)
        meta["surfaces"] = {
            "artifact_detail": self._surface(
                "research_artifacts", snapshot_at=snapshot_at, has_data=True
            )
        }
        payload["meta"] = meta
        return payload

    def _list_artifact_catalog_paged(
        self, port: Any, snapshot_at: str, page_token: Optional[str], page_size: int,
    ) -> Optional[Dict[str, Any]]:
        """Cross-owner merge of one bounded page per owner; ``None`` when the port has no owner page reads.

        Each owner serves its own ``(created_at, id)`` descending order and keyset token. The merged page is the
        top ``page_size`` of both owner heads under the BFF's ordering, and each owner's next token is anchored on
        the last row of that owner actually served, so a page boundary never skips or repeats a row. A merge token
        (``m1:``) carries both owner anchors; a token that is not one falls back to the legacy full merge.
        """
        cursor = _decode_catalog_cursor(page_token)
        if cursor is None and str(page_token or "").strip():
            return None
        cursor = cursor or {}
        owners = ("registry", "research")
        reads: Dict[str, ArtifactOwnerReadResult] = {}
        for name in owners:
            state = cursor.get(name) or {}
            if state.get("done"):
                reads[name] = ArtifactOwnerPageResult([], "ok", "typed_store", total=state.get("total"))
                continue
            try:
                if name == "registry":
                    reads[name] = port.read_registry_strategy_artifacts_page(
                        page_size=page_size, page_token=state.get("token")
                    )
                else:
                    reads[name] = port.read_research_artifact_catalog_page(
                        page_size=page_size, page_token=state.get("token")
                    )
            except NotImplementedError:
                return None
            except AttributeError:
                return None
            except Exception as exc:
                reads[name] = ArtifactOwnerPageResult([], "failed", "unavailable", str(exc))
        reg_read, res_read = reads["registry"], reads["research"]

        def _order(tagged: Tuple[str, Dict[str, Any]]):
            row = tagged[1]
            return (_naive_utc(_parse_rfc3339(row.get("updatedAt"))), str(row.get("id") or ""))

        tagged = [("registry", r) for r in reg_read.items or []] + [("research", r) for r in res_read.items or []]
        tagged.sort(key=_order, reverse=True)
        served = tagged[:page_size]
        page_items = [row for _, row in served]

        next_cursor: Dict[str, Dict[str, Any]] = {}
        any_more = False
        for name, read in reads.items():
            prior = cursor.get(name) or {}
            mine = [row for tag, row in served if tag == name]
            fetched = list(read.items or [])
            if read.status != "ok":
                next_cursor[name] = dict(prior)
                continue
            total = getattr(read, "total", None)
            if total is None:
                total = prior.get("total")
            if mine:
                token = encode_artifact_owner_token(artifact_catalog_key(mine[-1]))
            else:
                token = prior.get("token")
            done = len(mine) == len(fetched) and not getattr(read, "next_page_token", None)
            next_cursor[name] = {"token": token, "done": done, "total": total}
            any_more = any_more or not done
        failed_sources = [n for n, r in reads.items() if r.status == "failed"]
        ok_sources = [n for n, r in reads.items() if r.status == "ok"]
        meta = self.snapshot_meta(snapshot_at)
        next_page_token = _encode_catalog_cursor(next_cursor) if any_more and page_items else None
        if failed_sources and ok_sources:
            surface: Dict[str, Any] = {
                "status": "degraded",
                "source": ok_sources[0],
                "failed_source": failed_sources[0],
                "failed_sources": list(failed_sources),
                "degraded_sources": list(failed_sources),
                "message": (
                    f"Artifact catalog is degraded because {', '.join(failed_sources)} owner read failed."
                ),
            }
            page_info: Dict[str, Any] = {"next_page_token": next_page_token, "total": None, "total_complete": False}
            meta["total_complete"] = False
        elif not ok_sources:
            page_items, next_page_token = [], None
            surface = {
                "status": "unavailable",
                "source": "unavailable" if failed_sources else "missing",
                "failed_sources": list(failed_sources),
                "message": "Artifact catalog owners are unavailable.",
            }
            page_info = {"next_page_token": None, "total": None if failed_sources else 0}
        else:
            totals = [next_cursor[n].get("total") for n in ok_sources]
            surface = {
                "status": "ok",
                "source": (
                    "service_client"
                    if "service_client" in (reg_read.source, res_read.source)
                    else "typed_store"
                ),
            }
            page_info = {
                "next_page_token": next_page_token,
                "total": sum(totals) if all(isinstance(t, int) for t in totals) else None,
            }
        meta["surfaces"] = {"artifact_list": surface}
        return {
            "data": [dict(item) for item in page_items],
            "items": [dict(item) for item in page_items],
            "page_info": page_info,
            "meta": meta,
        }

    def list_artifact_catalog(
        self,
        *,
        page_token: Optional[str] = None,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        snapshot_at = self.utc_now()
        port = self._port()
        if not str(page_token or "").strip() or str(page_token).startswith(_CATALOG_CURSOR_PREFIX):
            paged = self._list_artifact_catalog_paged(port, snapshot_at, page_token, page_size)
            if paged is not None:
                return paged
        if hasattr(port, "read_registry_strategy_artifacts"):
            try:
                reg_read = port.read_registry_strategy_artifacts()
            except Exception as exc:
                reg_read = ArtifactOwnerReadResult([], "failed", "unavailable", str(exc))
        else:
            reg_read = ArtifactOwnerReadResult([], "unconfigured", "missing")

        if hasattr(port, "read_research_artifact_catalog_rows"):
            try:
                res_read = port.read_research_artifact_catalog_rows()
            except Exception as exc:
                res_read = ArtifactOwnerReadResult([], "failed", "unavailable", str(exc))
        else:
            try:
                raw_res = list(port.list_research_artifacts() or [])
                src = self._get_dataset_source("research_artifacts")
                if src in ("missing", "unavailable") and not raw_res:
                    res_read = ArtifactOwnerReadResult(
                        [],
                        "failed" if src == "unavailable" else "unconfigured",
                        src,
                    )
                else:
                    res_read = ArtifactOwnerReadResult(
                        [normalize_research_catalog_row(r) for r in raw_res if isinstance(r, dict)],
                        "ok",
                        src if src not in ("missing", "unavailable") else "typed_store",
                    )
            except Exception as exc:
                res_read = ArtifactOwnerReadResult([], "failed", "unavailable", str(exc))

        merged: List[Dict[str, Any]] = list(reg_read.items or []) + list(res_read.items or [])
        merged.sort(
            key=lambda row: (
                _naive_utc(_parse_rfc3339(row.get("updatedAt"))),
                str(row.get("id") or ""),
            ),
            reverse=True,
        )

        failed_sources: List[str] = []
        if reg_read.status == "failed":
            failed_sources.append("registry")
        if res_read.status == "failed":
            failed_sources.append("research")

        ok_sources: List[str] = []
        if reg_read.status == "ok":
            ok_sources.append("registry")
        if res_read.status == "ok":
            ok_sources.append("research")

        meta = self.snapshot_meta(snapshot_at)
        if failed_sources and ok_sources:
            page_items, next_page_token = self.page_slice(merged, page_token, page_size)
            surface: Dict[str, Any] = {
                "status": "degraded",
                "source": ok_sources[0],
                "failed_source": failed_sources[0],
                "failed_sources": list(failed_sources),
                "degraded_sources": list(failed_sources),
                "message": (
                    f"Artifact catalog is degraded because {', '.join(failed_sources)} owner read failed."
                ),
            }
            page_info: Dict[str, Any] = {
                "next_page_token": next_page_token,
                "total": None,
                "total_complete": False,
            }
            meta["total_complete"] = False
        elif not ok_sources:
            page_items, next_page_token = [], None
            surface = {
                "status": "unavailable",
                "source": "unavailable" if failed_sources else "missing",
                "failed_sources": list(failed_sources),
                "message": "Artifact catalog owners are unavailable.",
            }
            page_info = {
                "next_page_token": None,
                "total": None if failed_sources else 0,
            }
        else:
            page_items, next_page_token = self.page_slice(merged, page_token, page_size)
            surface = {
                "status": "ok",
                "source": (
                    "service_client"
                    if "service_client" in (reg_read.source, res_read.source)
                    else "typed_store"
                ),
            }
            page_info = {
                "next_page_token": next_page_token,
                "total": len(merged),
            }

        meta["surfaces"] = {"artifact_list": surface}
        return {
            "data": [dict(item) for item in page_items],
            "items": [dict(item) for item in page_items],
            "page_info": page_info,
            "meta": meta,
        }

    def get_artifact_catalog_detail(self, artifact_id: str) -> Dict[str, Any]:
        clean_id = str(artifact_id or "").strip()
        if not clean_id:
            raise ResearchNotFoundError("Artifact", clean_id)
        snapshot_at = self.utc_now()
        port = self._port()

        reg_detail: Optional[Dict[str, Any]] = None
        if hasattr(port, "read_registry_strategy_artifact_detail"):
            try:
                reg_detail, _ = port.read_registry_strategy_artifact_detail(clean_id)
            except Exception:
                reg_detail = None
        if reg_detail is not None:
            meta = self.snapshot_meta(snapshot_at)
            meta["surfaces"] = {
                "artifact_detail": {
                    "status": "ok",
                    "source": "service_client",
                }
            }
            return {"data": dict(reg_detail), "meta": meta}

        try:
            with self._map_port_errors("get_research_artifact"):
                res_record = port.get_research_artifact(clean_id)
        except Exception:
            res_record = None
        if not res_record:
            raise ResearchNotFoundError("Artifact", clean_id)

        catalog_fields = normalize_research_catalog_row(res_record)
        payload = dict(res_record)
        for k, v in catalog_fields.items():
            if k not in payload or payload.get(k) is None or (k == "state" and payload.get("status") == ""):
                payload[k] = v
        if payload.get("source_kind") == "research_run_output" or payload.get("saved_output"):
            payload["version"] = None
            payload["state"] = None
            payload["risk"] = None

        meta = self.snapshot_meta(snapshot_at)
        meta["surfaces"] = {
            "artifact_detail": self._surface(
                "research_artifacts", snapshot_at=snapshot_at, has_data=True
            )
        }
        return {"data": payload, "meta": meta}

    def compare_artifacts(self, artifact_ids: str) -> Dict[str, Any]:
        requested_ids = [value.strip() for value in str(artifact_ids or "").split(",") if value.strip()]
        if not 2 <= len(requested_ids) <= 4:
            raise ResearchValidationError(
                "artifact_ids must include between 2 and 4 artifact ids",
                field="artifact_ids",
                status_code=400,
            )
        port = self._port()
        artifacts = []
        for artifact_id in requested_ids:
            with self._map_port_errors("get_research_artifact"):
                artifact = port.get_research_artifact(artifact_id)
            if not artifact:
                raise ResearchNotFoundError("Research artifact", artifact_id)
            artifacts.append(artifact)
        non_comparable = [
            {
                "artifact_id": artifact.get("artifact_id"),
                "status": artifact.get("status"),
                "reason": "Only sealed and superseded artifacts may be compared.",
            }
            for artifact in artifacts
            if not (artifact.get("allowedActions") or {}).get("canCompare")
        ]
        if non_comparable:
            raise ResearchValidationError(
                "One or more artifacts cannot be compared",
                field="artifact_status",
                error_code="OPERATION_NOT_ALLOWED",
                details={"non_comparable_artifacts": non_comparable},
            )
        snapshot_at = self.utc_now()
        with self._map_port_errors("compare_research_artifacts"):
            payload = dict(port.compare_research_artifacts(requested_ids) or {})
        meta = self.snapshot_meta(snapshot_at)
        meta["computed_at"] = snapshot_at
        meta["surfaces"] = {
            "artifact_compare": self._surface(
                "research_artifacts", snapshot_at=snapshot_at, has_data=True
            )
        }
        payload["meta"] = meta
        return payload

    # --- KW-01 / Overview ---
    def get_knowledge_workbench_overview(self, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        if self.build_knowledge_workbench is not None:
            res = self.build_knowledge_workbench()
            return res() if callable(res) else res
        snap = snapshot_at or self.utc_now()
        modules = [
            {
                "module_id": "KW-01",
                "label": "Institutional Memory",
                "status": "ready",
                "wave_order": 1,
                "summary": "List and detail routes are live. Browse projection, lifecycle state machine, and identity contract published via KW-01-FOUNDATION-001.",
                "missing_contracts": [],
                "next_gate": "BFF routes are implemented; Lovable may proceed with production UI using example payloads.",
                "upstream_dependencies": [],
            },
            {
                "module_id": "KW-02",
                "label": "Research Notes",
                "status": "ready",
                "wave_order": 2,
                "summary": "Research Notes create/list/detail routes are live. Ownership, attachment taxonomy, and referential integrity rules are implemented in the current BFF.",
                "missing_contracts": [],
                "next_gate": "Activate the Lovable UI task against the live KW-02 routes.",
                "upstream_dependencies": ["KW-01"],
            },
            {
                "module_id": "KW-03",
                "label": "Evidence Refs",
                "status": "ready",
                "wave_order": 3,
                "summary": "Evidence Refs list/detail routes are live. Link taxonomy, credibility metadata, and resolved-link projection are implemented in the current BFF.",
                "missing_contracts": [],
                "next_gate": "Activate the Lovable UI task against the live KW-03 routes and preserve backend-owned resolved-link semantics.",
                "upstream_dependencies": ["KW-01", "KW-02"],
            },
            {
                "module_id": "KW-04",
                "label": "Insight Cards",
                "status": "ready",
                "wave_order": 4,
                "summary": "Insight Cards list/detail routes are live. Aggregation/detail projection and backend-owned filter taxonomy are implemented in the current BFF.",
                "missing_contracts": [],
                "next_gate": "Activate the Lovable UI task against the live KW-04 routes without client-side filter synthesis; the frontend handoff bundle is published.",
                "upstream_dependencies": ["KW-01", "KW-03"],
            },
            {
                "module_id": "KW-05",
                "label": "Strategy Spec",
                "status": "ready",
                "wave_order": 5,
                "summary": "Strategy Spec browse/detail/version-history/compare routes are live. Version identity, ancestry, lifecycle, and compare semantics are implemented per the ratified contract.",
                "missing_contracts": [],
                "live_routes": [
                    "GET /api/v1/knowledge/strategy-specs",
                    "GET /api/v1/knowledge/strategy-specs/{strategy_id}",
                    "GET /api/v1/knowledge/strategy-specs/{strategy_id}/versions",
                    "GET /api/v1/knowledge/strategy-specs/{strategy_id}/compare",
                ],
                "next_gate": "Activate the Lovable UI task against the live KW-05 routes using backend-owned version identity, ancestry, and compare semantics.",
                "upstream_dependencies": ["KW-01", "KW-03"],
            },
        ]
        return {
            "workbench_id": "knowledge-workbench",
            "label": "Knowledge Workbench",
            "route_href": "/knowledge",
            "overall_status": "overview_ready",
            "headline": "KW-01 to KW-05 are route-live",
            "summary": (
                "This overview is a truthful landing surface for the Knowledge Workbench. "
                "All five Knowledge Workbench modules are route-live in the current BFF."
            ),
            "packet_family": {
                "family_id": "KW-006",
                "path": "docs/pantheon-handoffs/KW-006-knowledge-workbench/PACKET_FAMILY.md",
                "lovable_readiness": "overview_ready",
                "note": "KW-01 to KW-05 are route-live in the current BFF. KW-02 to KW-05 now carry published frontend handoff packets; remaining work is front-owned UI activation plus KW-01 hardening follow-up.",
            },
            "module_counts": {
                "total": len(modules),
                "ready": sum(1 for m in modules if m.get("status") == "ready"),
                "not_ready": sum(1 for m in modules if m.get("status") != "ready"),
            },
            "modules": modules,
            "support_refs": [
                {
                    "ref_id": "memory-design-note",
                    "label": "Memory Layer Design Note",
                    "ref_type": "document",
                    "value": "services/memory/MEMORY_LAYER_DESIGN_NOTE.md",
                    "note": "Canonical Memory Plane split and retrieval-facade rules.",
                },
                {
                    "ref_id": "institutional-memory-schema",
                    "label": "InstitutionalMemoryEntry schema",
                    "ref_type": "document",
                    "value": "services/memory/institutional_memory_entry.schema.json",
                    "note": "Canonical shared-memory object shape; not a workbench browse contract.",
                },
                {
                    "ref_id": "strategy-spec-schema",
                    "label": "StrategySpec schema",
                    "ref_type": "document",
                    "value": "services/control-plane/specs/strategy_spec.schema.json",
                    "note": "Canonical StrategySpec object schema; version browsing, ancestry, lifecycle, and compare semantics are now ratified in docs/bff/KW-05-strategy-spec.md.",
                },
                {
                    "ref_id": "memory-retrieval-facade",
                    "label": "Memory retrieval facade",
                    "ref_type": "endpoint",
                    "value": "/memory/retrieve",
                    "note": "Session-facing retrieval API; not a substitute for workbench list/detail surfaces.",
                },
            ],
            "next_steps": [
                "Activate the Lovable UI task against the live KW-02 Research Notes routes.",
                "Activate the Lovable UI task against the live KW-03 Evidence Refs routes.",
                "Activate the Lovable UI task against the live KW-04 Insight Cards routes; the frontend handoff bundle is already published.",
                "Activate the Lovable UI task against the live KW-05 Strategy Spec routes using backend-owned version identity, ancestry, and compare semantics.",
                "Keep the Knowledge Workbench payload-owned; do not synthesize registry joins from raw schemas in the browser.",
                "Use this overview to track the remaining workbench order without downgrading live routes back to pending-BFF text.",
            ],
            "meta": {
                **self.snapshot_meta(snap),
                "surfaces": {
                    "overview": {"status": "ok", "source": "bff_static"},
                    "packet_family": {"status": "ok", "source": "canonical"},
                },
            },
        }

    # --- KW-02: Research Notes helpers and use cases ---
    def _kw02_validate_string_list(self, value: Any, field: str) -> List[str]:
        if value in (None, ""):
            return []
        if not isinstance(value, list):
            self._bad_request(f"Invalid {field}", f"{field} must be an array of strings", field)
        normalized: List[str] = []
        for item in value:
            text = str(item or "").strip()
            if not text:
                self._bad_request(f"Invalid {field} entry", f"{field} entries must be non-empty strings", field)
            normalized.append(text)
        return normalized

    def _kw02_validate_attachment_type(self, value: Any) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in _KW02_ATTACHMENT_TYPES:
            self._bad_request("Invalid attachment_type", f"attachment_type must be one of {sorted(_KW02_ATTACHMENT_TYPES)}", "attachment_type")
        return normalized

    def _kw02_validate_attachment_ref(self, attachment_type: str, value: Any) -> Optional[str]:
        if attachment_type == "free_standing":
            if value not in (None, ""):
                self._bad_request("Invalid attachment_ref", "attachment_ref must be null when attachment_type is free_standing", "attachment_ref")
            return None
        ref = str(value or "").strip()
        if not ref:
            self._bad_request("Missing attachment_ref", "attachment_ref is required unless attachment_type is free_standing", "attachment_ref")
        pattern = _KW02_ATTACHMENT_ID_PATTERNS.get(attachment_type)
        if pattern is not None and not pattern.match(ref):
            self._bad_request("Invalid attachment_ref", f"attachment_ref does not match the identity format for {attachment_type}", "attachment_ref")
        return ref

    def _kw02_validate_memory_anchors(self, anchor_ids: List[str]) -> List[str]:
        validated: List[str] = []
        port = self._port()
        for entry_id in anchor_ids:
            if not _KW02_MEMORY_ANCHOR_PATTERN.match(entry_id):
                self._bad_request("Invalid linked_memory_anchors entry", "linked_memory_anchors items must use the mem-{UUID} format", "linked_memory_anchors")
            with self._map_port_errors("get_institutional_memory_entry"):
                entry = port.get_institutional_memory_entry(entry_id)
            if entry is None:
                self._bad_request("Unknown linked_memory_anchors entry", f"linked_memory_anchors entry {entry_id} does not resolve to a known institutional memory entry", "linked_memory_anchors")
            validated.append(entry_id)
        return validated

    def _kw02_attachment_exists(self, attachment_type: str, attachment_ref: Optional[str]) -> bool:
        if attachment_type == "free_standing":
            return True
        port = self._port()
        if attachment_type == "research_ticket":
            with self._map_port_errors("get_research_ticket"):
                return port.get_research_ticket(attachment_ref) is not None
        if attachment_type == "persona":
            return self._get_persona(attachment_ref) is not None
        if attachment_type == "strategy_spec":
            with self._map_port_errors("get_strategy_spec"):
                return port.get_strategy_spec(attachment_ref) is not None
        return False

    def _kw02_operator_display_name(self, operator_id: str) -> str:
        if operator_id == "op-001":
            return "Alice Chen"
        token = str(operator_id or "").strip()
        if not token:
            return "Operator"
        if token.startswith("op-"):
            return f"Operator {token}"
        return " ".join(part.capitalize() for part in re.split(r"[-_]+", token) if part)

    @staticmethod
    def _kw02_strip_markdown(text: str) -> str:
        plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        plain = re.sub(r"[`*_>#]", " ", plain)
        return re.sub(r"\s+", " ", plain).strip()

    def _kw02_resolve_attachment_target(
        self,
        attachment_type: str,
        attachment_ref: Optional[str],
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        if attachment_type == "free_standing":
            return True, None, None
        port = self._port()
        if attachment_type == "research_ticket":
            with self._map_port_errors("get_research_ticket"):
                ticket = port.get_research_ticket(attachment_ref)
            if not ticket:
                return False, None, None
            return True, ticket.get("title"), f"/research/tickets/{attachment_ref}"
        if attachment_type == "persona":
            persona = self._get_persona(attachment_ref)
            if not persona:
                return False, None, None
            return True, persona.get("name"), f"/personas/{attachment_ref}"
        with self._map_port_errors("get_strategy_spec"):
            strategy_spec = port.get_strategy_spec(attachment_ref)
        if not strategy_spec:
            return False, None, None
        label = strategy_spec.get("title") or strategy_spec.get("name") or attachment_ref
        return True, label, f"/knowledge/strategy-specs/{attachment_ref}"

    def _kw02_note_list_item(self, note: Dict[str, Any]) -> Dict[str, Any]:
        attachment_type = str(note.get("attachment_type") or "free_standing")
        attachment_ref = note.get("attachment_ref")
        attachment_exists, attachment_label, _ = self._kw02_resolve_attachment_target(
            attachment_type,
            attachment_ref,
        )
        return {
            "note_id": note.get("note_id"),
            "title": note.get("title"),
            "excerpt": self._kw02_strip_markdown(str(note.get("body") or ""))[:280],
            "owner_ref": json.loads(json.dumps(note.get("owner_ref") or {})),
            "attachment": {
                "type": attachment_type,
                "ref": attachment_ref,
                "display_label": attachment_label if attachment_exists else None,
            },
            "tags": list(note.get("tags") or []),
            "created_at": note.get("created_at"),
            "updated_at": note.get("updated_at"),
            "route_href": f"/knowledge/notes/{note.get('note_id')}",
        }

    def _kw02_attachment_payload(
        self,
        note: Dict[str, Any],
        *,
        include_route: bool,
    ) -> Dict[str, Any]:
        attachment_type = str(note.get("attachment_type") or "free_standing")
        attachment_ref = note.get("attachment_ref")
        exists, display_label, route_href = self._kw02_resolve_attachment_target(
            attachment_type,
            attachment_ref,
        )
        payload = {
            "type": attachment_type,
            "ref": attachment_ref,
            "display_label": display_label if exists else None,
        }
        if include_route:
            payload["route_href"] = route_href if exists else None
        return payload

    def _kw02_resolve_evidence_links(
        self,
        ref_ids: List[str],
        *,
        snapshot_at: str,
    ) -> Tuple[List[Dict[str, Any]], str]:
        surface_state = self._knowledge_surface_state("evidence_refs", snapshot_at=snapshot_at, has_data=True)
        items: List[Dict[str, Any]] = []
        for ref_id in ref_ids:
            if surface_state == "unavailable":
                items.append({
                    "ref_id": ref_id,
                    "resolution_state": "unavailable",
                    "display_label": None,
                    "route_href": None,
                })
                continue
            port = self._port()
            with self._map_port_errors("get_evidence_ref"):
                evidence_ref = port.get_evidence_ref(ref_id)
            if evidence_ref:
                items.append({
                    "ref_id": ref_id,
                    "resolution_state": "resolved",
                    "display_label": evidence_ref.get("display_label"),
                    "route_href": evidence_ref.get("route_href") or f"/knowledge/evidence/{ref_id}",
                })
                continue
            items.append({
                "ref_id": ref_id,
                "resolution_state": "unresolved",
                "display_label": None,
                "route_href": None,
            })
        return items, surface_state

    def _kw02_resolve_memory_anchors(
        self,
        entry_ids: List[str],
        *,
        snapshot_at: str,
    ) -> Tuple[List[Dict[str, Any]], str]:
        surface_state = self._knowledge_surface_state("institutional_memory_entries", snapshot_at=snapshot_at, has_data=True)
        items: List[Dict[str, Any]] = []
        missing_entries = False
        port = self._port()
        for entry_id in entry_ids:
            with self._map_port_errors("get_institutional_memory_entry"):
                entry = port.get_institutional_memory_entry(entry_id)
            if not entry:
                missing_entries = True
                continue
            content = entry.get("content") if isinstance(entry.get("content"), dict) else {}
            lifecycle = entry.get("lifecycle") if isinstance(entry.get("lifecycle"), dict) else {}
            items.append({
                "entry_id": entry_id,
                "headline": content.get("headline") or entry.get("headline"),
                "knowledge_type": entry.get("knowledge_type"),
                "lifecycle_status": lifecycle.get("status"),
                "route_href": f"/knowledge/memory/{entry_id}",
            })
        if missing_entries and surface_state == "ok":
            surface_state = "degraded"
        return items, surface_state

    def _research_note_detail_payload(
        self,
        note: Dict[str, Any],
        *,
        snapshot_at: str,
    ) -> Dict[str, Any]:
        evidence_links, evidence_surface = self._kw02_resolve_evidence_links(
            list(note.get("linked_evidence_refs") or []),
            snapshot_at=snapshot_at,
        )
        memory_anchors, memory_surface = self._kw02_resolve_memory_anchors(
            list(note.get("linked_memory_anchors") or []),
            snapshot_at=snapshot_at,
        )
        return {
            "note_id": note.get("note_id"),
            "title": note.get("title"),
            "body": note.get("body"),
            "owner_ref": json.loads(json.dumps(note.get("owner_ref") or {})),
            "attachment": self._kw02_attachment_payload(note, include_route=True),
            "tags": list(note.get("tags") or []),
            "linked_evidence_refs": evidence_links,
            "linked_memory_anchors": memory_anchors,
            "created_at": note.get("created_at"),
            "updated_at": note.get("updated_at"),
            "meta": {
                **self.snapshot_meta(snapshot_at),
                "surfaces": {
                    "research_note_detail": self._knowledge_surface_state("research_notes", snapshot_at=snapshot_at, has_data=True),
                    "evidence_links": evidence_surface,
                    "memory_anchors": memory_surface,
                },
            },
        }

    def create_research_note(
        self,
        body: Dict[str, Any],
        *,
        operator_id: str,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        if "owner_ref" in body:
            self._bad_request(
                "Invalid owner_ref",
                "owner_ref is server-assigned and must not be supplied by the caller",
                "owner_ref",
            )
        snap = snapshot_at or self.utc_now()
        title = body.get("title")
        if title not in (None, ""):
            title = str(title).strip()
            if len(title) > 256:
                self._bad_request("Invalid title", "title must be 256 characters or fewer", "title")
        else:
            title = None
        note_body = body.get("body")
        if note_body is None or not str(note_body).strip():
            self._bad_request("Missing required field: body", "body must be a non-empty string", "body")
        note_body = str(note_body).strip()
        attachment_type = self._kw02_validate_attachment_type(body.get("attachment_type"))
        attachment_ref = self._kw02_validate_attachment_ref(attachment_type, body.get("attachment_ref"))
        tags = self._kw02_validate_string_list(body.get("tags"), "tags")
        linked_evidence_refs = self._kw02_validate_string_list(body.get("linked_evidence_refs"), "linked_evidence_refs")
        linked_memory_anchors = self._kw02_validate_memory_anchors(
            self._kw02_validate_string_list(body.get("linked_memory_anchors"), "linked_memory_anchors")
        )
        if not self._kw02_attachment_exists(attachment_type, attachment_ref):
            self._raise_error(
                422,
                ErrorCode.PRECONDITION_FAILED,
                "Attachment target does not exist",
                f"{attachment_type} target {attachment_ref} could not be resolved",
                precondition_failed="attachment_ref",
            )
        note_id = f"note-{uuid.uuid4()}"
        note = {
            "note_id": note_id,
            "title": title,
            "body": note_body,
            "attachment_type": attachment_type,
            "attachment_ref": attachment_ref,
            "owner_ref": {
                "owner_type": "operator",
                "owner_id": operator_id,
                "display_name": self._kw02_operator_display_name(operator_id),
            },
            "tags": tags,
            "linked_evidence_refs": linked_evidence_refs,
            "linked_memory_anchors": linked_memory_anchors,
            "created_at": snap,
            "updated_at": snap,
        }
        port = self._port()
        with self._map_port_errors("create_research_note"):
            created = port.create_research_note(note)
        if created is None:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research note store unavailable",
                "Research note creation store is unavailable.",
            )
        return {
            "note_id": note_id,
            "created_at": snap,
            "route_href": f"/knowledge/notes/{note_id}",
        }

    def list_research_notes(
        self,
        *,
        attachment_type: Optional[str] = None,
        attachment_ref: Optional[str] = None,
        owner_ref: Optional[str] = None,
        tags: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        val_attachment_type = self._kw02_validate_attachment_type(attachment_type) if attachment_type is not None else None
        if attachment_ref is not None and val_attachment_type is None:
            self._bad_request("Invalid attachment_ref filter", "attachment_ref requires attachment_type to be set", "attachment_ref")
        val_attachment_ref = (
            self._kw02_validate_attachment_ref(val_attachment_type, attachment_ref)
            if val_attachment_type is not None and attachment_ref is not None
            else None
        )
        port = self._port()
        with self._map_port_errors("list_research_notes"):
            notes = list(port.list_research_notes() or [])
        notes_dataset_available = self._get_dataset_source("research_notes") != "missing"
        if owner_ref:
            notes = [note for note in notes if str(((note.get("owner_ref") or {}).get("owner_id")) or "") == owner_ref]
        if val_attachment_type:
            notes = [note for note in notes if str(note.get("attachment_type") or "") == val_attachment_type]
        if val_attachment_type == "free_standing" or val_attachment_ref is not None:
            notes = [note for note in notes if note.get("attachment_ref") == val_attachment_ref]
        if tags:
            req_tags = {v.strip() for v in tags.split(",") if v.strip()}
            notes = [note for note in notes if req_tags.intersection(set(note.get("tags") or []))]
        surface_state = self._knowledge_surface_state("research_notes", snapshot_at=snap, has_data=notes_dataset_available)
        if surface_state == "unavailable":
            page_items, next_token, has_more = [], None, False
        else:
            page_items, next_token = self.page_slice(notes, page_token, page_size)
            has_more = next_token is not None
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"research_note_list": surface_state}
        return {
            "notes": [self._kw02_note_list_item(note) for note in page_items],
            "pagination": {
                "page_size": page_size,
                "next_page_token": next_token,
                "has_more": has_more,
            },
            "meta": meta,
        }

    def get_research_note(self, note_id: str, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        identifier = str(note_id or "").strip()
        port = self._port()
        with self._map_port_errors("get_research_note"):
            record = port.get_research_note(identifier)
        if not record:
            self._not_found("Research record", identifier)
        return self._research_note_detail_payload(record, snapshot_at=snap)

    # --- KW-03: Evidence Refs helpers and use cases ---
    def _validate_choice(self, value: Any, *, field: str, allowed: Set[str] | frozenset[str]) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in allowed:
            self._bad_request(f"Invalid {field}", f"{field} must be one of {sorted(allowed)}", field)
        return normalized

    def _redact_evidence_items(
        self, identity: Any, items: List[Dict[str, Any]], *, capabilities: Any = None
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Capability-redact evidence. Source-ingest market rows carry no
        capability-bearing evidence_type, so (like /bff/management/evidence)
        they are gated as ``artifact``; every other ref keeps the strict,
        unresolved-kind-withheld policy."""
        caps = capabilities if capabilities is not None else self._get_capabilities_for(identity)
        out: List[Optional[Dict[str, Any]]] = [None] * len(items)
        redacted_total = 0
        for default_kind, wanted in (("artifact", True), (None, False)):
            idx = [
                n for n, it in enumerate(items)
                if (isinstance(it, dict) and it.get("evidence_origin") == "source_ingest") is wanted
            ]
            if not idx:
                continue
            processed, count = redact_evidence_refs(
                identity, [items[n] for n in idx], capabilities=caps, default_kind=default_kind
            )
            redacted_total += count
            for n, value in zip(idx, processed):
                out[n] = value
        return [o for o in out], redacted_total

    def _evidence_list_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        summary = {"summary": item["summary"]} if item.get("summary") else {}
        return {
            **summary,
            "ref_id": item.get("ref_id"),
            **({"display_label": item["display_label"]} if item.get("display_label") else {}),
            "source_document": json.loads(json.dumps(item.get("source_document") or {})),
            "link_type": item.get("link_type"),
            "credibility": json.loads(json.dumps(item.get("credibility") or {})),
            "linked_object_summary": json.loads(json.dumps(item.get("linked_object_summary") or {})),
            "resolved_link": json.loads(json.dumps(item.get("resolved_link") or {})),
            "route_href": item.get("route_href"),
        }

    def _evidence_detail_payload(
        self,
        evidence_ref: Dict[str, Any],
        *,
        ref_id: str,
        identity: Any,
        snapshot_at: str,
        surface_state: Optional[str] = None,
    ) -> Dict[str, Any]:
        detail_surface = surface_state or self._knowledge_surface_state(
            "evidence_refs", snapshot_at=snapshot_at, has_data=True
        )
        capabilities = self._get_capabilities_for(identity)
        self_ref = json.loads(json.dumps(evidence_ref))
        self_ref["ref_id"] = ref_id
        [processed_self], _ = self._redact_evidence_items(identity, [self_ref], capabilities=capabilities)
        if isinstance(processed_self, dict) and processed_self.get("redacted"):
            return {
                **processed_self,
                "meta": {
                    **self.snapshot_meta(snapshot_at),
                    "surfaces": {
                        "evidence_ref_detail": detail_surface,
                        "resolved_link": detail_surface,
                        "linked_decisions": detail_surface,
                    },
                    "redacted_evidence_count": 1,
                },
            }

        raw_linked_decisions = json.loads(json.dumps(evidence_ref.get("linked_decisions") or []))
        annotated_decisions: List[Any] = []
        for decision in raw_linked_decisions:
            if not isinstance(decision, dict):
                annotated_decisions.append(decision)
                continue
            kind = _ENTITY_TYPE_EVIDENCE_KIND.get(str(decision.get("entity_type") or "").strip())
            if not kind:
                annotated_decisions.append(decision)
                continue
            annotated = dict(decision)
            annotated["evidence_type"] = kind
            if not annotated.get("ref_id") and not annotated.get("id"):
                annotated["ref_id"] = annotated.get("entity_ref") or ""
            annotated_decisions.append(annotated)
        processed_decisions, redacted_count = redact_evidence_refs(
            identity, annotated_decisions, capabilities=capabilities,
        )
        linked_decisions = [
            processed if isinstance(processed, dict) and processed.get("redacted") else original
            for original, processed in zip(raw_linked_decisions, processed_decisions)
        ]
        return {
            **({"summary": evidence_ref["summary"]} if evidence_ref.get("summary") else {}),
            "ref_id": evidence_ref.get("ref_id"),
            **({"display_label": evidence_ref["display_label"]} if evidence_ref.get("display_label") else {}),
            "source_document": json.loads(json.dumps(evidence_ref.get("source_document") or {})),
            "link_type": evidence_ref.get("link_type"),
            "credibility": json.loads(json.dumps(evidence_ref.get("credibility") or {})),
            "resolved_link": json.loads(json.dumps(evidence_ref.get("resolved_link") or {})),
            "linked_object_summary": json.loads(json.dumps(evidence_ref.get("linked_object_summary") or {})),
            "linked_decisions": linked_decisions,
            "source_note_context": json.loads(json.dumps(evidence_ref.get("source_note_context"))),
            "source_memory_context": json.loads(json.dumps(evidence_ref.get("source_memory_context"))),
            "created_at": evidence_ref.get("created_at"),
            "meta": {
                **self.snapshot_meta(snapshot_at),
                "surfaces": {
                    "evidence_ref_detail": detail_surface,
                    "resolved_link": detail_surface,
                    "linked_decisions": detail_surface,
                },
                "redacted_evidence_count": redacted_count,
            },
        }

    def list_evidence_refs(
        self,
        *,
        identity: Any = None,
        linked_entity_type: Optional[str] = None,
        linked_entity_ref: Optional[str] = None,
        link_type: Optional[str] = None,
        credibility_tier: Optional[str] = None,
        verified_raw: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        val_entity_type = self._validate_choice(linked_entity_type, field="linked_entity_type", allowed=_KW03_LINKED_ENTITY_TYPES) if linked_entity_type is not None else None
        if linked_entity_ref is not None and val_entity_type is None:
            self._bad_request("Invalid linked_entity_ref filter", "linked_entity_ref requires linked_entity_type to be set", "linked_entity_ref")
        val_link_type = self._validate_choice(link_type, field="link_type", allowed=_KW03_LINK_TYPES) if link_type is not None else None
        val_tier = self._validate_choice(credibility_tier, field="credibility_tier", allowed=_KW03_CREDIBILITY_TIERS) if credibility_tier is not None else None
        verified: Optional[bool] = None
        if verified_raw is not None:
            normalized_verified = str(verified_raw).strip().lower()
            if normalized_verified not in {"true", "false"}:
                self._bad_request("Invalid verified", "verified must be a boolean", "verified")
            verified = normalized_verified == "true"
        port = self._port()
        read_refs = getattr(port, "read_evidence_refs", None)
        read_available: Optional[bool] = None
        read_result: Any = None
        with self._map_port_errors("list_evidence_refs"):
            if callable(read_refs):
                read_result = read_refs()
                records = list(read_result.items or [])
                read_available = bool(read_result.available)
            else:
                records = list(port.list_evidence_refs() or [])
        if val_entity_type:
            records = [item for item in records if str(((item.get("linked_object_summary") or {}).get("entity_type")) or "").lower() == val_entity_type]
        if linked_entity_ref is not None:
            records = [item for item in records if str(((item.get("linked_object_summary") or {}).get("entity_ref")) or "") == str(linked_entity_ref)]
        if val_link_type:
            records = [item for item in records if str(item.get("link_type") or "").lower() == val_link_type]
        if val_tier:
            records = [item for item in records if str(((item.get("credibility") or {}).get("tier")) or "").lower() == val_tier]
        if verified is not None:
            records = [item for item in records if bool((item.get("credibility") or {}).get("verified")) is verified]
        if read_available is not None:
            surface_state = self._evidence_read_surface_state(read_result, snapshot_at=snap)
        else:
            surface_state = self._knowledge_surface_state(
                "evidence_refs",
                snapshot_at=snap,
                has_data=getattr(port, "dataset_source", lambda _d: "missing")("evidence_refs") != "missing",
            )
        if surface_state == "unavailable":
            page_items, next_token, has_more = [], None, False
        else:
            page_items, next_token = self.page_slice(records, page_token, page_size)
            has_more = next_token is not None
        processed, redacted_count = self._redact_evidence_items(identity, page_items)
        response_items = [
            item if isinstance(item, dict) and item.get("redacted") else self._evidence_list_item(item)
            for item in processed
        ]
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"evidence_refs_list": surface_state}
        meta["redacted_evidence_count"] = redacted_count
        return {
            "evidence_refs": response_items,
            "pagination": {
                "page_size": page_size,
                "next_page_token": next_token,
                "has_more": has_more,
            },
            "meta": meta,
        }

    def get_evidence_ref(self, ref_id: str, *, identity: Any = None, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        identifier = str(ref_id or "").strip()
        port = self._port()
        read_detail = getattr(port, "read_evidence_ref_detail", None)
        surface_state: Optional[str] = None
        with self._map_port_errors("get_evidence_ref_detail"):
            if callable(read_detail):
                record, read = read_detail(identifier)
                surface_state = self._evidence_read_surface_state(read, snapshot_at=snap)
            else:
                record = port.get_evidence_ref_detail(identifier)
        if surface_state == "unavailable":
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Evidence owner read failed",
                "The evidence owner could not be read; retry later.",
            )
        if not record:
            self._not_found("Research record", identifier)
        return self._evidence_detail_payload(
            record, ref_id=identifier, identity=identity, snapshot_at=snap, surface_state=surface_state
        )

    # --- KW-04: Insight Cards helpers and use cases ---
    def _insight_list_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "insight_id": item.get("insight_id"),
            "summary": item.get("summary"),
            "scope": item.get("scope"),
            "scope_ref": item.get("scope_ref"),
            "status": item.get("status"),
            "superseded_by_id": item.get("superseded_by_id"),
            "confidence": json.loads(json.dumps(item.get("confidence") or {})),
            "tags": list(item.get("tags") or []),
            "evidence_count": item.get("evidence_count"),
            "primary_evidence_count": item.get("primary_evidence_count"),
            "aggregated_at": item.get("aggregated_at") or (item.get("aggregation_provenance") or {}).get("aggregated_at"),
            "route_href": item.get("route_href") or (f"/knowledge/insights/{item.get('insight_id')}" if item.get("insight_id") else None),
        }

    def _insight_filter_metadata(self, cards: List[Dict[str, Any]]) -> Dict[str, Any]:
        tag_counts: Dict[str, int] = {}
        entity_counts: Dict[str, int] = {}
        for card in cards:
            seen_tags: set[str] = set()
            for raw_tag in card.get("tags") or []:
                tag = str(raw_tag or "").strip()
                if tag and tag not in seen_tags:
                    tag_counts[tag] = tag_counts.get(tag, 0) + 1
                    seen_tags.add(tag)
            seen_entities: set[str] = set()
            for source in card.get("linked_sources") or []:
                if not isinstance(source, dict):
                    continue
                entity_type = str(source.get("entity_type") or "").strip()
                if entity_type and entity_type not in seen_entities:
                    entity_counts[entity_type] = entity_counts.get(entity_type, 0) + 1
                    seen_entities.add(entity_type)
        labels = {
            "memory_entry": "Institutional Memory",
            "research_note": "Research Note",
            "evidence_ref": "Evidence Reference",
            "strategy_spec": "Strategy Spec",
            "experiment": "Experiment",
        }
        return {
            "tags": [
                {"value": tag, "display_label": tag.replace("-", " ").title(), "count": count}
                for tag, count in sorted(tag_counts.items(), key=lambda value: (-value[1], value[0]))
            ],
            "linked_entity_types": [
                {
                    "value": entity,
                    "display_label": labels.get(entity, entity.replace("_", " ").title()),
                    "count": count,
                }
                for entity, count in sorted(entity_counts.items(), key=lambda value: (-value[1], value[0]))
            ],
            "recency_options": [
                {"value": value, "display_label": {"7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days", "all": "All time"}[value]}
                for value in ("7d", "30d", "90d", "all")
            ],
            "total_active_count": sum(1 for card in cards if str(card.get("status") or "") == "active"),
        }

    def _within_recency(self, value: Any, recency: str, snapshot_at: str) -> bool:
        if recency == "all":
            return True
        try:
            raw = str(value or "").replace("Z", "+00:00")
            aggregated = datetime.fromisoformat(raw)
            if aggregated.tzinfo is None:
                aggregated = aggregated.replace(tzinfo=timezone.utc)
            snapshot = datetime.fromisoformat(str(snapshot_at).replace("Z", "+00:00"))
            if snapshot.tzinfo is None:
                snapshot = snapshot.replace(tzinfo=timezone.utc)
            return aggregated >= snapshot - timedelta(days={"7d": 7, "30d": 30, "90d": 90}[recency])
        except (TypeError, ValueError, KeyError):
            return False

    def _insight_supporting_evidence_surface(
        self, supporting_evidence_refs: List[Dict[str, Any]], *, snapshot_at: str,
    ) -> str:
        surface_state = self._knowledge_surface_state("evidence_refs", snapshot_at=snapshot_at, has_data=True)
        if surface_state != "ok":
            return surface_state
        if any(not item.get("ref_id") or not isinstance(item.get("resolved_link"), dict) for item in supporting_evidence_refs):
            return "degraded"
        return "ok"

    def _insight_linked_sources_surface(
        self, linked_sources: List[Dict[str, Any]], *, snapshot_at: str,
    ) -> str:
        dataset_map = {
            "memory_entry": "institutional_memory_entries",
            "research_note": "research_notes",
            "evidence_ref": "evidence_refs",
            "strategy_spec": "strategy_specs",
            "experiment": "research_experiments",
        }
        overall = "ok"
        for item in linked_sources:
            dataset = dataset_map.get(str(item.get("entity_type") or "").strip())
            if not dataset:
                return "degraded"
            surface_state = self._knowledge_surface_state(dataset, snapshot_at=snapshot_at, has_data=True)
            if surface_state == "unavailable":
                return "unavailable"
            if surface_state == "degraded":
                overall = "degraded"
            if not item.get("display_label") or "route_href" not in item:
                overall = "degraded"
        return overall

    def _insight_detail_payload(self, insight_card: Dict[str, Any], *, snapshot_at: str) -> Dict[str, Any]:
        supporting_evidence_refs = list(insight_card.get("supporting_evidence_refs") or [])
        linked_sources = list(insight_card.get("linked_sources") or [])
        return {
            "insight_id": insight_card.get("insight_id"),
            "summary": insight_card.get("summary"),
            "scope": insight_card.get("scope"),
            "scope_context": json.loads(json.dumps(insight_card.get("scope_context") or {})),
            "status": insight_card.get("status"),
            "superseded_by": json.loads(json.dumps(insight_card.get("superseded_by") or {})),
            "confidence": json.loads(json.dumps(insight_card.get("confidence") or {})),
            "tags": list(insight_card.get("tags") or []),
            "source_ref": insight_card.get("source_ref"),
            "supporting_evidence_refs": json.loads(json.dumps(supporting_evidence_refs)),
            "linked_sources": json.loads(json.dumps(linked_sources)),
            "aggregation_provenance": json.loads(json.dumps(insight_card.get("aggregation_provenance") or {})),
            "created_at": insight_card.get("created_at"),
            "updated_at": insight_card.get("updated_at"),
            "meta": {
                **self.snapshot_meta(snapshot_at),
                "surfaces": {
                    "insight_card_detail": self._knowledge_surface_state("insight_cards", snapshot_at=snapshot_at, has_data=True),
                    "supporting_evidence_refs": self._insight_supporting_evidence_surface(supporting_evidence_refs, snapshot_at=snapshot_at),
                    "linked_sources": self._insight_linked_sources_surface(linked_sources, snapshot_at=snapshot_at),
                },
            },
        }

    def list_insight_cards(
        self,
        *,
        status: Optional[str] = "active",
        scope: Optional[str] = None,
        scope_ref: Optional[str] = None,
        tags: Optional[str] = None,
        tag: Optional[str] = None,
        linked_entity_type: Optional[str] = None,
        linked_entity_ref: Optional[str] = None,
        recency: Optional[str] = "all",
        confidence_min: Optional[float] = None,
        min_confidence: Optional[float] = None,
        min_evidence_count: Optional[int] = None,
        include_inactive: bool = False,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        val_status = self._validate_choice(status, field="status", allowed=_KW04_STATUSES) if status is not None else None
        effective_recency = self._validate_choice(recency or "all", field="recency", allowed=_KW04_RECENCY_VALUES)
        val_entity_type = self._validate_choice(linked_entity_type, field="linked_entity_type", allowed=_KW04_LINKED_ENTITY_TYPES) if linked_entity_type is not None else None
        if linked_entity_ref is not None and val_entity_type is None:
            self._bad_request(
                "Invalid linked_entity_ref filter",
                "linked_entity_ref requires linked_entity_type to be set",
                "linked_entity_ref",
            )
        effective_min_conf: Optional[float] = None
        raw_conf = confidence_min if confidence_min is not None else min_confidence
        if raw_conf is not None:
            try:
                conf_val = float(raw_conf)
            except (TypeError, ValueError):
                self._bad_request(
                    "Invalid confidence_min",
                    "confidence_min must be a number between 0.0 and 1.0",
                    "confidence_min",
                )
            if conf_val < 0.0 or conf_val > 1.0:
                self._bad_request(
                    "Invalid confidence_min",
                    "confidence_min must be a number between 0.0 and 1.0",
                    "confidence_min",
                )
            effective_min_conf = conf_val

        port = self._port()
        with self._map_port_errors("list_insight_cards"):
            records = list(port.list_insight_cards() or [])
        available = getattr(port, "dataset_source", lambda _d: "missing")("insight_cards") != "missing"
        filter_metadata = self._insight_filter_metadata(records)
        if not include_inactive and val_status and val_status != "all":
            records = [item for item in records if str(item.get("status") or "").lower() == val_status]
        if scope:
            records = [item for item in records if str(item.get("scope") or "") == scope]
        if scope_ref:
            records = [item for item in records if str(item.get("scope_ref") or "") == scope_ref]
        effective_tags = tag or tags
        if effective_tags:
            req_tags = {v.strip() for v in str(effective_tags).split(",") if v.strip()}
            records = [item for item in records if req_tags.intersection(set(item.get("tags") or []))]
        if val_entity_type and linked_entity_ref is not None:
            records = [
                item for item in records
                if any(
                    str((s or {}).get("entity_type") or "").strip() == val_entity_type
                    and str((s or {}).get("entity_ref") or "").strip() == str(linked_entity_ref)
                    for s in (item.get("linked_sources") or [])
                )
            ]
        elif val_entity_type:
            records = [
                item for item in records
                if any(
                    str((s or {}).get("entity_type") or "").strip() == val_entity_type
                    for s in (item.get("linked_sources") or [])
                )
            ]
        if effective_recency != "all":
            records = [
                item for item in records
                if self._within_recency(
                    item.get("aggregated_at") or (item.get("aggregation_provenance") or {}).get("aggregated_at"),
                    effective_recency,
                    snap,
                )
            ]
        if effective_min_conf is not None:
            records = [
                item for item in records
                if float(((item.get("confidence") or {}).get("score")) or 0.0) >= effective_min_conf
            ]
        if min_evidence_count is not None:
            records = [
                item for item in records
                if int(item.get("evidence_count") or 0) >= min_evidence_count
            ]
        surface_state = self._knowledge_surface_state("insight_cards", snapshot_at=snap, has_data=available)
        if surface_state == "unavailable":
            page_items, next_token, has_more = [], None, False
        else:
            page_items, next_token = self.page_slice(records, page_token, page_size)
            has_more = next_token is not None
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"insight_cards": surface_state}
        return {
            "insight_cards": [self._insight_list_item(item) for item in page_items],
            "filter_metadata": filter_metadata,
            "pagination": {
                "page_size": page_size,
                "next_page_token": next_token,
                "has_more": has_more,
            },
            "meta": meta,
        }

    def get_insight_card(self, insight_id: str, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        identifier = str(insight_id or "").strip()
        port = self._port()
        with self._map_port_errors("get_insight_card_detail"):
            record = port.get_insight_card_detail(identifier)
        if not record:
            self._not_found("Research record", identifier)
        return self._insight_detail_payload(record, snapshot_at=snap)

    # --- KW-05: Strategy Specs helpers and use cases ---
    def _kw05_validate_lifecycle_state(self, value: Any) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in _KW05_LIFECYCLE_STATES:
            self._bad_request("Invalid lifecycle_state", f"lifecycle_state must be one of {sorted(_KW05_LIFECYCLE_STATES)}", "lifecycle_state")
        return normalized

    def _kw05_compare_selectors(
        self,
        *,
        left_version: Optional[str],
        right_version: Optional[str],
        base_version: Optional[str],
        target_version: Optional[str],
    ) -> Tuple[str, str]:
        left = str(left_version or base_version or "").strip()
        right = str(right_version or target_version or "").strip()
        if not left or not right:
            self._bad_request("Missing compare versions", "Provide either left_version/right_version or base_version/target_version", "left_version")
        if left_version and base_version and str(left_version).strip() != str(base_version).strip():
            self._bad_request("Conflicting compare aliases", "left_version and base_version must reference the same version when both are provided", "left_version")
        if right_version and target_version and str(right_version).strip() != str(target_version).strip():
            self._bad_request("Conflicting compare aliases", "right_version and target_version must reference the same version when both are provided", "right_version")
        return left, right

    def list_strategy_specs(
        self,
        *,
        lifecycle_state: Optional[str] = "all",
        source_kind: Optional[str] = None,
        archetype: Optional[str] = None,
        persona_id: Optional[str] = None,
        include_retired: bool = False,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        eff_source_kind = source_kind or archetype
        val_lifecycle = self._kw05_validate_lifecycle_state(lifecycle_state or "all")
        kwargs = {
            "lifecycle_state": val_lifecycle,
            "source_kind": eff_source_kind,
            "persona_id": persona_id,
            "include_retired": include_retired,
            "include_fixture_pack": False,
        }
        port = self._port()
        try:
            with self._map_port_errors("list_strategy_specs"):
                records = list(port.list_strategy_specs(**kwargs) or [])
        except TypeError:
            with self._map_port_errors("list_strategy_specs"):
                records = list(port.list_strategy_specs() or [])
        dataset_available = self._get_dataset_source("strategy_specs") != "missing"
        surface_state = self._knowledge_surface_state("strategy_specs", snapshot_at=snap, has_data=dataset_available)
        if surface_state == "unavailable":
            items, next_token, has_more = [], None, False
        else:
            items, next_token = self.page_slice(records, page_token, page_size)
            has_more = next_token is not None
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"strategy_spec_list": surface_state}
        return {
            "items": items,
            "page_info": {
                "next_page_token": next_token,
                "page_size": page_size,
                "has_more": has_more,
            },
            "meta": meta,
        }

    def get_strategy_spec_versions(self, strategy_id: str, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("list_strategy_spec_versions"):
            records = list(port.list_strategy_spec_versions(strategy_id) or [])
        with self._map_port_errors("get_strategy_spec"):
            has_spec = bool(port.get_strategy_spec(strategy_id))
        if not records and not has_spec:
            self._not_found("Strategy spec", strategy_id)
        return {
            "strategy_id": strategy_id,
            "versions": records,
            "meta": {
                **self.snapshot_meta(snap),
                "surfaces": {
                    "version_history": self._knowledge_surface_state("strategy_specs", snapshot_at=snap, has_data=True)
                },
            },
        }

    def compare_strategy_spec_versions(
        self,
        strategy_id: str,
        *,
        left_version: Optional[str] = None,
        right_version: Optional[str] = None,
        base_version: Optional[str] = None,
        target_version: Optional[str] = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        left, right = self._kw05_compare_selectors(
            left_version=left_version,
            right_version=right_version,
            base_version=base_version,
            target_version=target_version,
        )
        if left == right:
            self._raise_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Compare requires two distinct versions",
                "left_version and right_version must identify different versions",
                precondition_failed="left_version",
            )
        port = self._port()
        with self._map_port_errors("get_strategy_spec_detail"):
            left_detail = port.get_strategy_spec_detail(strategy_id, version_selector=left)
        with self._map_port_errors("get_strategy_spec_detail"):
            right_detail = port.get_strategy_spec_detail(strategy_id, version_selector=right)
        if not left_detail or not right_detail:
            self._not_found("Strategy spec version", strategy_id)
        if not (left_detail.get("allowedActions") or {}).get("canCompare") or not (
            right_detail.get("allowedActions") or {}
        ).get("canCompare"):
            self._raise_error(
                422,
                ErrorCode.OPERATION_NOT_ALLOWED,
                "One or more versions cannot be compared",
                "Compare accepts only candidate, approved, or retired strategy spec versions",
                precondition_failed="lifecycle_state",
            )
        with self._map_port_errors("compare_strategy_spec_versions"):
            comparison = port.compare_strategy_spec_versions(strategy_id, left_selector=left, right_selector=right)
        if not comparison:
            self._not_found("Strategy spec version", strategy_id)
        payload = dict(comparison)
        payload["meta"] = {
            **self.snapshot_meta(snap),
            "surfaces": {
                "strategy_spec_compare": self._knowledge_surface_state("strategy_specs", snapshot_at=snap, has_data=True)
            },
        }
        return payload

    def get_strategy_spec(
        self,
        strategy_id: str,
        *,
        version_selector: Optional[str] = "current",
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        identifier = str(strategy_id or "").strip()
        port = self._port()
        with self._map_port_errors("get_strategy_spec"):
            has_spec = bool(port.get_strategy_spec(identifier))
        if not has_spec:
            self._not_found("Strategy spec", identifier)
        with self._map_port_errors("get_strategy_spec_detail"):
            record = port.get_strategy_spec_detail(identifier, version_selector=version_selector or "current")
        if not record:
            self._not_found("Strategy spec version", identifier)
        detail_surface = self._knowledge_surface_state("strategy_specs", snapshot_at=snap, has_data=True)
        citation_bundle = json.loads(json.dumps(record.get("citation_bundle") or {}))
        citation_surface = "partial" if not any(citation_bundle.values()) else detail_surface
        ancestry_surface = (
            "degraded"
            if record.get("parent_spec_version_id") is None and str(version_selector or "").strip() not in {"", "current"}
            else detail_surface
        )
        return {
            "object_ref": json.loads(json.dumps(record.get("object_ref") or {})),
            "strategy_id": record.get("strategy_id"),
            "spec_version_id": record.get("spec_version_id"),
            "spec_version": record.get("spec_version"),
            "parent_spec_version_id": record.get("parent_spec_version_id"),
            "derived_from_source_refs": list(record.get("derived_from_source_refs") or []),
            "lifecycle_state": record.get("lifecycle_state"),
            "title": record.get("title"),
            "hypothesis": record.get("hypothesis"),
            "objective": record.get("objective"),
            "market_scope": json.loads(json.dumps(record.get("market_scope") or {})),
            "execution_profile": json.loads(json.dumps(record.get("execution_profile") or {})),
            "evaluation_plan": json.loads(json.dumps(record.get("evaluation_plan") or {})),
            "governance": json.loads(json.dumps(record.get("governance") or {})),
            "citation_bundle": citation_bundle,
            "allowedActions": json.loads(json.dumps(record.get("allowedActions") or {})),
            "meta": {
                **self.snapshot_meta(snap),
                "surfaces": {
                    "strategy_spec_detail": detail_surface,
                    "citation_bundle": citation_surface,
                    "version_ancestry": ancestry_surface,
                },
            },
        }

    # --- Institutional Memory use cases ---
    def list_institutional_memory_entries(
        self,
        *,
        knowledge_type: Optional[str] = None,
        scope: Optional[str] = None,
        scope_filter: Optional[str] = None,
        tags: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("list_institutional_memory_entries"):
            records = list(port.list_institutional_memory_entries() or [])
        if knowledge_type:
            records = [item for item in records if str(item.get("knowledge_type") or "") == knowledge_type]
        if scope:
            records = [
                item for item in records
                if (
                    str(item.get("scope") or "") == scope
                    if not isinstance(item.get("scope"), dict)
                    else str((item.get("scope") or {}).get("type") or "") == scope
                )
            ]
        if scope_filter:
            records = [
                item for item in records
                if str(item.get("scope_filter") or ((item.get("scope") or {}).get("filter") if isinstance(item.get("scope"), dict) else "")) == scope_filter
            ]
        if tags:
            req_tags = {v.strip() for v in str(tags).split(",") if v.strip()}
            records = [item for item in records if req_tags.intersection(set(item.get("tags") or []))]
        page_size = max(1, min(page_size, 200))
        total_count = len(records)
        start = (page - 1) * page_size
        page_items = records[start : start + page_size]
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        port = self._port()
        available = getattr(port, "dataset_source", lambda _d: "missing")("institutional_memory_entries") != "missing"
        surface_state = self._knowledge_surface_state(
            "institutional_memory_entries", snapshot_at=snap, has_data=available,
            missing_message="Institutional memory list is unavailable.",
        )
        if surface_state == "unavailable":
            page_items, total_count, total_pages = [], 0, 0
        entries = []
        for item in page_items:
            if "headline" in item:
                entries.append(item)
                continue
            content = item.get("content") if isinstance(item.get("content"), dict) else {}
            scope_val = item.get("scope") if isinstance(item.get("scope"), dict) else {}
            lifecycle = item.get("lifecycle") if isinstance(item.get("lifecycle"), dict) else {}
            usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
            entries.append({
                "entry_id": item.get("entry_id") or item.get("id"),
                "headline": content.get("headline"),
                "knowledge_type": item.get("knowledge_type"),
                "scope": scope_val.get("type"),
                "scope_filter": scope_val.get("filter"),
                "tags": list(content.get("tags") or item.get("tags") or []),
                "reuse_count": int(usage.get("reuse_count") or 0),
                "is_superseded": bool(lifecycle.get("superseded_by")),
                "written_at": item.get("written_at"),
                "write_authority": item.get("write_authority"),
                "route_href": f"/knowledge/memory/{item.get('entry_id') or item.get('id')}",
            })
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"memory_list": surface_state}
        return {
            "entries": entries,
            "pagination": {
                "total_count": total_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
            },
            "meta": meta,
        }

    def get_institutional_memory_entry(self, entry_id: str, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        identifier = str(entry_id or "").strip()
        port = self._port()
        with self._map_port_errors("get_institutional_memory_entry"):
            record = port.get_institutional_memory_entry(identifier)
        if not record:
            self._not_found("Research record", identifier)
        source_event = record.get("source_event") if isinstance(record.get("source_event"), dict) else {}
        source_context_available = bool(source_event.get("type")) and bool(source_event.get("id"))
        return {
            **record,
            "meta": {
                **self.snapshot_meta(snap),
                "surfaces": {
                    "entry_detail": self._knowledge_surface_state("institutional_memory_entries", snapshot_at=snap, has_data=True),
                    "source_context": self._knowledge_surface_state(
                        "institutional_memory_entries",
                        snapshot_at=snap,
                        has_data=source_context_available,
                        missing_message="Institutional memory source context is unavailable.",
                    ),
                },
            },
        }

    # --- Synthesis Conflict Logs use cases ---
    def _conflict_view(self, log: Dict[str, Any]) -> Dict[str, Any]:
        raw = json.loads(json.dumps(log))
        log_id = str(raw.get("log_id") or raw.get("id") or raw.get("conflict_resolution_log_id") or "").strip()
        proposal_ids = [str(value) for value in raw.get("proposal_ids") or [] if str(value).strip()]
        vetoes = {
            str(value.get("proposal_id")): value
            for value in raw.get("vetoed_proposals") or []
            if isinstance(value, dict) and value.get("proposal_id")
        }
        for proposal_id in vetoes:
            if proposal_id not in proposal_ids:
                proposal_ids.append(proposal_id)
        inputs = raw.get("weighting_inputs") if isinstance(raw.get("weighting_inputs"), dict) else {}
        outputs = raw.get("weighting_outputs") if isinstance(raw.get("weighting_outputs"), dict) else {}
        rows = []
        for proposal_id in proposal_ids:
            veto = vetoes.get(proposal_id)
            output = outputs.get(proposal_id)
            state = "vetoed" if veto else ("selected" if output not in (None, 0, "0") else "not_selected")
            row = {
                "proposal_id": proposal_id,
                "state": state,
                "input_weight": inputs.get(proposal_id),
                "output_share": output,
                "is_vetoed": bool(veto),
            }
            if veto:
                row.update({"persona_id": veto.get("persona_id"), "veto_reason": veto.get("reason"), "veto_detail": veto.get("detail")})
            rows.append(row)
        resolution_state = "rejected" if raw.get("rejected_reason") else ("committee_required" if raw.get("committee_ref") else ("resolved_with_veto" if vetoes else "resolved"))
        raw["id"] = log_id
        raw["resolution_state"] = resolution_state
        artifact_id = raw.get("allocation_policy_artifact_id") or raw.get("artifact_id")
        artifact_href = raw.get("allocation_policy_artifact_href") or raw.get("artifact_href")
        governance_approval_id = raw.get("governance_approval_id")
        raw["view"] = {
            "title": f"Synthesis conflict log {log_id}",
            "resolution_state": resolution_state,
            "summary": {
                "proposal_count": len(rows),
                "selected_count": sum(1 for row in rows if row["state"] == "selected"),
                "veto_count": sum(1 for row in rows if row["is_vetoed"]),
                "committee_required": bool(raw.get("committee_ref")),
                "sponsor_persona_id": raw.get("sponsor_persona_id"),
                "synthesis_method": raw.get("synthesis_method"),
                "capital_pool_id": raw.get("capital_pool_id"),
                "scope_ref": raw.get("scope_ref"),
            },
            "proposal_rows": rows,
            "governance": {
                "committee_ref": raw.get("committee_ref"),
                "rejected_reason": raw.get("rejected_reason"),
                "approval_id": governance_approval_id,
                "decision": raw.get("governance_decision"),
                "decision_state": raw.get("governance_decision_state"),
                "can_proceed": raw.get("governance_can_proceed"),
            },
            "links": {
                "allocation_policy_artifact": (
                    {"id": artifact_id, "href": artifact_href} if artifact_id else None
                ),
                "governance_approval": (
                    {"id": governance_approval_id, "href": f"/bff/approvals/{governance_approval_id}"}
                    if governance_approval_id
                    else None
                ),
            },
        }
        return raw

    def list_synthesis_conflict_logs(
        self,
        *,
        capital_pool_id: Optional[str] = None,
        scope_ref: Optional[str] = None,
        proposal_id: Optional[str] = None,
        sponsor_persona_id: Optional[str] = None,
        synthesis_method: Optional[str] = None,
        committee_ref: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        raw_flag = os.getenv("PANTHEON_SYNTHESIS_CONFLICT_LOG_VIEW_ENABLED")
        if raw_flag is not None and raw_flag.strip().lower() in {"0", "false", "no", "off", "disabled"}:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Synthesis conflict log view disabled",
                "PANTHEON_SYNTHESIS_CONFLICT_LOG_VIEW_ENABLED is disabled for this BFF instance.",
                precondition_failed="synthesis_conflict_log_feature_flag",
            )
        list_reader = self.list_synthesis_conflict_logs_reader
        port = self._port()
        if list_reader is not None:
            try:
                records = list(list_reader(
                    capital_pool_id=capital_pool_id,
                    scope_ref=scope_ref,
                    proposal_id=proposal_id,
                    sponsor_persona_id=sponsor_persona_id,
                    synthesis_method=synthesis_method,
                    committee_ref=committee_ref,
                ) or [])
            except TypeError:
                records = list(list_reader() or [])
        elif callable(getattr(port, "list_synthesis_conflict_logs", None)):
            records = list(port.list_synthesis_conflict_logs(
                capital_pool_id=capital_pool_id,
                scope_ref=scope_ref,
                proposal_id=proposal_id,
                sponsor_persona_id=sponsor_persona_id,
                synthesis_method=synthesis_method,
                committee_ref=committee_ref,
            ) or [])
        else:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Synthesis conflict logs are unavailable",
                "Inject list_synthesis_conflict_logs from the synthesis read adapter",
            )
        items, next_token = self.page_slice(records, page_token, page_size)
        projected = [self._conflict_view(item) for item in items]
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {
            "synthesis_conflict_logs": self._surface("synthesis_conflict_logs", snapshot_at=snap, has_data=bool(records))
        }
        return {
            "data": projected,
            "items": projected,
            "page_info": {"next_page_token": next_token, "total": len(records)},
            "meta": meta,
        }

    def get_synthesis_conflict_log(self, log_id: str, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        raw_flag = os.getenv("PANTHEON_SYNTHESIS_CONFLICT_LOG_VIEW_ENABLED")
        if raw_flag is not None and raw_flag.strip().lower() in {"0", "false", "no", "off", "disabled"}:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Synthesis conflict log view disabled",
                "PANTHEON_SYNTHESIS_CONFLICT_LOG_VIEW_ENABLED is disabled for this BFF instance.",
                precondition_failed="synthesis_conflict_log_feature_flag",
            )
        get_reader = self.get_synthesis_conflict_log_reader
        port = self._port()
        clean_id = str(log_id or "").strip()
        if get_reader is not None:
            record = get_reader(clean_id)
        elif callable(getattr(port, "get_synthesis_conflict_log", None)):
            record = port.get_synthesis_conflict_log(clean_id)
        else:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Synthesis conflict logs are unavailable",
                "Inject get_synthesis_conflict_log from the synthesis read adapter",
            )
        if not record:
            self._not_found("Synthesis conflict log", clean_id)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {
            "synthesis_conflict_log": self._surface("synthesis_conflict_logs", snapshot_at=snap, has_data=True)
        }
        return {
            "data": self._conflict_view(record),
            "meta": meta,
        }

    # --- Search use cases ---
    async def search_knowledge(
        self,
        *,
        query: str = "",
        types_raw: Optional[str] = None,
        page_size: int = 20,
        limit: Optional[int] = None,
        page_token: Optional[str] = None,
        identity: Any = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        needle = str(query or "").strip().lower()
        requested_types = {item.strip().lower() for item in str(types_raw).split(",") if item.strip()} if types_raw else None
        effective_page_size = int(limit or page_size or 20)
        effective_page_size = max(1, min(effective_page_size, 100))
        if self.cross_entity_search_fn is not None:
            result = self.cross_entity_search_fn(
                query=query,
                types=requested_types,
                page_size=effective_page_size,
                page_token=page_token,
                identity=identity,
            )
            result = await result if inspect.isawaitable(result) else result
            if isinstance(result, dict):
                return result
            records = list(result or [])
        else:
            def _matches(value: Any) -> bool:
                return not needle or needle in str(value or "").lower()

            def _project_strategy_search_record(raw: Mapping[str, Any]) -> Dict[str, Any]:
                item_id = str(raw.get("strategy_id") or raw.get("id") or "").strip()
                name_value = raw.get("title") or raw.get("name") or item_id
                meta_obj = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
                gov_obj = raw.get("governance") if isinstance(raw.get("governance"), dict) else {}
                owner_val = (
                    raw.get("owner")
                    or gov_obj.get("owner")
                    or meta_obj.get("owner")
                    or "pantheon-bff"
                )
                return {
                    "id": item_id,
                    "type": "strategy",
                    "name": str(name_value),
                    "state": raw.get("lifecycle_state") or raw.get("state") or raw.get("status"),
                    "owner": owner_val,
                    "risk": "medium",
                    "updatedAt": raw.get("updated_at") or raw.get("last_modified_at") or snap,
                }

            self.page_slice([], page_token, effective_page_size)
            start = 0
            if page_token is not None and str(page_token).strip() != "":
                start = int(str(page_token).strip())
            owner_page_token = str(start) if start > 0 else None

            port = self._port()
            owner_strategy_page: Optional[Dict[str, Any]] = None
            strategy_records: List[Dict[str, Any]] = []
            if not requested_types or "strategy" in requested_types:
                page_reader = (
                    getattr(port, "list_strategy_summaries_page", None)
                    or getattr(port, "list_strategy_specs_page", None)
                )
                if callable(page_reader):
                    with self._map_port_errors("list_strategy_summaries_page"):
                        owner_strategy_page = page_reader(
                            query=query,
                            page_token=owner_page_token,
                            page_size=effective_page_size,
                        )
                if owner_strategy_page is None:
                    strategy_reader = (
                        getattr(port, "list_strategies", None)
                        or getattr(port, "list_strategy_summaries", None)
                    )
                    if callable(strategy_reader):
                        with self._map_port_errors("list_strategies"):
                            raw_strategies = strategy_reader() or []
                        for raw in raw_strategies:
                            if not isinstance(raw, dict):
                                self._raise_error(
                                    503,
                                    ErrorCode.DEPENDENCY_UNAVAILABLE,
                                    "Invalid strategy search record",
                                    "strategy_store_unavailable",
                                )
                            item_id = str(raw.get("strategy_id") or raw.get("id") or "")
                            name_value = raw.get("title") or raw.get("name") or item_id
                            if _matches(item_id) or _matches(name_value):
                                strategy_records.append(_project_strategy_search_record(raw))
            persona_records: List[Dict[str, Any]] = []
            if not requested_types or "persona" in requested_types:
                persona_reader = getattr(port, "list_personas", None)
                if callable(persona_reader):
                    with self._map_port_errors("list_personas"):
                        raw_personas = persona_reader() or []
                    for raw in raw_personas:
                        if not isinstance(raw, dict):
                            self._raise_error(
                                503,
                                ErrorCode.DEPENDENCY_UNAVAILABLE,
                                "Invalid persona search record",
                                "persona_store_unavailable",
                            )
                        item_id = str(raw.get("persona_id") or raw.get("id") or "")
                        name_value = raw.get("name") or item_id
                        if _matches(item_id) or _matches(name_value):
                            metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
                            persona_records.append({
                                "id": item_id,
                                "type": "persona",
                                "name": str(name_value),
                                "state": raw.get("lifecycle_state") or raw.get("status"),
                                "owner": metadata.get("owner") or raw.get("owner") or "pantheon-bff",
                                "risk": metadata.get("risk_level") or "medium",
                                "updatedAt": raw.get("updated_at") or raw.get("created_at") or snap,
                            })
            pool_records: List[Dict[str, Any]] = []
            if not requested_types or "capital_pool" in requested_types or "capitalpool" in requested_types:
                pool_reader = getattr(port, "list_capital_pools", None)
                if callable(pool_reader):
                    with self._map_port_errors("list_capital_pools"):
                        raw_pools = pool_reader() or []
                    for raw in raw_pools:
                        if not isinstance(raw, dict):
                            self._raise_error(
                                503,
                                ErrorCode.DEPENDENCY_UNAVAILABLE,
                                "Invalid capital pool search record",
                                "capital_pool_store_unavailable",
                            )
                        item_id = str(raw.get("pool_id") or raw.get("id") or "")
                        name_value = raw.get("name") or item_id
                        if _matches(item_id) or _matches(name_value):
                            pool_records.append({
                                "id": item_id,
                                "type": "capital_pool",
                                "name": str(name_value),
                                "state": raw.get("status"),
                                "owner": raw.get("owner") or "pantheon-bff",
                                "risk": raw.get("risk_level") or "medium",
                                "updatedAt": raw.get("updated_at") or raw.get("created_at") or snap,
                            })

            if owner_strategy_page is not None:
                if not isinstance(owner_strategy_page, dict):
                    self._raise_error(
                        503,
                        ErrorCode.DEPENDENCY_UNAVAILABLE,
                        "Invalid strategy summary page payload",
                        "strategy_store_unavailable",
                    )
                raw_page_items = owner_strategy_page.get("items")
                raw_strategy_total = owner_strategy_page.get("total")
                raw_next_token = owner_strategy_page.get("next_page_token")
                if (
                    not isinstance(raw_page_items, list)
                    or not isinstance(raw_strategy_total, int)
                    or isinstance(raw_strategy_total, bool)
                    or raw_strategy_total < 0
                    or (raw_next_token is not None and not isinstance(raw_next_token, str))
                ):
                    self._raise_error(
                        503,
                        ErrorCode.DEPENDENCY_UNAVAILABLE,
                        "Invalid strategy summary page payload",
                        "strategy_store_unavailable",
                    )
                strategy_page_items: List[Dict[str, Any]] = []
                for raw in raw_page_items:
                    if not isinstance(raw, dict):
                        self._raise_error(
                            503,
                            ErrorCode.DEPENDENCY_UNAVAILABLE,
                            "Invalid strategy summary page entry",
                            "strategy_store_unavailable",
                        )
                    projected = _project_strategy_search_record(raw)
                    if not projected["id"]:
                        self._raise_error(
                            503,
                            ErrorCode.DEPENDENCY_UNAVAILABLE,
                            "Invalid strategy summary page entry",
                            "strategy_store_unavailable",
                        )
                    strategy_page_items.append(projected)
                strategy_page_items = strategy_page_items[:effective_page_size]
                tail_records = persona_records + pool_records
                total_records = raw_strategy_total + len(tail_records)
                need_from_tail = max(0, effective_page_size - len(strategy_page_items))
                tail_start = max(0, start - raw_strategy_total)
                tail_slice = (
                    tail_records[tail_start : tail_start + need_from_tail]
                    if need_from_tail > 0
                    else []
                )
                items = strategy_page_items + tail_slice
                next_offset = start + effective_page_size
                next_token = str(next_offset) if (next_offset < total_records and items) else None
                meta = self.snapshot_meta(snap)
                meta["surfaces"] = {
                    "search": self._surface("personas", snapshot_at=snap, has_data=bool(total_records > 0))
                }
                return {
                    "data": items,
                    "items": items,
                    "page_info": {
                        "next_page_token": next_token,
                        "total": total_records,
                        "returned": len(items),
                    },
                    "meta": meta,
                }

            records = strategy_records + persona_records + pool_records
        items, next_token = self.page_slice(records, page_token, effective_page_size)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {
            "search": self._surface("personas", snapshot_at=snap, has_data=bool(records))
        }
        return {
            "data": items,
            "items": items,
            "page_info": {
                "next_page_token": next_token,
                "total": len(records),
                "returned": len(items),
            },
            "meta": meta,
        }

    # --- Ops use cases ---
    def get_research_oss_preactivation_snapshot(
        self,
        *,
        activity_limit: int = 20,
        surface_key: str = "research_oss_preactivation",
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        fn = getattr(port, "get_research_oss_preactivation_snapshot", None)
        if not callable(fn):
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research store port missing get_research_oss_preactivation_snapshot",
                f"Port {type(port).__name__} does not implement get_research_oss_preactivation_snapshot",
            )
        try:
            data = fn(activity_limit=activity_limit) or {}
        except HTTPException:
            raise
        except Exception as exc:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research port get_research_oss_preactivation_snapshot failed",
                str(exc),
            )
        service_surfaces = {
            service: {
                key: value
                for key, value in status.items()
                if key in {"status", "source", "reason", "activity_status", "upstream_status", "upstream_reachable"}
            }
            for service, status in data.get("service_status", {}).items()
            if isinstance(status, dict)
        }
        composite_status = "ok"
        if any(surface.get("status") == "unavailable" for surface in service_surfaces.values()):
            composite_status = "degraded"
        if service_surfaces and all(surface.get("status") == "unavailable" for surface in service_surfaces.values()):
            composite_status = "unavailable"
        composite_surface = {
            "status": composite_status,
            "source": "service_client",
        }
        alias_key = (
            "research_oss_preactivation"
            if surface_key == "research_oss_activation_ready"
            else "research_oss_activation_ready"
        )
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {
            surface_key: composite_surface,
            alias_key: composite_surface,
            **service_surfaces,
        }
        return {
            "data": data,
            "meta": meta,
        }

    def get_source_ops_snapshot(
        self,
        *,
        crawl_run_limit: int = 50,
        dlq_status: Optional[str] = None,
        frontier_status: Optional[str] = None,
        audit_limit: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_source_ops_snapshot"):
            data = port.get_source_ops_snapshot(
                crawl_run_limit=crawl_run_limit,
                dlq_status=dlq_status,
                frontier_status=frontier_status,
                audit_limit=audit_limit,
            )
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"source_ops": self._surface("source_ops", snapshot_at=snap, has_data=bool(data))}
        return {"data": data, "meta": meta}

    def get_search_ops_snapshot(
        self,
        *,
        pipeline_run_limit: int = 50,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_search_ops_snapshot"):
            data = port.get_search_ops_snapshot(pipeline_run_limit=pipeline_run_limit)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"search_ops": self._surface("search_ops", snapshot_at=snap, has_data=bool(data))}
        return {"data": data, "meta": meta}

    # --- Ticket and Connector use cases ---
    def _ticket_surface_state(self, *, snapshot_at: str, has_data: Optional[bool] = None) -> str:
        port = self._port()
        source_fn = getattr(port, "dataset_source", None)
        source = str(source_fn("research_tickets") or "missing") if callable(source_fn) else "missing"
        if self.dataset_surface_status is not None:
            surface = self.dataset_surface_status(
                "research_tickets",
                snapshot_at=snapshot_at,
                source=source,
                has_data=has_data,
            )
            if isinstance(surface, str):
                return surface
            status = str((surface or {}).get("status") or "")
            if status == "unavailable" or source == "missing":
                return "unavailable"
            if source == "local_snapshot":
                return "degraded"
            if status == "degraded":
                return "stale"
            return "fresh"
        if source == "missing" or has_data is False:
            return "unavailable"
        return "fresh"

    def create_research_ticket(
        self,
        *,
        title: str,
        description: str,
        priority: str,
        owner: str,
        actor_id: str,
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = created_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("create_research_ticket"):
            ticket = port.create_research_ticket(
                title=title,
                description=description,
                priority=priority,
                owner=owner,
                actor_id=actor_id,
                created_at=snap,
            )
        return {key: ticket.get(key) for key in ("ticket_id", "status", "created_at", "allowedActions")}

    @staticmethod
    def _resolve_ticket_caller_tenant() -> Optional[str]:
        try:
            from services.control_plane.bff.core.owner_reads import (
                authorization,
                selected_tenant,
                verified_caller_tenant,
            )
        except (ImportError, ValueError):
            from ..core.owner_reads import (  # type: ignore[no-redef]
                authorization,
                selected_tenant,
                verified_caller_tenant,
            )
        if authorization.get():
            try:
                resolved = verified_caller_tenant()
                if isinstance(resolved, str) and resolved.strip():
                    return resolved.strip()
            except Exception:
                pass
        raw_selected = selected_tenant.get()
        return raw_selected.strip() if isinstance(raw_selected, str) and raw_selected.strip() else None

    @staticmethod
    def _eligible_submitted_meeting_ticket_key(
        ticket: Any,
        *,
        caller_tenant: Optional[str],
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        if not isinstance(ticket, dict):
            return None
        if ticket.get("action_state") != "submitted":
            return None
        rev = ticket.get("revision")
        if type(rev) is not int or rev < 0:
            return None
        rd = ticket.get("review_decision")
        if isinstance(rd, dict) and rd.get("submission_revision") == rev:
            return None
        tid = ticket.get("ticket_id")
        if not isinstance(tid, str) or not tid.strip() or len(tid.strip()) > 256:
            return None
        tid = tid.strip()
        aid = ticket.get("action_id")
        if aid is not None and (not isinstance(aid, str) or aid.strip() != tid):
            return None
        ma = ticket.get("meeting_action")
        if not isinstance(ma, dict):
            return None
        origin_mid = ma.get("meeting_id")
        m_type = ma.get("meeting_type")
        s_ref = ma.get("subject_ref")
        if (
            not isinstance(origin_mid, str)
            or not origin_mid.strip()
            or len(origin_mid.strip()) > 256
            or not isinstance(m_type, str)
            or not m_type.strip()
            or len(m_type.strip()) > 64
            or not isinstance(s_ref, str)
            or not s_ref.strip()
            or len(s_ref.strip()) > 256
        ):
            return None
        raw_row_tenant = ticket.get("tenant_id")
        row_tenant = raw_row_tenant.strip() if isinstance(raw_row_tenant, str) and raw_row_tenant.strip() else None
        if caller_tenant and row_tenant and caller_tenant != row_tenant:
            return None
        eff_tenant = caller_tenant or row_tenant
        if not eff_tenant:
            return None
        return (
            eff_tenant,
            {
                "action_id": tid,
                "origin_meeting_id": origin_mid.strip(),
                "meeting_type": m_type.strip(),
                "subject_ref": s_ref.strip(),
                "submitted_revision": rev,
            },
        )

    def _enrich_meeting_tickets_with_failed_chair_reviews(
        self,
        tickets: List[Dict[str, Any]],
        *,
        snapshot_at: str,
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Attach Consultation's read-only failed chair review ref in at most one bounded batch lookup."""
        if not tickets:
            return tickets, None
        caller_tenant = self._resolve_ticket_caller_tenant()
        eligible_by_index: Dict[int, Tuple[str, Dict[str, Any]]] = {}
        for idx, row in enumerate(tickets):
            entry = self._eligible_submitted_meeting_ticket_key(row, caller_tenant=caller_tenant)
            if entry is not None:
                eligible_by_index[idx] = entry
        if not eligible_by_index:
            cleaned = [
                {k: v for k, v in row.items() if k != "last_failed_chair_review"}
                if isinstance(row, dict) and "last_failed_chair_review" in row
                else row
                for row in tickets
            ]
            return cleaned, None

        try:
            from services.control_plane.bff.meetings.client import (
                MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS,
                MeetingsOwnerClient,
                MeetingsOwnerNotFoundError,
                MeetingsOwnerUnavailableError,
                shape_failed_chair_review_ref,
            )
        except (ImportError, ValueError):
            from ..meetings.client import (  # type: ignore[no-redef]
                MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS,
                MeetingsOwnerClient,
                MeetingsOwnerNotFoundError,
                MeetingsOwnerUnavailableError,
                shape_failed_chair_review_ref,
            )

        lookup_tenant = caller_tenant or next(iter(eligible_by_index.values()))[0]
        unique_keys: List[Dict[str, Any]] = []
        requested_tuples: set[Tuple[str, str, int]] = set()
        for _idx, (row_tenant, key_dict) in eligible_by_index.items():
            if row_tenant != lookup_tenant:
                continue
            dedup = (
                key_dict["action_id"],
                key_dict["origin_meeting_id"],
                key_dict["submitted_revision"],
            )
            if dedup in requested_tuples:
                continue
            requested_tuples.add(dedup)
            unique_keys.append(key_dict)
            if len(unique_keys) >= MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS:
                break

        cleaned_rows = [
            {k: v for k, v in row.items() if k != "last_failed_chair_review"}
            if isinstance(row, dict)
            else row
            for row in tickets
        ]
        if not unique_keys:
            return cleaned_rows, None

        try:
            if self.failed_chair_review_reader is not None:
                raw_resp = self.failed_chair_review_reader(lookup_tenant, unique_keys)
            else:
                raw_resp = MeetingsOwnerClient(
                    tenant_id=lookup_tenant,
                    actor_id="research-tickets",
                ).lookup_failed_chair_reviews(unique_keys)
        except MeetingsOwnerNotFoundError:
            return cleaned_rows, {
                "status": "unavailable",
                "source": "consultation",
                "reason": "chair_review_lookup_not_supported",
                "snapshot_at": snapshot_at,
            }
        except MeetingsOwnerUnavailableError as exc:
            return cleaned_rows, {
                "status": "unavailable",
                "source": "consultation",
                "reason": exc.reason,
                "snapshot_at": snapshot_at,
            }
        except Exception:
            return cleaned_rows, {
                "status": "unavailable",
                "source": "consultation",
                "reason": "consultation_owner_unavailable",
                "snapshot_at": snapshot_at,
            }

        if (
            not isinstance(raw_resp, dict)
            or not isinstance(raw_resp.get("items"), list)
            or len(raw_resp["items"]) > len(unique_keys)
        ):
            return cleaned_rows, {
                "status": "unavailable",
                "source": "consultation",
                "reason": "invalid_failed_chair_reviews_response",
                "snapshot_at": snapshot_at,
            }

        matched_by_key: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        for raw_item in raw_resp["items"]:
            shaped = shape_failed_chair_review_ref(raw_item)
            if shaped is None:
                continue
            tkey = (
                shaped["action_id"],
                shaped["origin_meeting_id"],
                shaped["submitted_revision"],
            )
            if tkey in requested_tuples:
                matched_by_key[tkey] = shaped

        for idx, (row_tenant, key_dict) in eligible_by_index.items():
            if row_tenant != lookup_tenant:
                continue
            tkey = (
                key_dict["action_id"],
                key_dict["origin_meeting_id"],
                key_dict["submitted_revision"],
            )
            ref = matched_by_key.get(tkey)
            if ref is not None and isinstance(cleaned_rows[idx], dict):
                cleaned_rows[idx]["last_failed_chair_review"] = dict(ref)

        return cleaned_rows, {
            "status": "ok",
            "source": "consultation",
            "snapshot_at": snapshot_at,
        }

    def list_research_tickets(
        self,
        *,
        statuses: Optional[List[str]] = None,
        owner: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
        meeting_linked: bool = False,
        meeting_type: Optional[str] = None,
        subject_ref: Optional[str] = None,
        action_state: Optional[str] = None,
        due_before: Optional[str] = None,
        submitted_after: Optional[str] = None,
        updated_after: Optional[str] = None,
        human_actionable: Optional[Union[bool, str]] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        if meeting_linked:
            with self._map_port_errors("list_research_ticket_page"):
                page = port.list_research_ticket_page(
                    statuses=statuses, owner=owner,
                    meeting_type=meeting_type, subject_ref=subject_ref,
                    action_state=action_state, due_before=due_before,
                    submitted_after=submitted_after, updated_after=updated_after,
                    human_actionable=human_actionable, page_token=page_token,
                    page_size=page_size
                )
            rows = list(page.get("data") or [])
            enriched_rows, readback_surface = self._enrich_meeting_tickets_with_failed_chair_reviews(
                rows, snapshot_at=snap,
            )
            surfaces: Dict[str, Any] = {"ticket_list": {"status": "ok", "source": "research"}}
            if readback_surface is not None:
                surfaces["chair_review_readback"] = readback_surface
            return {**page, "data": enriched_rows, "meta": {**self.snapshot_meta(snap),
                    "surfaces": surfaces}}
        with self._map_port_errors("list_research_tickets"):
            records = list(port.list_research_tickets(statuses=statuses, owner=owner, include_fixture_pack=False) or [])
        surface_state = self._ticket_surface_state(snapshot_at=snap)
        if surface_state == "unavailable":
            items, next_token, total = [], None, 0
        else:
            items, next_token = self.page_slice(records, page_token, page_size)
            total = len(records)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"ticket_list": surface_state}
        return {"data": items, "page_info": {"next_page_token": next_token, "total": total}, "meta": meta}

    def get_research_ticket(self, ticket_id: str, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        source = self._get_dataset_source("research_tickets")
        port = self._port()
        if source == "local_snapshot":
            ticket = None
        else:
            with self._map_port_errors("get_research_ticket"):
                ticket = port.get_research_ticket(ticket_id)
        if not ticket:
            self._not_found("Research ticket", ticket_id)
        payload = dict(ticket)
        readback_surface: Optional[Dict[str, Any]] = None
        if payload.get("meeting_action"):
            enriched_rows, readback_surface = self._enrich_meeting_tickets_with_failed_chair_reviews(
                [payload], snapshot_at=snap,
            )
            payload = enriched_rows[0]
        payload["links"] = {
            "self": f"/api/v1/research/tickets/{ticket_id}",
            "workbench_detail": f"/research/tickets/{ticket_id}",
        }
        surfaces: Dict[str, Any] = {
            "ticket_detail": self._ticket_surface_state(
                snapshot_at=snap, has_data=True
            ),
        }
        if readback_surface is not None:
            surfaces["chair_review_readback"] = readback_surface
        payload["meta"] = {
            **self.snapshot_meta(snap),
            "surfaces": surfaces,
        }
        return payload

    def patch_research_ticket(
        self,
        ticket_id: str,
        payload: Dict[str, Any],
        *,
        actor_id: str,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_research_ticket"):
            ticket = port.get_research_ticket(ticket_id)
        if not ticket:
            self._not_found("Research ticket", ticket_id)

        if ticket.get("meeting_action"):
            # Owner alone validates state, actor, revision and idempotent replay.
            # Preserve the full durable receipt, including input and history.
            with self._map_port_errors("patch_research_ticket"):
                updated = port.patch_research_ticket(ticket_id, patch=payload, actor_id=actor_id)
            if not updated:
                self._not_found("Research ticket", ticket_id)
            return updated

        allowed_fields = {"status", "title", "description", "priority", "owner"}
        unknown_fields = sorted(set(payload) - allowed_fields)
        if unknown_fields:
            self._raise_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Invalid research ticket patch payload",
                f"Unsupported patch fields: {unknown_fields}",
                precondition_failed="payload_shape",
            )

        patch: Dict[str, Any] = {}
        editable = bool((ticket.get("allowedActions") or {}).get("canEdit"))
        for field in ("title", "description", "owner"):
            if field not in payload:
                continue
            value = str(payload.get(field) or "").strip()
            if not value:
                self._raise_error(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    f"{field} is required",
                    f"{field} must be a non-empty string",
                    precondition_failed=field,
                )
            if not editable:
                self._raise_error(
                    409,
                    ErrorCode.OPERATION_NOT_ALLOWED,
                    "Research ticket is not editable in its current lifecycle state",
                    f"{field} cannot be modified while allowedActions.canEdit is false.",
                    precondition_failed="allowedActions.canEdit",
                )
            patch[field] = value

        if "priority" in payload:
            if not editable:
                self._raise_error(
                    409,
                    ErrorCode.OPERATION_NOT_ALLOWED,
                    "Research ticket is not editable in its current lifecycle state",
                    "priority cannot be modified while allowedActions.canEdit is false.",
                    precondition_failed="allowedActions.canEdit",
                )
            p_val = str(payload["priority"] or "").strip().lower()
            if p_val not in {"low", "normal", "high", "critical"}:
                self._raise_error(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "Invalid research ticket priority",
                    "priority must be one of: ['critical', 'high', 'low', 'normal']",
                    precondition_failed="priority",
                )
            patch["priority"] = p_val

        if "status" in payload:
            current_status = str(ticket.get("status") or "").strip().lower()
            next_status = str(payload["status"] or "").strip().lower()
            if next_status not in {"open", "in_progress", "closed", "archived"}:
                self._raise_error(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "Invalid research ticket status",
                    "status must be one of: ['archived', 'closed', 'in_progress', 'open']",
                    precondition_failed="status",
                )
            if next_status != current_status:
                actions = ticket.get("allowedActions") or {}
                if next_status == "closed" and not actions.get("canClose"):
                    self._raise_error(
                        409,
                        ErrorCode.OPERATION_NOT_ALLOWED,
                        "Research ticket cannot be closed in its current state",
                        "allowedActions.canClose is false for this ticket.",
                        precondition_failed="allowedActions.canClose",
                    )
                if next_status == "archived" and not actions.get("canArchive"):
                    self._raise_error(
                        409,
                        ErrorCode.OPERATION_NOT_ALLOWED,
                        "Research ticket cannot be archived in its current state",
                        "allowedActions.canArchive is false for this ticket.",
                        precondition_failed="allowedActions.canArchive",
                    )
                transitions = {
                    "open": {"in_progress", "closed"},
                    "in_progress": {"closed"},
                    "closed": {"archived"},
                    "archived": set(),
                }
                if next_status not in transitions.get(current_status, set()):
                    self._raise_error(
                        409,
                        ErrorCode.OPERATION_NOT_ALLOWED,
                        "Invalid research ticket lifecycle transition",
                        f"Cannot transition research ticket from {current_status} to {next_status}.",
                        precondition_failed="status_transition",
                    )
            patch["status"] = next_status

        if not patch:
            self._raise_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Empty research ticket patch payload",
                "At least one accepted patch field is required.",
                precondition_failed="payload_shape",
            )

        with self._map_port_errors("patch_research_ticket"):
            updated = port.patch_research_ticket(ticket_id, patch=patch, actor_id=actor_id, updated_at=snap)
        if not updated:
            self._raise_error(503, ErrorCode.DEPENDENCY_UNAVAILABLE, "Research ticket store unavailable", "Research ticket update store is unavailable")
        return {key: updated.get(key) for key in ("ticket_id", "status", "updated_at", "allowedActions")}

    def search_research(
        self,
        *,
        query: str,
        match_type: str = "all",
        status: Optional[str] = None,
        date_range: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 25,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_research_search_index"):
            index = port.get_research_search_index()
        if not index:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Search results are unavailable",
                "SEARCH_RESULTS_UNAVAILABLE",
                surfaces={"search_results": "unavailable"},
            )
        with self._map_port_errors("list_research_search_results"):
            records = list(port.list_research_search_results(query=query, match_type=match_type, status=status, date_range=date_range) or [])
        items, next_token = self.page_slice(records, page_token, page_size)
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {"search_results": self._surface("research_search", snapshot_at=snap, has_data=bool(records))}
        meta["index_adapter"] = index
        if hasattr(port, "get_last_governed_search_refs"):
            with self._map_port_errors("get_last_governed_search_refs"):
                governed = port.get_last_governed_search_refs()
            if governed:
                meta["governed_evidence"] = governed
        return {"data": items, "page_info": {"next_page_token": next_token, "total": len(records)}, "meta": meta}

    def get_source_connectors(self, *, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_source_connector_registry"):
            registry = port.get_source_connector_registry() or {}
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {"source_connector_registry": self._surface("source_connectors", snapshot_at=snap, has_data=bool(registry.get("connectors")))}
        meta.update({
            "source": registry.get("source", "missing"),
            "provider_examples": list(registry.get("provider_examples") or []),
            "policy_registry": registry.get("policy_registry"),
        })
        return {"data": list(registry.get("connectors") or []), "meta": meta}

    def get_source_change_proposals(
        self,
        *,
        status: Optional[str] = None,
        proposal_type: Optional[str] = None,
        source_kind: Optional[str] = None,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_source_change_proposals"):
            result = port.get_source_change_proposals(
                status=status,
                proposal_type=proposal_type,
                source_kind=source_kind,
            ) or {}
        records = list(result.get("proposals") or [])
        source = str(result.get("source") or "missing")
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {
            "source_change_proposals": "ok" if source == "service_client" else "unavailable"
        }
        meta["source"] = source
        return {"data": records, "meta": meta}

    # -------------------------------------------------------------------------
    # Experiment Domain Use Cases (BFF-ROUTER-USECASE-CORRECTIVE-001)
    # -------------------------------------------------------------------------

    def _enrich_experiment_with_analyses(self, item: Dict[str, Any], clean_id: str) -> Dict[str, Any]:
        enriched = dict(item)
        analyses = []
        port = self._port()
        if hasattr(port, "list_research_analyses"):
            try:
                with self._map_port_errors("list_research_analyses"):
                    analyses = port.list_research_analyses(experiment_id=clean_id) or []
            except Exception:
                analyses = []
        analysis_ids = []
        analysis_links = []
        for a in analyses:
            if isinstance(a, dict):
                a_id = str(a.get("analysis_id") or a.get("id") or "")
                if a_id:
                    analysis_ids.append(a_id)
                link_item = dict(a)
                if a_id and "detail" not in link_item:
                    link_item["detail"] = f"/bff/research-analyses/{a_id}"
                analysis_links.append(link_item)
        if "analysis_ids" not in enriched:
            enriched["analysis_ids"] = analysis_ids
        if "analysis_links" not in enriched:
            enriched["analysis_links"] = analysis_links
        return enriched

    def require_experiment(self, experiment_id: str) -> Dict[str, Any]:
        clean_id = experiment_id.strip()
        port = self._port()
        try:
            with self._map_port_errors("get_experiment"):
                if hasattr(port, "get_experiment_bff"):
                    item = port.get_experiment_bff(clean_id)
                elif hasattr(port, "get_research_experiment"):
                    item = port.get_research_experiment(clean_id)
                else:
                    item = None
        except ResearchWriteOwnerUnavailableError as exc:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research experiment write owner unavailable",
                str(exc),
            )
        if not item:
            self._raise_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Experiment '{clean_id}' not found",
                f"No experiment exists with id '{clean_id}'",
            )
        return self._enrich_experiment_with_analyses(item, clean_id)

    def list_experiments_bff(
        self,
        *,
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        if hasattr(port, "list_experiments_bff"):
            with self._map_port_errors("list_experiments_bff"):
                raw = port.list_experiments_bff(status=status) or []
            items = list(raw)
        else:
            with self._map_port_errors("list_research_experiments"):
                raw = port.list_research_experiments() or []
            items = _filter_by_status_csv(raw, status)
        surface = self._surface("research_experiments", snapshot_at=snap, has_data=bool(items) or None)
        if surface.get("status") == "unavailable" and not items:
            page_items, next_page_token = [], None
        else:
            page_items, next_page_token = self.page_slice(items, page_token, page_size)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"experiments": surface}
        return {"items": page_items, "page_info": {"next_page_token": next_page_token}, "meta": meta}

    def get_experiment_bff(self, experiment_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        clean_id = experiment_id.strip()
        snap = snapshot_at or self.utc_now()
        experiment = self.require_experiment(clean_id)
        return {"data": experiment, "meta": self.snapshot_meta(snap)}

    def get_experiment_logs(self, experiment_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        clean_id = experiment_id.strip()
        snap = snapshot_at or self.utc_now()
        self.require_experiment(clean_id)
        port = self._port()
        if hasattr(port, "get_experiment_logs"):
            with self._map_port_errors("get_experiment_logs"):
                logs = port.get_experiment_logs(clean_id) or []
        else:
            logs = []
        return {"experiment_id": clean_id, "logs": logs, "meta": self.snapshot_meta(snap)}

    def get_experiment_metrics(self, experiment_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        clean_id = experiment_id.strip()
        snap = snapshot_at or self.utc_now()
        self.require_experiment(clean_id)
        port = self._port()
        if hasattr(port, "get_experiment_metrics"):
            with self._map_port_errors("get_experiment_metrics"):
                metrics = port.get_experiment_metrics(clean_id) or {}
        else:
            metrics = {}
        return {"experiment_id": clean_id, "metrics": metrics, "meta": self.snapshot_meta(snap)}

    def get_experiment_artifacts(self, experiment_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        clean_id = experiment_id.strip()
        snap = snapshot_at or self.utc_now()
        self.require_experiment(clean_id)
        port = self._port()
        if hasattr(port, "get_experiment_artifacts"):
            with self._map_port_errors("get_experiment_artifacts"):
                artifacts = port.get_experiment_artifacts(clean_id) or []
        else:
            artifacts = []
        return {"experiment_id": clean_id, "artifacts": artifacts, "meta": self.snapshot_meta(snap)}

    def list_research_experiments_bff(
        self,
        *,
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        if hasattr(port, "list_research_experiments"):
            try:
                with self._map_port_errors("list_research_experiments"):
                    all_items = port.list_research_experiments(status=status)
            except TypeError:
                with self._map_port_errors("list_research_experiments"):
                    raw = port.list_research_experiments()
                all_items = _filter_by_status_csv(raw, status)
        elif hasattr(port, "list_experiments_bff"):
            with self._map_port_errors("list_experiments_bff"):
                raw = port.list_experiments_bff(status=status) or []
            all_items = list(raw)
        else:
            all_items = []
        surface = self._surface("research_experiments", snapshot_at=snap, has_data=bool(all_items) or None)
        page_items, next_page_token = self.page_slice(all_items, page_token, page_size)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"research_experiments": surface}
        return {
            "data": page_items,
            "items": page_items,
            "page_info": {"next_page_token": next_page_token, "total": len(all_items)},
            "meta": meta,
        }

    def get_research_experiment_bff(self, experiment_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        clean_id = experiment_id.strip()
        snap = snapshot_at or self.utc_now()
        port = self._port()
        if hasattr(port, "get_research_experiment"):
            with self._map_port_errors("get_research_experiment"):
                experiment = port.get_research_experiment(clean_id)
        else:
            experiment = self.require_experiment(clean_id)
        if not experiment:
            self._raise_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Experiment '{clean_id}' not found",
                f"No experiment exists with id '{clean_id}'",
            )
        experiment = self._enrich_experiment_with_analyses(experiment, clean_id)
        surface = self._surface("research_experiments", snapshot_at=snap, has_data=bool(experiment) or None)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"research_experiment_detail": surface}
        return {"data": experiment, "meta": meta}

    def create_experiment(
        self,
        payload: Dict[str, Any],
        actor_id: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        req_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        if idempotency_key:
            existing = self._experiment_idempotency.get(idempotency_key)
            if existing is not None:
                if existing.get("hash") != req_hash:
                    self._raise_error(
                        409,
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        "Idempotency key was already used with a different payload",
                        f"Key {idempotency_key!r} is bound to a different request hash",
                        precondition_failed="idempotency_conflict",
                        suggestion="Use a new Idempotency-Key or resubmit the original payload unchanged",
                    )
                return existing["result"]

        name = str(payload.get("name") or payload.get("experiment_name") or "").strip()
        if not name:
            self._raise_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "name is required",
                "Experiment name must be a non-empty string",
                precondition_failed="name",
            )
        port = self._port()
        try:
            with self._map_port_errors("create_experiment"):
                if hasattr(port, "create_experiment_bff"):
                    result = port.create_experiment_bff(
                        name=name,
                        actor_id=actor_id,
                        created_at=self.utc_now(),
                        params=payload,
                    )
                else:
                    result = port.create_research_experiment(
                        ticket_id=str(payload.get("ticket_id") or ""),
                        experiment_name=name,
                        strategy_selector=payload.get("strategy_selector") or {},
                        parameter_set=payload.get("parameter_set") or {},
                        run_config=payload.get("run_config") or {},
                        launch_context=payload.get("launch_context") or {"actor_id": actor_id},
                        queued_at=self.utc_now(),
                    )
        except ResearchWriteOwnerUnavailableError as exc:
            self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Research experiment write owner unavailable",
                str(exc),
            )
        if idempotency_key:
            self._experiment_idempotency[idempotency_key] = {"hash": req_hash, "result": result}
        return result

    def launch_experiment(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        port = self._port()
        with self._map_port_errors("create_research_experiment"):
            experiment = port.create_research_experiment(
                ticket_id=payload["ticket_id"],
                experiment_name=payload["experiment_name"],
                strategy_selector=payload["strategy_selector"],
                parameter_set=payload["parameter_set"],
                run_config=payload["run_config"],
                launch_context=payload["launch_context"],
            )
        experiment_id = str(experiment.get("experiment_id") or "")
        return {
            "experiment_id": experiment_id,
            "ticket_id": experiment.get("ticket_id"),
            "status": experiment.get("status"),
            "queued_at": experiment.get("queued_at"),
            "allowedActions": {"canCancel": True},
            "links": {
                "self": f"/api/v1/experiments/{experiment_id}",
                "workbench_detail": f"/research/experiments/{experiment_id}",
            },
        }

    def list_experiments_api(
        self,
        *,
        ticket_id: Optional[str] = None,
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("list_research_experiments"):
            records = list(port.list_research_experiments(ticket_id=ticket_id, status=status) or [])
        surface_state = self.legacy_experiment_surface_state(snapshot_at=snap, has_data=bool(records))
        if surface_state == "unavailable":
            items, next_token, total = [], None, 0
        else:
            page_items, next_token = self.page_slice(records, page_token, page_size)
            items = []
            for record in page_items:
                item = dict(record)
                experiment_ref = str(item.get("experiment_id") or "")
                item["links"] = {
                    "self": f"/api/v1/experiments/{experiment_ref}",
                    "workbench_detail": f"/research/experiments/{experiment_ref}",
                }
                item["allowedActions"] = {
                    "canCancel": bool((item.get("allowedActions") or {}).get("canCancel", False)),
                }
                items.append(item)
            total = len(records)
        meta = self.snapshot_meta(snap)
        meta["surfaces"] = {"experiment_history": surface_state}
        return {"data": items, "page_info": {"next_page_token": next_token, "total": total}, "meta": meta}

    def get_experiment_api(self, experiment_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_research_experiment"):
            experiment = port.get_research_experiment(experiment_id)
        if not experiment:
            self._not_found("Experiment", experiment_id)
        payload = dict(experiment)
        ticket_id = str(payload.get("ticket_id") or "")
        payload["links"] = {
            "self": f"/api/v1/experiments/{experiment_id}",
            "workbench_detail": f"/research/experiments/{experiment_id}",
            "linked_ticket_detail": f"/research/tickets/{ticket_id}",
        }
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {"experiment_status": self._surface("research_experiments", snapshot_at=snap, has_data=True)}
        payload["meta"] = meta
        return payload

    def cancel_experiment_api(self, experiment_id: str, reason: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_research_experiment"):
            experiment = port.get_research_experiment(experiment_id)
        if not experiment:
            self._not_found("Experiment", experiment_id)
        if str(experiment.get("status") or "") not in {"queued", "running"}:
            self._raise_error(
                409,
                ErrorCode.OPERATION_NOT_ALLOWED,
                "Experiment cannot be canceled",
                f"Experiment {experiment_id} is in terminal state '{experiment.get('status')}' and cannot be canceled",
            )
        with self._map_port_errors("cancel_research_experiment"):
            canceled = port.cancel_research_experiment(
                experiment_id,
                completed_at=snap,
            )
        if not canceled:
            self._raise_error(409, ErrorCode.OPERATION_NOT_ALLOWED, "Experiment cancel rejected", "Experiment could not be canceled")
        return {
            "experiment_id": experiment_id,
            "status": canceled.get("status"),
            "completed_at": canceled.get("completed_at"),
            "allowedActions": {"canCancel": False},
        }

    def legacy_experiment_surface_state(self, *, snapshot_at: str, has_data: bool) -> str:
        port = self._port()
        source_fn = getattr(port, "dataset_source", None)
        source = str(source_fn("research_experiments") or "missing") if callable(source_fn) else "missing"
        if source == "missing" and has_data:
            source = "bff_local"
        if self.dataset_surface_status is not None:
            surface = self.dataset_surface_status(
                "research_experiments",
                snapshot_at=snapshot_at,
                source=source,
                has_data=has_data,
            )
            if isinstance(surface, str):
                return surface
            status = str((surface or {}).get("status") or "")
            if status == "unavailable" or source == "missing":
                return "unavailable"
            if status == "degraded" or (surface or {}).get("source") == "local_snapshot":
                return "degraded"
            return "ok"
        if source == "missing" or not has_data:
            return "unavailable"
        return "ok"

    # -------------------------------------------------------------------------
    # Artifact Domain Use Cases (BFF-ROUTER-USECASE-CORRECTIVE-001)
    # -------------------------------------------------------------------------

    def list_artifacts_legacy(
        self,
        *,
        experiment_id: Optional[str] = None,
        ticket_id: Optional[str] = None,
        lineage_id: Optional[str] = None,
        status: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        snapshot_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        try:
            with self._map_port_errors("list_research_artifacts"):
                records = list(port.list_research_artifacts(
                    experiment_id=experiment_id,
                    ticket_id=ticket_id,
                    lineage_id=lineage_id,
                    status=status,
                ) or [])
        except TypeError:
            with self._map_port_errors("list_research_artifacts"):
                records = list(port.list_research_artifacts(status=status) or [])
        records = _filter_legacy_artifacts(
            records,
            experiment_id=experiment_id,
            ticket_id=ticket_id,
            lineage_id=lineage_id,
            status=status,
        )
        items, next_token = self.page_slice(records, page_token, page_size)
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {"artifact_list": self._surface("research_artifacts", snapshot_at=snap, has_data=bool(records))}
        return {"artifacts": items, "next_page_token": next_token, "total_count": len(records), "meta": meta}

    def get_artifact_legacy(self, artifact_id: str, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self.utc_now()
        port = self._port()
        with self._map_port_errors("get_research_artifact"):
            artifact = port.get_research_artifact(artifact_id)
        if not artifact:
            self._not_found("Artifact", artifact_id)
        payload = dict(artifact)
        meta = dict(self.snapshot_meta(snap))
        meta["surfaces"] = {"artifact_detail": self._surface("research_artifacts", snapshot_at=snap, has_data=True)}
        payload["meta"] = meta
        return payload

    def patch_artifact_immutable(self, artifact_id: str) -> None:
        port = self._port()
        with self._map_port_errors("get_research_artifact"):
            has_artifact = bool(port.get_research_artifact(artifact_id))
        if not has_artifact:
            self._not_found("Artifact", artifact_id)
        self._raise_error(
            409,
            ErrorCode.OPERATION_NOT_ALLOWED,
            "Research artifacts are immutable",
            "Use the owning artifact pipeline; the generic BFF patch alias has no typed replacement",
        )

