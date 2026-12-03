"""Persona Trade Journal BFF projection and governed-command facade."""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, urlencode

from .command_adapters.base import ActionUnavailableError, bound_tenant

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse

def _err(status: int, code: str, message: str, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, "retryable": retryable}})


def _allowed(identity: Any, persona_id: str) -> bool:
    if "admin" in identity.roles:
        return True
    scoped = identity.claims.get("persona_ids", identity.claims.get("personaIds"))
    return scoped is None or (isinstance(scoped, list) and persona_id in scoped)


def _ensure_persona_readable(identity: Any, persona_id: str) -> None:
    """Persona-service owner rule for the journal reads; an unlisted persona stays the owner's answer."""
    from .personas.routes.detail import _lazy_viewer_user_id
    from .personas.service import _ensure_persona_exists, utc_now

    _ensure_persona_exists(
        persona_id, viewer_user_id=_lazy_viewer_user_id(identity, utc_now), require_exists=False
    )


def _mask(value: Any, identity: Any) -> Any:
    if {"operator", "approver", "admin", "reviewer"}.intersection(identity.roles):
        return value
    sensitive = {"account", "account_id", "accountId", "broker_account", "brokerAccount"}
    if isinstance(value, dict):
        return {k: ("***" if k in sensitive else _mask(v, identity)) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask(v, identity) for v in value]
    return value


def _episode_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """Adapt canonical projection names without inventing missing measures."""
    if not isinstance(row.get("coverage", {}), Mapping):
        raise ValueError("invalid projection coverage")
    if isinstance(row.get("invalidation_conditions"), list) and not all(isinstance(item, str) for item in row["invalidation_conditions"]):
        raise ValueError("invalid projection invalidation conditions")
    result = dict(row)
    for target, source in {"requested_qty": "requested_quantity", "filled_qty": "filled_quantity",
                           "remaining_qty": "remaining_quantity", "return": "return_percent",
                           "holding_duration": "holding_duration_seconds"}.items():
        if source in row:
            result[target] = row[source]
    if isinstance(row.get("rejects"), list):
        result["rejects"] = len(row["rejects"])
    if isinstance(row.get("invalidation_conditions"), list):
        result["invalidation_conditions"] = "\n".join(row["invalidation_conditions"])
    if isinstance(row.get("coverage"), Mapping) and "state" in row["coverage"]:
        result["coverage"] = {"telemetry": dict(row["coverage"])}
    return result


def _reflection_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """Translate persisted owner field names to the existing browser DTO."""
    if not all(isinstance(row.get(key), str) for key in ("reflection_id", "trigger")):
        raise ValueError("invalid reflection identity")
    if not isinstance(row.get("mistakes"), list) or not all(isinstance(item, str) for item in row["mistakes"]):
        raise ValueError("invalid reflection mistakes")
    for key in ("counterfactuals", "lesson_candidates"):
        if not isinstance(row.get(key), list) or not all(isinstance(item, Mapping) for item in row[key]):
            raise ValueError("invalid reflection evidence")
    return {
        **row,
        "prompt_version": row.get("prompt_version", row.get("version")),
        "counterfactuals": [
            {**item, "action": item.get("action", item.get("alternative_action")),
             "impact": item.get("impact", item.get("estimated_impact")),
             "assumption": item.get("assumption", item.get("assumptions"))}
            for item in row.get("counterfactuals", [])
        ],
        "lesson_candidates": [
            {**item, "id": item.get("lesson_candidate_id") or item.get("id")}
            for item in row.get("lesson_candidates", [])
        ],
    }


def _memory_base() -> str:
    return (os.getenv("PANTHEON_MEMORY_API_URL") or os.getenv("PANTHEON_MEMORY_SERVICE_URL") or os.getenv("MEMORY_URL") or "").strip().rstrip("/")


def _governance_base() -> str:
    return (
        os.getenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_SERVICE_URL")
        or ""
    ).strip().rstrip("/")


_GOVERNANCE_APPROVALS_MAX_ROWS = 256
_GOVERNANCE_APPROVALS_MAX_BYTES = 262_144
_GOVERNANCE_APPROVALS_MAX_TARGETS_PER_CALL = 64
_GOVERNANCE_APPROVALS_MAX_TARGETS_PER_PAGE = 256


