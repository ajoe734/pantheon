"""P2-C StrategySpec registry enforcement proof (PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3).

The earlier P2-C probe read ``/health`` and ``/capabilities`` and proved nothing about P2-C. This drives the
REAL canonical-registry enforcement (``fetch_registry_strategy_spec_entry`` / ``_registry_approved_spec``)
against the live Registry owner from the research-orchestrator container:
  * a forged StrategySpec id must be refused ``strategy_spec_not_approved`` BY the registry (404 -> 403);
    a reachability failure (``strategy_spec_registry_unavailable``) is a FAILURE, not a pass;
  * when an approved spec id is supplied it must resolve for its own tenant and be refused for another
    tenant, and tampered checksum / strategy_spec claims must be refused ``strategy_spec_registry_mismatch``.
"""
from __future__ import annotations

import uuid
from typing import Any, Callable, Mapping


def _code(exc: BaseException) -> str:
    return str(getattr(exc, "code", "") or getattr(exc, "reason", "") or "")


def verify_registry_enforcement(
    *,
    fetch: Callable[[str], Mapping[str, Any]],
    resolve: Callable[..., Any],
    tenant_id: str,
    approved_spec_id: str | None = None,
    forged_id: str | None = None,
) -> dict[str, Any]:
    failures: list[str] = []
    report: dict[str, Any] = {"probe": "persona-research-authority-readback", "passed": False,
                              "forged_refused": False, "approved_path": "not_exercised", "failures": failures}
    forged = forged_id or f"strategy-spec-forged-{uuid.uuid4().hex[:12]}"
    try:
        fetch(forged)
        failures.append("forged_strategy_spec_not_refused")
    except Exception as exc:  # noqa: BLE001
        code = _code(exc)
        if code == "strategy_spec_not_approved":
            report["forged_refused"] = True
        elif code == "strategy_spec_registry_unavailable":
            failures.append("registry_unreachable_cannot_prove_enforcement")
        else:
            failures.append(f"forged_refusal_wrong_reason:{code or type(exc).__name__}")
    if approved_spec_id:
        report["approved_path"] = "exercised"
        try:
            spec, approval = resolve(approved_spec_id, tenant_id=tenant_id, claimed={})
        except Exception as exc:  # noqa: BLE001
            failures.append(f"approved_spec_not_resolved:{_code(exc) or type(exc).__name__}")
        else:
            try:
                resolve(approved_spec_id, tenant_id=f"{tenant_id}-other", claimed={})
                failures.append("cross_tenant_resolution_not_refused")
            except Exception as exc:  # noqa: BLE001
                if _code(exc) != "strategy_spec_not_approved":
                    failures.append(f"cross_tenant_wrong_reason:{_code(exc) or type(exc).__name__}")
            for label, claimed in (
                ("tampered_checksum", {"checksum": "0" * 64}),
                ("tampered_approval_decision", {"approval_decision_id": "forged-decision"}),
                ("tampered_strategy_spec", {"strategy_spec": {**dict(spec), "forged": True}}),
            ):
                try:
                    resolve(approved_spec_id, tenant_id=tenant_id, claimed=claimed)
                    failures.append(f"{label}_not_refused")
                except Exception as exc:  # noqa: BLE001
                    if _code(exc) != "strategy_spec_registry_mismatch":
                        failures.append(f"{label}_wrong_reason:{_code(exc) or type(exc).__name__}")
            if not approval.get("checksum"):
                failures.append("approved_spec_missing_registry_checksum")
    report["passed"] = not failures
    return report
