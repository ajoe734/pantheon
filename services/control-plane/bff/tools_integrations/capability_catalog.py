"""Read-only code catalogs shared by integration and persona routes.

No broker calls, usage telemetry, jobs or persistent state. Stored catalog
metadata remains readable; code-owned IDs always keep their runtime contract.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Iterable, Mapping

from integrations.openclaw.persona_agent_sync import (
    PERSONA_AGENT_TOOL_PROFILE,
    PERSONA_BROKERED_TOOLS,
    PERSONA_CAPABILITY_SNAPSHOT_TOOL,
    PERSONA_MEMORY_RECALL_TOOL,
    PERSONA_MENTAL_MODEL_READ_TOOL,
    PERSONA_PROPOSAL_TOOL,
)
from ..core.owner_reads import shared_persona_directory_list


# Caller paths are explicit, reviewed production wiring, verified against imports
# and package discovery in test_risk_runtime_capability.py (never scanned per GET).
AGORA_SKILLS = {
    "trading_room_workspace": (
        "Prepare the shared trading-room workspace and its discussion context.",
        "services/control-plane/bff/agora/trading_room/routes/common.py",
    ),
    "expert_consult": ("Prepare a scoped expert consultation with privacy controls.", None),
    "result_synthesis": ("Combine consultation results while preserving disagreements.", None),
    "strategy_completeness": ("Check whether a strategy specification is complete.", None),
}


def persona_directory(store: Any) -> tuple[list[dict], bool]:
    """Read the request-shared directory; missing owners must not look healthy."""
    try:
        records = list(shared_persona_directory_list(store, store.list_personas))
        source_of = getattr(store, "dataset_source", None)
        if callable(source_of) and str(source_of("personas") or "").lower() in {
            "", "missing", "unavailable", "unknown", "unconfigured",
        }:
            return [], False
        return records, True
    except Exception:
        return [], False


def uses_persona_agent_profile(persona: Mapping[str, Any]) -> bool:
    # Import after catalog initialization: personas.__init__ loads its service,
    # which consumes this same catalog when integrations is imported first.
    from ..personas.fleet_classification import classify_persona_list_scope, classify_persona_purpose

    return (
        classify_persona_list_scope(persona) == "current"
        and classify_persona_purpose(persona)[0] == "trading"
    )


def denied_tools() -> dict:
    return deepcopy({key: PERSONA_AGENT_TOOL_PROFILE[key] for key in ("deny", "exec")})


def _merge(records: Iterable[dict], code_records: Iterable[dict], id_key: str) -> list[dict]:
    by_id = {str(row.get(id_key) or row.get("id")): dict(row) for row in records}
    by_id.update({row["id"]: row for row in code_records})
    return list(by_id.values())


def tool_records(store: Any = None, *, stored_records: Iterable[dict] = ()) -> list[dict]:
    personas, available = persona_directory(store)
    used_by = sum(uses_persona_agent_profile(p) for p in personas) if available else None
    descriptions = {
        "read": "Read files available within the persona gateway workspace.",
        PERSONA_MEMORY_RECALL_TOOL: "Recall the persona's permitted memory through the adapter.",
        PERSONA_MENTAL_MODEL_READ_TOOL: "Read the persona's standing questions and mental model.",
        PERSONA_CAPABILITY_SNAPSHOT_TOOL: (
            "Read the session-bound capability snapshot (effective, requestable, unknown/degraded)."
        ),
        PERSONA_PROPOSAL_TOOL: "Record a proposal for owner review; never apply it or place an order.",
    }
    rows = []
    for tool_id in PERSONA_AGENT_TOOL_PROFILE["allow"]:
        proposal = tool_id == PERSONA_PROPOSAL_TOOL
        rows.append({
            "id": tool_id, "tool_id": tool_id, "name": tool_id,
            "description": descriptions[tool_id],
            "category": "brokered_persona_tool" if tool_id in PERSONA_BROKERED_TOOLS else "gateway_builtin",
            "side_effect": "records_proposal_never_applied" if proposal else "read_only",
            "risk": "medium" if proposal else "low", "status": "active", "usedBy": used_by,
        })
    return _merge(stored_records, rows, "tool_id")


def skill_records(*, stored_records: Iterable[dict] = ()) -> list[dict]:
    return _merge(stored_records, ({
        "id": skill_id, "skill_id": skill_id, "name": skill_id,
        "description": description, "caller": caller,
        "status": "active" if caller else "dormant",
    } for skill_id, (description, caller) in AGORA_SKILLS.items()), "skill_id")


def catalog_meta(dataset: str, surface: str, *, snapshot_at: str, total: int | None = None,
                 source: str = "code_catalog") -> dict:
    meta = {"snapshot_at": snapshot_at, "source": source, "surfaces": {
        surface: {"status": "ok", "source": source, "dataset": dataset, "snapshot_at": snapshot_at},
    }}
    if total is not None:
        meta["total"] = total
    if dataset == "tools" or source == "persona_agent_tool_profile":
        meta["denied_tools"] = denied_tools()
    return meta