def _read_bounded(stream: Any, max_bytes: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    return data[:max_bytes], len(data) > max_bytes


def _read_lesson_governance_approvals(
    tenant: str,
    authorization: str | None,
    *,
    persona_id: str | None = None,
    targets: list[tuple[str, str]] | None = None,
    max_rows: int = _GOVERNANCE_APPROVALS_MAX_ROWS,
    max_bytes: int = _GOVERNANCE_APPROVALS_MAX_BYTES,
) -> tuple[list[dict[str, Any]], str]:
    """Bounded Governance list scoped to the displayed page's exact candidate/version set."""
    base = _governance_base()
    if not base:
        return [], "governance_owner_unconfigured"
    if not authorization or not authorization.strip():
        return [], "governance_owner_http_401"
    from services.governance.approval_authority import ApprovalEvidence, NoOwnerRedirect
    from services.persona.lesson_governance import TRADE_LESSON_APPROVAL_TARGET_TYPE

    clean_targets: list[tuple[str, str]] = []
    seen_targets: set[tuple[str, str]] = set()
    for raw_pair in targets or []:
        tid = str(raw_pair[0] or "").strip()
        tver = str(raw_pair[1] or "").strip() if len(raw_pair) > 1 else ""
        if tid and (tid, tver) not in seen_targets:
            seen_targets.add((tid, tver))
            clean_targets.append((tid, tver))
    if not clean_targets:
        return [], ""
    if len(clean_targets) > _GOVERNANCE_APPROVALS_MAX_TARGETS_PER_PAGE:
        return [], "governance_approvals_target_limit_exceeded"

    bounded_rows = max(1, int(max_rows))
    bounded_bytes = max(1, int(max_bytes))
    opener = urllib_request.build_opener(NoOwnerRedirect())
    validated: list[dict[str, Any]] = []
    seen_decision_ids: set[str] = set()

    for start in range(0, len(clean_targets), _GOVERNANCE_APPROVALS_MAX_TARGETS_PER_CALL):
        chunk = clean_targets[start : start + _GOVERNANCE_APPROVALS_MAX_TARGETS_PER_CALL]
        chunk_ids = sorted({tid for tid, _ in chunk})
        all_versioned = all(bool(tver) for _, tver in chunk)
        query_params: list[tuple[str, str]] = [
            ("target_type", TRADE_LESSON_APPROVAL_TARGET_TYPE),
        ]
        if persona_id and persona_id.strip():
            query_params.append(("persona_id", persona_id.strip()))
        for tid in chunk_ids:
            query_params.append(("target_id", tid))
        if all_versioned:
            for tver in sorted({tver for _, tver in chunk}):
                query_params.append(("target_version", tver))
            for tid, tver in sorted(chunk):
                query_params.append(("target_ref", f"{tid}@{tver}"))
        query_params.append(("limit", str(bounded_rows)))

        url = f"{base}/api/governance/approvals?{urlencode(query_params)}"
        req = urllib_request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": authorization,
                "X-Tenant-Id": tenant,
            },
            method="GET",
        )
        try:
            with opener.open(req, timeout=5) as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    return [], "governance_owner_unavailable"
                raw_bytes, exceeded_bytes = _read_bounded(response, bounded_bytes)
                if exceeded_bytes:
                    return [], "governance_approvals_response_too_large"
                truncated_header = str(response.headers.get("X-Pantheon-Approvals-Truncated") or "").strip().lower()
                if truncated_header == "true":
                    return [], "governance_approvals_row_limit_exceeded"
                raw = json.loads(raw_bytes.decode("utf-8"))
        except urllib_error.HTTPError as exc:
            return [], f"governance_owner_http_{exc.code}"
        except (OSError, ValueError, RuntimeError):
            return [], "governance_owner_unavailable"
        if not isinstance(raw, list):
            return [], "invalid_governance_approvals_payload"
        if len(raw) > bounded_rows:
            return [], "governance_approvals_row_limit_exceeded"

        chunk_id_set = set(chunk_ids)
        chunk_pair_set = set(chunk) if all_versioned else set()
        for item in raw:
            if not isinstance(item, Mapping):
                return [], "invalid_governance_approvals_payload"
            if item.get("tenant_id") != tenant or item.get("target_type") != TRADE_LESSON_APPROVAL_TARGET_TYPE:
                return [], "invalid_governance_approval_scope"
            item_tid = str(item.get("target_id") or "").strip()
            item_tver = str(item.get("target_version") or "").strip()
            if item_tid not in chunk_id_set or (all_versioned and (item_tid, item_tver) not in chunk_pair_set):
                # Ignore unrelated same-tenant history rows (e.g. from an unfiltering stub) without
                # validating or retaining them so a malformed unrelated row cannot break displayed candidates.
                continue
            try:
                evidence = ApprovalEvidence.model_validate(dict(item))
            except ValueError:
                return [], "invalid_governance_approvals_payload"
            if evidence.decision_id not in seen_decision_ids:
                seen_decision_ids.add(evidence.decision_id)
                validated.append(evidence.model_dump())
                if len(validated) > bounded_rows:
                    return [], "governance_approvals_row_limit_exceeded"
    return validated, ""


def _caller_authorization(request: Request) -> str | None:
    return request.headers.get("Authorization") or (
        f"Bearer {request.cookies['pantheon_session']}" if request.cookies.get("pantheon_session") else None
    )


def _governance_review_placeholder(
    *,
    required: bool | None,
    status: str,
    target_id: Any,
    target_version: Any,
    reason: str | None,
    endorsement_ready: bool = False,
) -> dict[str, Any]:
    return {
        "required": required,
        "status": status,
        "source": "governance_approvals",
        "decision_id": None,
        "decision_state": None,
        "decision": None,
        "target_type": "trade_lesson_candidate",
        "target_id": target_id,
        "target_version": target_version,
        "risk_level": None,
        "actor_id": None,
        "actor_role": None,
        "created_at": None,
        "decided_at": None,
        "expires_at": None,
        "version": None,
        "endorsement_ready": endorsement_ready,
        "reason": reason,
    }


def _enrich_lesson_reviews(page: list[dict[str, Any]], persona_id: str, tenant: str, authorization: str | None) -> None:
    """One scoped Memory list and at most one scoped Governance list per nonempty page.

    Reflection state describes the reflection, not all of its siblings. Only
    exact candidate identities get the owner's current state, receipt and
    Governance approval decision reference/status.
    """
    if not any(row["lesson_candidates"] for row in page):
        return
    from services.persona.lesson_governance import (
        requires_governance_approval,
        select_candidate_governance_decision,
    )

    current: dict[str, Mapping[str, Any]] = {}
    reason = "memory_owner_unconfigured"
    if _memory_base():
        try:
            status, body = _http_call(
                f"{_memory_base()}/api/memory/trade-lessons?{urlencode({'persona_id': persona_id})}",
                None, {"Authorization": authorization or "", "X-Tenant-Id": tenant}, method="GET",
            )
            if status != 200:
                raise ValueError(f"memory_owner_http_{status}")
            candidates = body.get("candidates")
            if not isinstance(candidates, list):
                raise ValueError("invalid_memory_candidates")
            for candidate in candidates:
                if (not isinstance(candidate, Mapping) or candidate.get("tenant_id") != tenant
                        or candidate.get("persona_id") != persona_id
                        or not isinstance(candidate.get("lesson_candidate_id"), str)
                        or not candidate["lesson_candidate_id"]
                        or candidate["lesson_candidate_id"] in current
                        or not isinstance(candidate.get("review_state"), str)
                        or candidate["review_state"] not in {
                            "proposed", "pending_review", "endorsed", "rejected", "quarantined", "expired", "merged"}
                        or (candidate.get("receipt") is not None and not isinstance(candidate["receipt"], Mapping))):
                    raise ValueError("invalid_memory_candidate_scope_or_evidence")
                current[candidate["lesson_candidate_id"]] = candidate
            reason = ""
        except (RuntimeError, ValueError) as exc:
            current = {}
            reason = str(exc) if isinstance(exc, ValueError) else "memory_owner_unavailable"

    sensitive_targets: list[tuple[str, str]] = []
    seen_targets: set[tuple[str, str]] = set()
    for row in page:
        for candidate in row["lesson_candidates"]:
            cid = candidate.get("id")
            owner = current.get(cid) if isinstance(cid, str) else None
            if owner is not None and requires_governance_approval(owner):
                pair = (
                    str(owner["lesson_candidate_id"]).strip(),
                    str(owner.get("reflection_version") or "").strip(),
                )
                if pair[0] and pair not in seen_targets:
                    seen_targets.add(pair)
                    sensitive_targets.append(pair)
    gov_decisions: list[dict[str, Any]] = []
    gov_reason = ""
    if sensitive_targets:
        gov_decisions, gov_reason = _read_lesson_governance_approvals(
            tenant,
            authorization,
            persona_id=persona_id,
            targets=sensitive_targets,
        )

    for row in page:
        for candidate in row["lesson_candidates"]:
            candidate_id = candidate.get("id")
            owner = current.get(candidate_id) if isinstance(candidate_id, str) else None
            candidate["review_state"] = owner["review_state"] if owner else "unknown"
            candidate["receipt"] = owner.get("receipt") if owner else None
            candidate["memory_review"] = {
                "status": "unavailable" if reason else ("ok" if owner else "unknown"),
                "source": "memory_trade_lessons",
                "reason": reason or (None if owner else "candidate_not_found"),
            }
            if owner is None:
                candidate["governance_review"] = _governance_review_placeholder(
                    required=None,
                    status="unknown",
                    target_id=candidate_id,
                    target_version=candidate.get("reflection_version"),
                    reason=reason or "candidate_not_found",
                )
            else:
                if owner.get("reflection_version") is not None:
                    candidate["reflection_version"] = owner["reflection_version"]
                if owner.get("target_env") is not None:
                    candidate["target_env"] = owner["target_env"]
                if not requires_governance_approval(owner):
                    candidate["governance_review"] = _governance_review_placeholder(
                        required=False,
                        status="not_required",
                        target_id=owner["lesson_candidate_id"],
                        target_version=owner.get("reflection_version"),
                        reason=None,
                        endorsement_ready=True,
                    )
                elif gov_reason:
                    gov_status = (
                        "unconfigured"
                        if gov_reason == "governance_owner_unconfigured"
                        else ("unauthorized" if gov_reason in {"governance_owner_http_401", "governance_owner_http_403"} else "unavailable")
                    )
                    candidate["governance_review"] = _governance_review_placeholder(
                        required=True,
                        status=gov_status,
                        target_id=owner["lesson_candidate_id"],
                        target_version=owner.get("reflection_version"),
                        reason=gov_reason,
                    )
                else:
                    summary, _, _ = select_candidate_governance_decision(owner, gov_decisions)
                    candidate["governance_review"] = summary


def _decode_command_owner_body(raw: bytes) -> dict[str, Any]:
    try:
        decoded = json.loads(raw)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("command owner returned invalid JSON") from exc
    if not isinstance(decoded, Mapping):
        raise RuntimeError("command owner returned a non-object body")
    return dict(decoded)


def _http_call(url: str, data: dict[str, Any] | None, headers: dict[str, str], method: str = "POST") -> tuple[int, dict[str, Any]]:
    req = urllib_request.Request(url, data=json.dumps(data).encode("utf-8") if data is not None else None, headers=headers, method=method)
    try:
        with urllib_request.urlopen(req, timeout=5) as r: return r.status, _decode_command_owner_body(r.read())
    except urllib_error.HTTPError as e:
        try:
            return e.code, _decode_command_owner_body(e.read())
        except RuntimeError as decode_error:
            raise RuntimeError("command owner returned an invalid error response") from decode_error
    except (OSError, RuntimeError) as exc:
        raise RuntimeError("command owner is unavailable") from exc


def read_context_episode(episode_id: str, authorization: str | None, tenant_id: str, *, required: bool = False) -> dict[str, Any] | None:
    """Read one canonical context artifact, never a BFF projection file.

    Absence of this optional owner preserves Governance journal resolution;
    a focused Persona journal source instead requires Telemetry availability.
    A configured owner's rejection/outage must never become a fallback read.
    """
    base = os.getenv("PANTHEON_TELEMETRY_API_URL", "").strip().rstrip("/")
    if not base:
        if required:
            raise RuntimeError("Telemetry context owner is not configured")
        return None
    tenant = bound_tenant({}, tenant_id, authorization)
    status, row = _http_call(
        f"{base}/api/telemetry/trade-episodes/{quote(episode_id, safe='')}", None,
        {"Authorization": authorization or "", "X-Tenant-Id": tenant}, method="GET",
    )
    if status == 404:
        return None
    if status != 200:
        raise ActionUnavailableError("Telemetry context read rejected", error_code="DEPENDENCY_UNAVAILABLE", downstream_status=status)
    if not isinstance(row, Mapping) or row.get("tenant_id") != tenant or row.get("trade_episode_id") != episode_id:
        raise RuntimeError("Telemetry context owner returned an invalid scope")
    return dict(row)


def read_persona_operating_episodes(
    persona_id: str,
    authorization: str | None,
    tenant_id: str,
    *,
    limit: int = 5,
    evidence_cutoff: str | None = None,
) -> dict[str, Any]:
    """Read bounded recent trade episodes for one Persona from the Telemetry owner.

    Enforces strict tenant_id and persona_id isolation, bounds ID lists, and
    never treats an unconfigured or failing Telemetry owner as proof that no
    trades exist.
    """
    clean_persona_id = str(persona_id or "").strip()
    clean_tenant_id = str(tenant_id or "").strip()
    bounded_limit = max(1, min(int(limit or 5), 10))
    if not clean_persona_id or not clean_tenant_id:
        return {
            "status": "unavailable",
            "reason": "persona_or_tenant_missing",
            "source": "telemetry_trade_episodes",
            "tenant_id": clean_tenant_id or None,
            "persona_id": clean_persona_id or None,
            "episode_count": None,
            "episodes": [],
            "position_snapshot_refs": [],
            "order_ids": [],
            "fill_ids": [],
            "not_provided_fields": ["trade_episodes"],
        }
    if authorization:
        from .command_adapters.base import _token_tenants

        primary_tok, allowed_tok = _token_tenants(authorization)
        if primary_tok is not None or allowed_tok:
            try:
                tenant = bound_tenant({}, clean_tenant_id, authorization)
            except Exception:
                return {
                    "status": "unavailable",
                    "reason": "tenant_binding_rejected",
                    "source": "telemetry_trade_episodes",
                    "tenant_id": clean_tenant_id,
                    "persona_id": clean_persona_id,
                    "episode_count": None,
                    "episodes": [],
                    "position_snapshot_refs": [],
                    "order_ids": [],
                    "fill_ids": [],
                    "not_provided_fields": ["trade_episodes"],
                }
        else:
            tenant = clean_tenant_id
    else:
        tenant = clean_tenant_id

    base = os.getenv("PANTHEON_TELEMETRY_API_URL", "").strip().rstrip("/")
    if not base:
        return {
            "status": "unavailable",
            "reason": "telemetry_owner_unconfigured",
            "source": "telemetry_trade_episodes",
            "tenant_id": tenant,
            "persona_id": clean_persona_id,
            "episode_count": None,
            "episodes": [],
            "position_snapshot_refs": [],
            "order_ids": [],
            "fill_ids": [],
            "not_provided_fields": ["trade_episodes"],
        }

    query = urlencode({"persona_id": clean_persona_id, "limit": bounded_limit})
    try:
        status, body = _http_call(
            f"{base}/api/telemetry/trade-episodes?{query}",
            None,
            {"Authorization": authorization or "", "X-Tenant-Id": tenant},
            method="GET",
        )
    except Exception:
        return {
            "status": "unavailable",
            "reason": "telemetry_owner_unreachable",
            "source": "telemetry_trade_episodes",
            "tenant_id": tenant,
            "persona_id": clean_persona_id,
            "episode_count": None,
            "episodes": [],
            "position_snapshot_refs": [],
            "order_ids": [],
            "fill_ids": [],
            "not_provided_fields": ["trade_episodes"],
        }

    if status != 200 or not isinstance(body, Mapping):
        return {
            "status": "unavailable",
            "reason": f"telemetry_owner_http_{status}",
            "source": "telemetry_trade_episodes",
            "tenant_id": tenant,
            "persona_id": clean_persona_id,
            "episode_count": None,
            "episodes": [],
            "position_snapshot_refs": [],
            "order_ids": [],
            "fill_ids": [],
            "not_provided_fields": ["trade_episodes"],
        }

    rows = body.get("projections")
    if not isinstance(rows, list):
        return {
            "status": "unavailable",
            "reason": "invalid_telemetry_projection_payload",
            "source": "telemetry_trade_episodes",
            "tenant_id": tenant,
            "persona_id": clean_persona_id,
            "episode_count": None,
            "episodes": [],
            "position_snapshot_refs": [],
            "order_ids": [],
            "fill_ids": [],
            "not_provided_fields": ["trade_episodes"],
        }

    for row in rows:
        if (
            not isinstance(row, Mapping)
            or str(row.get("persona_id") or "").strip() != clean_persona_id
            or str(row.get("tenant_id") or "").strip() != tenant
        ):
            return {
                "status": "unavailable",
                "reason": "cross_tenant_or_persona_mismatch_rejected",
                "source": "telemetry_trade_episodes",
                "tenant_id": tenant,
                "persona_id": clean_persona_id,
                "episode_count": None,
                "episodes": [],
                "position_snapshot_refs": [],
                "order_ids": [],
                "fill_ids": [],
                "not_provided_fields": ["trade_episodes"],
            }

    bounded_episodes: list[dict[str, Any]] = []
    all_pos_refs: list[str] = []
    all_order_ids: list[str] = []
    all_fill_ids: list[str] = []
    any_partial = False
    measure_keys = (
        "realized_pnl",
        "unrealized_pnl",
        "return_percent",
        "exit_at",
        "max_adverse_excursion",
        "max_favorable_excursion",
        "holding_duration_seconds",
    )

    for raw_row in rows[:bounded_limit]:
        try:
            view = _episode_view(raw_row)
        except (TypeError, ValueError):
            return {
                "status": "unavailable",
                "reason": "invalid_telemetry_episode_schema",
                "source": "telemetry_trade_episodes",
                "tenant_id": tenant,
                "persona_id": clean_persona_id,
                "episode_count": None,
                "episodes": [],
                "position_snapshot_refs": [],
                "order_ids": [],
                "fill_ids": [],
                "not_provided_fields": ["trade_episodes"],
            }
        entry_at = str(view.get("entry_at") or "").strip()
        if evidence_cutoff and entry_at and entry_at > str(evidence_cutoff).strip():
            continue
        order_ids = [str(x).strip() for x in (view.get("order_ids") or []) if str(x).strip()][:20]
        fill_ids = [str(x).strip() for x in (view.get("fill_ids") or []) if str(x).strip()][:20]
        pos_refs = [str(x).strip() for x in (view.get("position_snapshot_refs") or []) if str(x).strip()][:20]
        for oid in order_ids:
            if oid not in all_order_ids:
                all_order_ids.append(oid)
        for fid in fill_ids:
            if fid not in all_fill_ids:
                all_fill_ids.append(fid)
        for pref in pos_refs:
            if pref not in all_pos_refs:
                all_pos_refs.append(pref)

        ep_not_provided = [k for k in measure_keys if view.get(k) is None]
        missing_refs = [str(x) for x in (view.get("missing_refs") or []) if str(x)]
        cov = view.get("coverage") if isinstance(view.get("coverage"), Mapping) else {}
        if missing_refs or ep_not_provided or any(
            isinstance(sec, Mapping) and sec.get("state") != "complete"
            for sec in cov.values()
        ):
            any_partial = True

        ep_id = str(view.get("trade_episode_id") or view.get("episode_id") or "").strip() or None
        symbol_val = view.get("instrument_id") or view.get("symbol")
        bounded_episodes.append({
            "trade_episode_id": ep_id,
            "episode_id": ep_id,
            "tenant_id": tenant,
            "persona_id": clean_persona_id,
            "runtime_id": view.get("runtime_id"),
            "runtime_binding_id": view.get("runtime_binding_id"),
            "strategy_id": view.get("strategy_id"),
            "strategy_version": view.get("strategy_version"),
            "instrument_id": symbol_val,
            "symbol": symbol_val,
            "environment": view.get("environment") or view.get("execution_mode"),
            "execution_source": view.get("execution_source"),
            "side": view.get("side") or view.get("direction"),
            "status": view.get("status"),
            "entry_at": view.get("entry_at") or view.get("opened_at"),
            "exit_at": view.get("exit_at"),
            "updated_at": view.get("updated_at") or view.get("entry_at") or view.get("opened_at"),
            "requested_quantity": view.get("requested_quantity"),
            "filled_quantity": view.get("filled_quantity"),
            "remaining_quantity": view.get("remaining_quantity"),
            "vwap": view.get("vwap"),
            "mark_price": view.get("mark_price"),
            "mark_as_of": view.get("mark_as_of"),
            "realized_pnl": view.get("realized_pnl"),
            "unrealized_pnl": view.get("unrealized_pnl"),
            "return_percent": view.get("return_percent"),
            "holding_duration_seconds": view.get("holding_duration_seconds"),
            "max_adverse_excursion": view.get("max_adverse_excursion"),
            "max_favorable_excursion": view.get("max_favorable_excursion"),
            "order_ids": order_ids,
            "fill_ids": fill_ids,
            "position_snapshot_refs": pos_refs,
            "missing_refs": missing_refs,
            "coverage": dict(cov),
            "not_provided_fields": ep_not_provided,
        })

    if not bounded_episodes:
        overall_status = "empty"
    elif any_partial:
        overall_status = "partial"
    else:
        overall_status = "complete"

    top_not_provided = sorted({
        field
        for ep in bounded_episodes
        for field in (ep.get("not_provided_fields") or [])
    })
    open_episode_count = sum(
        1 for ep in bounded_episodes if str(ep.get("status") or "").strip().lower() == "open"
    )
    return {
        "status": overall_status,
        "reason": None,
        "source": "telemetry_trade_episodes",
        "tenant_id": tenant,
        "persona_id": clean_persona_id,
        "episode_count": len(bounded_episodes),
        "open_episode_count": open_episode_count,
        "episodes": bounded_episodes,
        "position_snapshot_refs": all_pos_refs[:20],
        "order_ids": all_order_ids[:20],
        "fill_ids": all_fill_ids[:20],
        "not_provided_fields": top_not_provided,
    }


def _dispatch_command(payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    legacy = os.getenv("PANTHEON_TRADE_JOURNAL_COMMAND_OWNER_URL", "").strip().rstrip("/")
    if legacy:
        return _http_call(f"{legacy}/v1/trade-journal/commands", dict(payload), {"Content-Type": "application/json", "Idempotency-Key": str(payload["idempotency_key"])})
    act, p_id, r_id = payload.get("action"), payload.get("persona_id"), payload.get("resource_id")
    auth_hdr = {"Authorization": payload["authorization"]} if payload.get("authorization") else {}
    idemp_hdr = {"Idempotency-Key": str(payload["idempotency_key"])}
    if act == "reflection.retry":
        url = (os.getenv("PERSONA_URL") or os.getenv("PANTHEON_PERSONA_SERVICE_URL") or "").strip().rstrip("/")
        if not url: raise RuntimeError("persona owner is not configured")
        return _http_call(f"{url}/api/personas/{p_id}/trade-journal/{r_id}/reflection:retry", {"reason": payload.get("reason"), "facts_snapshot_ref": payload.get("facts_snapshot_ref")}, {"Content-Type": "application/json", **idemp_hdr, **auth_hdr})
    if act in {"lesson.submit_review", "lesson.decide"}:
        url = _memory_base()
        if not url: raise RuntimeError("memory owner is not configured")
        tenant = bound_tenant({}, payload.get("tenant_id"), payload.get("authorization"))
        headers = {"Content-Type": "application/json", "X-Tenant-Id": tenant, **idemp_hdr, **auth_hdr}
        candidate_path = f"{url}/api/memory/trade-lessons/{quote(str(r_id), safe='')}"
        st, candidate = _http_call(candidate_path, None, headers, method="GET")
        if st != 200:
            return st, candidate
        if (candidate.get("lesson_candidate_id") != r_id or candidate.get("persona_id") != p_id
                or candidate.get("tenant_id") != tenant):
            return 404, {"error": {"code": "RESOURCE_NOT_FOUND", "message": "Lesson candidate not found"}}
        sub = act == "lesson.submit_review"
        path = candidate_path + ("/submit-review" if sub else "/decide")
        decision = payload.get("decision") or "endorse"
        if isinstance(decision, str):
            decision = {"endorsed": "endorse", "rejected": "reject", "quarantined": "quarantine"}.get(decision, decision)
        explicit_ref = (
            payload.get("approval_decision_id")
            or payload.get("audit_receipt_id")
            or payload.get("facts_snapshot_ref")
        )
        body = (
            {"reason": payload.get("reason")}
            if sub
            else {
                "action": decision,
                "operator_id": payload.get("actor") or "operator",
                "reason": payload.get("reason"),
                "audit_receipt_id": explicit_ref,
                "approval_decision_id": payload.get("approval_decision_id"),
                "deployment_plan_ref": payload.get("deployment_plan_ref"),
                "episodes": payload.get("episodes"),
                "target_env": payload.get("target_env"),
                "promotion_stage": payload.get("promotion_stage"),
            }
        )
        st, res = _http_call(path, body, headers)
        if st not in (200, 202): return st, res
        rev = res.get("review_state")
        if (res.get("lesson_candidate_id") != r_id or res.get("persona_id") != p_id
                or res.get("tenant_id") != tenant or not isinstance(rev, str) or rev not in {
                    "proposed", "pending_review", "endorsed", "rejected", "quarantined", "expired", "merged"}
                or (not sub and not isinstance(res.get("receipt"), Mapping))):
            raise RuntimeError("Memory command result is missing scoped state or receipt")
        gov_decision = res.get("governance_decision") if isinstance(res.get("governance_decision"), Mapping) else None
        gov_decision_id = gov_decision.get("decision_id") if gov_decision else None
        data_out: dict[str, Any] = {
            "receipt_id": f"lesson-{r_id}",
            "commandId": f"lesson-{r_id}",
            "action": act,
            "persona_id": res.get("persona_id", p_id),
            "resource_id": r_id,
            "status": "accepted",
            "review_state": rev,
            "receipt": res.get("receipt"),
        }
        if gov_decision is not None:
            data_out["governance_decision"] = dict(gov_decision)
            data_out["governance_decision_id"] = gov_decision_id
        audit_out: dict[str, Any] = {"durable": True, "record_ref": f"memory:trade-lesson:{r_id}:{rev}"}
        if gov_decision_id:
            audit_out["governance_decision_id"] = gov_decision_id
        return 202, {"data": data_out, "audit": audit_out, "meta": res.get("meta", {})}
    raise RuntimeError(f"unsupported action: {act}")


def create_trade_journal_router(*, extract_identity: Callable[..., Any], require_read_role: Callable[[Any], None], require_operator_role: Callable[[Any], None], dispatch_command: Callable[[Mapping[str, Any]], tuple[int, dict[str, Any]]] = _dispatch_command, ensure_persona_readable: Callable[[Any, str], None] | None = None) -> APIRouter:
    router = APIRouter()

    def identity(request: Request) -> Any:
        return extract_identity(request.headers.get("Authorization"), session_cookie=request.cookies.get("pantheon_session"))

    def read_owner(request: Request, persona_id: str, owner: str, path: str, params: Mapping[str, Any]):
        who = identity(request)
        require_read_role(who)
        if not _allowed(who, persona_id):
            return who, None, _err(403, "FORBIDDEN", "Cross-persona access denied")
        authorization = _caller_authorization(request)
        try:
            tenant = bound_tenant({}, request.headers.get("X-Tenant-Id"), authorization)
        except ActionUnavailableError:
            return who, None, _err(403, "FORBIDDEN", "A verified caller tenant is required")
        # user_private owner rule: a non-owner gets the missing-persona 404 before any owner read.
        (ensure_persona_readable or _ensure_persona_readable)(who, persona_id)
        base = ((os.getenv("PERSONA_URL") or os.getenv("PANTHEON_PERSONA_SERVICE_URL"))
                if owner == "persona" else os.getenv("PANTHEON_TELEMETRY_API_URL"))
        if not base:
            return who, None, _err(503, "DEPENDENCY_UNAVAILABLE", f"{owner} owner is not configured", retryable=True)
        query = urlencode({k: v for k, v in params.items() if v is not None})
        try:
            status, body = _http_call(
                base.rstrip("/") + path + ("?" + query if query else ""), None,
                {"Authorization": authorization or "", "X-Tenant-Id": tenant}, method="GET",
            )
        except RuntimeError:
            return who, None, _err(503, "DEPENDENCY_UNAVAILABLE", f"{owner} owner is unavailable", retryable=True)
        if not isinstance(body, Mapping):
            return who, None, _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid owner response", retryable=True)
        if status != 200:
            code = {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "RESOURCE_NOT_FOUND"}.get(status, "DEPENDENCY_UNAVAILABLE")
            return who, None, _err(status if status in (400, 401, 403, 404, 422) else 503, code, f"{owner} owner rejected the read", retryable=status >= 500)
        if owner == "persona" and (not isinstance(body.get("meta"), Mapping) or body["meta"].get("tenant_id") != tenant):
            return who, None, _err(503, "DEPENDENCY_UNAVAILABLE", "Persona owner tenant binding is unavailable", retryable=True)
        return who, tenant, body

    def valid_rows(rows: Any, persona_id: str, tenant: str, *, tenant_required: bool) -> bool:
        return isinstance(rows, list) and all(
            isinstance(row, Mapping) and row.get("persona_id") == persona_id
            and (row.get("tenant_id") == tenant if tenant_required else row.get("tenant_id", tenant) == tenant)
            for row in rows
        )

    @router.get("/bff/personas/{persona_id}/trade-journal")
    def journal_list(request: Request, persona_id: str, cursor: str | None = None, limit: int = Query(20, ge=1, le=100), environment: str | None = None, strategy: str | None = None, instrument: str | None = None, side: str | None = None, status: str | None = None, coverage_state: str | None = None):
        who, tenant, result = read_owner(request, persona_id, "telemetry", "/api/telemetry/trade-episodes", {
            "persona_id": persona_id, "cursor": None if cursor in (None, "", "0") else cursor,
            "limit": limit, "environment": environment, "strategy_id": strategy,
            "instrument_id": instrument, "side": side, "status": status, "coverage_state": coverage_state,
        })
        if isinstance(result, JSONResponse):
            return result
        rows = result.get("projections")
        next_cursor = result.get("next_cursor")
        count = result.get("count")
        if (not valid_rows(rows, persona_id, tenant, tenant_required=True)
                or (next_cursor is not None and not isinstance(next_cursor, str))
                or type(count) is not int or count < len(rows)):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid telemetry owner projection", retryable=True)
        try:
            rows = [_episode_view(row) for row in rows]
        except (TypeError, ValueError):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid telemetry owner projection", retryable=True)
        state = "partial" if any(
            row.get("missing_refs") or any(
                isinstance(section, Mapping) and section.get("state") != "complete"
                for section in (row.get("coverage") or {}).values()
            ) for row in rows
        ) else "complete"
        return {"data": _mask(rows, who), "page_info": {"next_cursor": next_cursor, "has_more": bool(next_cursor)}, "meta": {"coverage_state": state, "source": "telemetry_projection", "count": count}}

    @router.get("/bff/personas/{persona_id}/trade-journal/{episode_id}")
    def journal_detail(request: Request, persona_id: str, episode_id: str, environment: str | None = None):
        who, tenant, row = read_owner(request, persona_id, "telemetry", f"/api/telemetry/trade-episodes/{quote(episode_id, safe='')}", {})
        if isinstance(row, JSONResponse):
            return row
        if not valid_rows([row], persona_id, tenant, tenant_required=True) or row.get("trade_episode_id") != episode_id:
            return _err(404, "RESOURCE_NOT_FOUND", "Trade episode not found")
        if environment is not None and row.get("environment") != environment:
            return _err(404, "RESOURCE_NOT_FOUND", "Trade episode not found")
        try:
            view = _episode_view(row)
        except (TypeError, ValueError):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid telemetry owner projection", retryable=True)
        return {"data": _mask(view, who), "meta": {"source": "telemetry_projection", "source_confidence": row.get("source_confidence", "canonical_refs")}}

    @router.get("/bff/personas/{persona_id}/trade-reflections")
    def reflections(request: Request, persona_id: str, cursor: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100), environment: str | None = None, review_state: str | None = None):
        who, tenant, result = read_owner(request, persona_id, "persona", f"/api/personas/{quote(persona_id, safe='')}/trade-reflections", {"environment": environment, "review_state": review_state})
        if isinstance(result, JSONResponse):
            return result
        rows = result.get("data")
        # Persona owner authenticates tenant before loading its durable metadata.
        if not valid_rows(rows, persona_id, tenant, tenant_required=False):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid Persona owner reflections", retryable=True)
        try:
            page = [_reflection_view(row) for row in rows[cursor:cursor + limit]]
        except (TypeError, ValueError):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid Persona reflection evidence", retryable=True)
        _enrich_lesson_reviews(page, persona_id, tenant, _caller_authorization(request))
        return {"data": _mask(page, who), "page_info": {"next_cursor": cursor + limit if cursor + limit < len(rows) else None}, "meta": {"source": "persona_reflection"}}

    @router.get("/bff/personas/{persona_id}/trade-patterns")
    def patterns(request: Request, persona_id: str, environment: str | None = None):
        who, tenant, result = read_owner(request, persona_id, "persona", f"/api/personas/{quote(persona_id, safe='')}/trade-reflections", {"environment": environment})
        if isinstance(result, JSONResponse):
            return result
        rows = result.get("data")
        if not valid_rows(rows, persona_id, tenant, tenant_required=False):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid Persona owner reflections", retryable=True)
        # Show actual saved multi-episode reviews, not an unowned pattern file or
        # BFF-generated conclusions/confidence. The existing owner remains sole writer.
        rows = [row for row in rows if row.get("trigger") == "scheduled_pattern"]
        try:
            views = [_reflection_view(row) for row in rows]
        except (TypeError, ValueError):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Invalid Persona reflection evidence", retryable=True)
        return {"data": _mask(views, who), "meta": {"source": "persona_reflection", "coverage_state": "complete" if rows else "empty"}}

    async def command(request: Request, persona_id: str, resource_id: str, action: str, idempotency_key: str | None) -> JSONResponse | dict[str, Any]:
        who = identity(request); require_operator_role(who)
        if not _allowed(who, persona_id): return _err(403, "FORBIDDEN", "Cross-persona access denied")
        if not idempotency_key: return _err(400, "VALIDATION_FAILED", "Idempotency-Key is required")
        body = await request.json()
        if not str(body.get("reason", "")).strip(): return _err(422, "VALIDATION_FAILED", "reason is required")
        payload = {
            "action": action, "persona_id": persona_id, "resource_id": resource_id,
            "reason": body["reason"], "facts_snapshot_ref": body.get("facts_snapshot_ref"),
            "approval_decision_id": (
                body.get("approval_decision_id")
                or body.get("governance_decision_id")
                or body.get("decision_id")
            ),
            "audit_receipt_id": body.get("audit_receipt_id"),
            "deployment_plan_ref": body.get("deployment_plan_ref") or body.get("deployment_plan_id"),
            "decision": body.get("decision"), "variance_attribution": body.get("variance_attribution"),
            "actor": who.operator_id, "idempotency_key": idempotency_key,
            "authorization": _caller_authorization(request),
            "tenant_id": request.headers.get("X-Tenant-Id") or getattr(who, "tenant_id", None),
            "episodes": body.get("episodes"), "target_env": body.get("target_env"),
            "promotion_stage": body.get("promotion_stage"),
        }
        try:
            status, downstream = dispatch_command(payload)
        except ActionUnavailableError:
            return _err(403, "FORBIDDEN", "A verified caller tenant is required")
        except RuntimeError:
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Durable trade journal command owner is unavailable", retryable=True)
        if status not in (200, 202):
            error = downstream.get("error") or (downstream.get("detail", {}).get("error") if isinstance(downstream.get("detail"), Mapping) else downstream.get("detail")) if isinstance(downstream, Mapping) else None
            # Memory uses {detail: {error: <code>, message: <required evidence>}}.
            # Preserve the owner's actionable denial rather than discarding it.
            detail = downstream.get("detail") if isinstance(downstream, Mapping) else None
            if isinstance(error, str) and isinstance(detail, Mapping) and detail.get("message"):
                error = {"code": error, "message": detail["message"], "retryable": detail.get("retryable", False)}
            if isinstance(error, Mapping):
                return _err(status, str(error.get("code", "COMMAND_REJECTED")), str(error.get("message", "Command owner rejected the command")), retryable=bool(error.get("retryable")))
            if isinstance(error, str):
                return _err(status, "COMMAND_REJECTED", error)
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Durable trade journal command owner returned an invalid response", retryable=True)
        receipt = downstream.get("data")
        audit = downstream.get("audit") or downstream.get("meta", {}).get("audit")
        if not isinstance(receipt, Mapping) or receipt.get("status") != "accepted" or not isinstance(audit, Mapping) or not audit.get("record_ref"):
            return _err(503, "DEPENDENCY_UNAVAILABLE", "Durable command receipt or audit evidence is missing", retryable=True)
        return {"data": dict(receipt), "meta": {"idempotent_replay": bool(downstream.get("idempotent_replay") or downstream.get("meta", {}).get("idempotent_replay")), "audit": dict(audit)}}

    @router.post("/bff/personas/{persona_id}/trade-journal/{episode_id}/reflection:retry", status_code=202)
    async def retry(request: Request, persona_id: str, episode_id: str, idempotency_key: str | None = Header(None, alias="Idempotency-Key")): return await command(request, persona_id, episode_id, "reflection.retry", idempotency_key)
    @router.post("/bff/personas/{persona_id}/trade-lessons/{lesson_id}:submit-review", status_code=202)
    async def submit(request: Request, persona_id: str, lesson_id: str, idempotency_key: str | None = Header(None, alias="Idempotency-Key")): return await command(request, persona_id, lesson_id, "lesson.submit_review", idempotency_key)
    @router.post("/bff/personas/{persona_id}/trade-lessons/{lesson_id}:decide", status_code=202)
    async def decide(request: Request, persona_id: str, lesson_id: str, idempotency_key: str | None = Header(None, alias="Idempotency-Key")): return await command(request, persona_id, lesson_id, "lesson.decide", idempotency_key)
    return router
