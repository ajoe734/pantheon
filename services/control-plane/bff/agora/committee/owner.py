"""Shared admission and failure envelopes for restored owner-backed views."""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from fastapi import HTTPException, Request

from ..identity.scope import AgoraScopeResolutionError, resolve_agora_user_scope

log = logging.getLogger(__name__)


def unavailable(owner: str, reason: str, status: int = 503) -> HTTPException:
    log.warning("Agora %s unavailable: %s", owner, reason)
    return HTTPException(status, detail={"status": "unavailable", "owner": owner, "reason": reason,
                                        "fallback_used": False})


def admit(request: Request, *, extract_identity, require_role, utc_now):
    identity = extract_identity(request.headers.get("Authorization"),
                                session_cookie=request.cookies.get("pantheon_session"))
    require_role(identity)
    try:
        scope = resolve_agora_user_scope(identity, utc_now=utc_now,
                                        requested_tenant_id=request.headers.get("X-Tenant-Id"))
    except AgoraScopeResolutionError as exc:
        raise unavailable("identity", exc.reason, exc.status_code) from exc
    return identity, scope


def envelope(data: Any, *, owner: str, empty_reason: str = "owner_has_no_records") -> dict:
    empty = data == []
    return {"status": "unavailable" if empty else "ok", "reason": empty_reason if empty else None,
            "owner": owner, "data": data, "fallback_used": False,
            "environment_ceiling": "paper", "execution_authority": "none"}

# ---- Case-file projection -----------------------------------------------------------
# Pure projection of owner-persisted decision case files (shared by the OODA packet
# detail and the committee views). No synthetic items, no model call.

_PRIVATE = "persona_private"
_PRIVATE_SCOPES = frozenset({_PRIVATE, "private_user", "user_private", "private"})


def unavailable_case(reason: str) -> dict:
    return {"status": "unavailable", "reason": reason, "case_file": None}


def _private(item: Mapping[str, Any]) -> bool:
    for key in ("relevance_scope", "memory_layer", "scope", "memory_scope", "visibility_scope", "owner_scope"):
        value = str(item.get(key) or "").strip().lower()
        if value in _PRIVATE_SCOPES:
            return True
    return False


def project_case_file(case: Any, *, tenant_id: str, private_persona_ids: frozenset = frozenset()) -> dict:
    """Project one case file. Private memory only for its own subject persona."""
    if (not isinstance(case, Mapping) or not case.get("case_file_id") or not isinstance(case.get("groups"), Mapping)
            or (case.get("subject") or {}).get("tenant_id") != tenant_id):
        return unavailable_case("case_file_invalid")
    subject = case["subject"]
    may_see_private = bool(subject.get("persona_id")) and private_persona_ids == {subject["persona_id"]}
    groups, withheld = {}, 0
    for name, group in case["groups"].items():
        if not isinstance(group, Mapping):
            continue
        items = []
        for item in group.get("items") or []:
            if not isinstance(item, Mapping) or not item.get("item_id"):
                continue
            if _private(item) and not may_see_private:
                withheld += 1
                continue
            items.append({"item_id": item["item_id"], "kind": item.get("kind"), "excerpt": item.get("excerpt"),
                          "source_owner": item.get("source_owner"), "source_id": item.get("source_id"),
                          "retrieval_mode": item.get("retrieval_mode"),
                          "retrieval_score": item.get("retrieval_score"),
                          "page_ref": item.get("page_ref"),
                          "citations": [c for c in (item.get("citations") or []) if isinstance(c, str)][:3]})
        groups[name] = {"status": group.get("status"), "reason": group.get("reason"), "items": items,
                        "unavailable": list(group.get("unavailable") or []),
                        "truncated": bool(group.get("truncated"))}
        if isinstance(group.get("question"), Mapping):  # the evidence question the composer recorded (no excerpt text)
            groups[name]["question"] = dict(group["question"])
    return {"status": "ok", "reason": None, "case_file": {
        "case_file_id": case["case_file_id"], "digest": case.get("digest"),
        "decision_type": subject.get("decision_type"), "persona_id": subject.get("persona_id"),
        "composed_at": case.get("composed_at"), "groups": groups, "private_items_withheld": withheld}}


def item_ids(view: Mapping[str, Any]) -> set:
    case = view.get("case_file") or {}
    return {i["item_id"] for g in case.get("groups", {}).values() for i in g["items"]}


def _citations(refs: Any, known: set) -> dict:
    refs = [r for r in refs if isinstance(r, str)] if isinstance(refs, list) else []
    return {"cited_item_ids": [r for r in refs if r in known],
            "unresolved_item_ids": [r for r in refs if r not in known]}


# Same bound as the cycle proposal's own reason (CycleProposal.reason, max_length=4000).
_DECISION_REASON_MAX = 4000


def _bounded_reason(d: Mapping[str, Any]) -> dict:
    reason = d.get("reason")
    ok = isinstance(reason, str) and bool(reason.strip()) and len(reason) <= _DECISION_REASON_MAX
    return {"reason": reason if ok else None}


def _single_owner_persona(packet: Mapping[str, Any]) -> Optional[str]:
    tenant_id = packet.get("tenant_id")
    if not isinstance(tenant_id, str) or not tenant_id.strip() or tenant_id != tenant_id.strip():
        return None
    raw = packet.get("persona_ids")
    if not isinstance(raw, (list, tuple)) or len(raw) != 1:
        return None
    persona_id = raw[0]
    if not isinstance(persona_id, str) or not persona_id.strip() or persona_id != persona_id.strip():
        return None
    decide = packet.get("decide")
    if decide is not None:
        if not isinstance(decide, Mapping):
            return None
        for key in ("sponsor_persona_id", "persona_id"):
            val = decide.get(key)
            if val is not None and (not isinstance(val, str) or val != persona_id):
                return None
        d_tenant = decide.get("tenant_id")
        if d_tenant is not None and (not isinstance(d_tenant, str) or d_tenant != tenant_id):
            return None
    cycle = packet.get("persona_cycle")
    if isinstance(cycle, Mapping):
        for scope_map in (cycle, cycle.get("observe_bundle")):
            if scope_map is None:
                continue
            if not isinstance(scope_map, Mapping):
                return None
            s_persona = scope_map.get("persona_id")
            if s_persona is not None and (not isinstance(s_persona, str) or s_persona != persona_id):
                return None
            s_tenant = scope_map.get("tenant_id")
            if s_tenant is not None and (not isinstance(s_tenant, str) or s_tenant != tenant_id):
                return None
    return persona_id


def _reason_item_private(item: Mapping[str, Any]) -> bool:
    if _private(item):
        return True
    priv = item.get("private")
    if priv is not None and priv is not False:
        return True
    vis = item.get("visibility")
    return vis is not None and (not isinstance(vis, str) or vis.strip().lower() in _PRIVATE_SCOPES)


def _human_personal_result_accepted(sf: Mapping[str, Any], item_owner: str) -> bool:
    review = sf.get("review_decision")
    if not isinstance(review, Mapping) or review.get("decision") != "accept":
        return False
    if any(not isinstance(review.get(k), str) or not review[k].strip()
           for k in ("reviewed_by", "reason", "review_source")):
        return False
    return review["reviewed_by"].strip() != item_owner


_CASE_FILE_GROUPS = frozenset({"facts", "similar_history", "lessons", "evidence"})
_TICKET_STATES = frozenset({"open", "in_progress", "returned"})
_RESULT_STATES = frozenset({"submitted", "accepted"})
_ASSIGNEE_KINDS = frozenset({"persona", "human"})
_PERSONA_SCOPE_KEYS = ("persona_id", "owner_persona_id", "sponsor_persona_id", "accountable_persona_id")


def _nonblank_id(val: Any) -> Optional[str]:
    return val if isinstance(val, str) and bool(val) and val.strip() == val else None


def _item_subject_ref(raw_item: Mapping[str, Any], sf: Optional[Mapping[str, Any]]) -> tuple[bool, Optional[str]]:
    in_sf = sf is not None and "subject_ref" in sf
    in_raw = "subject_ref" in raw_item
    if in_sf and in_raw and raw_item["subject_ref"] != sf["subject_ref"]:
        return False, None
    sref = sf["subject_ref"] if in_sf else (raw_item["subject_ref"] if in_raw else None)
    if sref is not None and not isinstance(sref, str):
        return False, None
    return True, sref


def _item_scope_ok(
    raw_item: Mapping[str, Any],
    sf: Any,
    *,
    tenant_id: str,
    owner_persona_id: str,
) -> bool:
    if sf is not None and not isinstance(sf, Mapping):
        return False
    containers = (raw_item, sf) if sf is not None else (raw_item,)
    for container in containers:
        if _reason_item_private(container):
            return False
        tenant = container.get("tenant_id")
        if tenant is not None and (not isinstance(tenant, str) or tenant != tenant_id):
            return False
        for key in _PERSONA_SCOPE_KEYS:
            val = container.get(key)
            if val is not None and (not isinstance(val, str) or val != owner_persona_id):
                return False
    return True


def _action_fact_fields(
    sf: Any,
    sref: Optional[str],
    *,
    group_name: str,
    source_owner: str,
    source_id: str,
    allowed_states: frozenset[str],
    allowed_kinds: frozenset[str],
) -> Optional[tuple[str, str, str, str, Optional[str]]]:
    if group_name != "facts" or source_owner != "research-svc" or not isinstance(sf, Mapping):
        return None
    if sf.get("ticket_id") != source_id:
        return None
    state = sf.get("state")
    item_owner = _nonblank_id(sf.get("owner"))
    assignee_kind = sf.get("assignee_kind")
    valid_sref = _nonblank_id(sref)
    if (not isinstance(state, str) or state not in allowed_states
            or item_owner is None
            or not isinstance(assignee_kind, str) or assignee_kind not in allowed_kinds
            or valid_sref is None):
        return None
    if "assignee" in sf and sf["assignee"] != item_owner:
        return None
    if "review_status" in sf and sf["review_status"] != state:
        return None
    if "accepted" in sf and sf["accepted"] is not (state == "accepted"):
        return None
    if "awaiting_chair_review" in sf and sf["awaiting_chair_review"] is not (state == "submitted"):
        return None
    mtype = sf.get("meeting_type")
    if mtype is not None and not isinstance(mtype, str):
        return None
    return state, item_owner, assignee_kind, valid_sref, mtype


def _ticket_attribution_ok(
    sf: Any,
    sref: Optional[str],
    *,
    group_name: str,
    source_owner: str,
    source_id: str,
    owner_persona_id: str,
) -> bool:
    parsed = _action_fact_fields(
        sf, sref,
        group_name=group_name,
        source_owner=source_owner,
        source_id=source_id,
        allowed_states=_TICKET_STATES,
        allowed_kinds=frozenset({"persona"}),
    )
    if parsed is None:
        return False
    _, item_owner, _, valid_sref, mtype = parsed
    if item_owner != owner_persona_id:
        return False
    if valid_sref.startswith("persona:") and valid_sref != f"persona:{owner_persona_id}":
        return False
    if valid_sref.startswith("pool:") and mtype not in {None, "MT-1"}:
        return False
    return True


def _result_attribution_ok(
    sf: Any,
    sref: Optional[str],
    *,
    group_name: str,
    source_owner: str,
    source_id: str,
    owner_persona_id: str,
) -> bool:
    parsed = _action_fact_fields(
        sf, sref,
        group_name=group_name,
        source_owner=source_owner,
        source_id=source_id,
        allowed_states=_RESULT_STATES,
        allowed_kinds=_ASSIGNEE_KINDS,
    )
    if parsed is None:
        return False
    state, item_owner, assignee_kind, valid_sref, mtype = parsed
    if valid_sref == f"pool:{owner_persona_id}":
        return mtype in {None, "MT-1"}
    if valid_sref == f"persona:{owner_persona_id}":
        if assignee_kind == "human":
            return mtype == "MT-2" and state == "accepted" and _human_personal_result_accepted(sf, item_owner)
        return mtype in {"MT-1", "MT-2", "MT-4"} and item_owner == owner_persona_id
    return False


def _bound_case_file_result_state(
    raw_case: Any,
    proj_case: Any,
    *,
    cid: str,
    tenant_id: Any,
    owner_persona_id: Optional[str],
) -> Optional[tuple[str, frozenset[str], frozenset[str]]]:
    """Verify one bound case file in one pass: (digest, visible_ok, verified_results)."""
    if (not isinstance(tenant_id, str) or not tenant_id.strip() or owner_persona_id is None
            or not isinstance(raw_case, Mapping) or not isinstance(proj_case, Mapping)):
        return None
    subject = raw_case.get("subject")
    if (not isinstance(subject, Mapping)
            or subject.get("tenant_id") != tenant_id
            or subject.get("persona_id") != owner_persona_id
            or proj_case.get("persona_id") != owner_persona_id):
        return None
    raw_digest = raw_case.get("digest")
    if not isinstance(raw_digest, str) or not raw_digest.strip() or proj_case.get("digest") != raw_digest:
        return None
    from services.knowledge.case_file import _digest as _case_file_digest
    expected = _case_file_digest({k: v for k, v in raw_case.items() if k not in {"case_file_id", "digest"}})
    if raw_digest != expected or cid != f"casefile-{expected[:24]}":
        return None
    raw_groups = raw_case.get("groups")
    proj_groups = proj_case.get("groups")
    if not isinstance(raw_groups, Mapping) or not isinstance(proj_groups, Mapping):
        return None

    seen: set[str] = set()
    disallowed: set[str] = set()
    visible_ok: set[str] = set()
    verified_results: set[str] = set()
    for group_name, raw_group in raw_groups.items():
        if not isinstance(raw_group, Mapping) or not isinstance(raw_group.get("items"), list):
            continue
        proj_group = proj_groups.get(group_name)
        proj_by_id = (
            {i["item_id"]: i for i in (proj_group.get("items") or [])
             if isinstance(i, Mapping) and isinstance(i.get("item_id"), str)}
            if isinstance(proj_group, Mapping) else {}
        )
        raw_status = raw_group.get("status")
        group_ok = (
            group_name in _CASE_FILE_GROUPS
            and isinstance(raw_status, str)
            and raw_status in {"ok", "partial"}
        )
        for raw_item in raw_group["items"]:
            if not isinstance(raw_item, Mapping):
                continue
            item_id = raw_item.get("item_id")
            if not isinstance(item_id, str) or not item_id:
                continue
            if item_id in seen:
                disallowed.add(item_id)
                continue
            seen.add(item_id)
            sf = raw_item.get("subject_fields")
            kind = _nonblank_id(raw_item.get("kind"))
            source_owner = _nonblank_id(raw_item.get("source_owner"))
            source_id = _nonblank_id(raw_item.get("source_id"))
            sref_ok, sref = _item_subject_ref(raw_item, sf if isinstance(sf, Mapping) else None)
            if (not group_ok
                    or raw_item.get("group") != group_name
                    or kind is None or ":" in kind
                    or source_owner is None
                    or source_id is None
                    or item_id != f"{group_name}:{kind}:{source_id}"
                    or not _item_scope_ok(raw_item, sf, tenant_id=tenant_id, owner_persona_id=owner_persona_id)
                    or not sref_ok):
                disallowed.add(item_id)
                continue
            proj_item = proj_by_id.get(item_id)
            if proj_item is None:
                continue
            excerpt = raw_item.get("excerpt")
            proj_excerpt = proj_item.get("excerpt")
            if (not isinstance(excerpt, str) or not excerpt.strip()
                    or not isinstance(proj_excerpt, str) or not proj_excerpt.strip()):
                disallowed.add(item_id)
                continue
            if kind == "meeting_action_result":
                if _result_attribution_ok(
                    sf, sref,
                    group_name=group_name,
                    source_owner=source_owner,
                    source_id=source_id,
                    owner_persona_id=owner_persona_id,
                ):
                    visible_ok.add(item_id)
                    verified_results.add(item_id)
                else:
                    disallowed.add(item_id)
            elif kind == "meeting_action_ticket":
                if _ticket_attribution_ok(
                    sf, sref,
                    group_name=group_name,
                    source_owner=source_owner,
                    source_id=source_id,
                    owner_persona_id=owner_persona_id,
                ):
                    visible_ok.add(item_id)
                else:
                    disallowed.add(item_id)
            elif (sref is None or (bool(sref.strip()) and (
                    sref in {f"persona:{owner_persona_id}", f"pool:{owner_persona_id}"}
                    or not sref.startswith(("persona:", "pool:"))))):
                visible_ok.add(item_id)
            else:
                disallowed.add(item_id)

    if disallowed:
        visible_ok -= disallowed
        verified_results -= disallowed
    return raw_digest, frozenset(visible_ok), frozenset(verified_results)


def _no_action_cites_meeting_action_result(
    d: Mapping[str, Any],
    *,
    cycle: Mapping[str, Any],
    bound_cases: Mapping[str, Optional[tuple[str, frozenset[str], frozenset[str]]]],
    tenant_id: Any,
    owner_persona_id: Optional[str],
) -> bool:
    if (owner_persona_id is None
            or d.get("kind") != "no_action"
            or d.get("status") != "no_action"
            or cycle.get("failure_reason")
            or _reason_item_private(d)):
        return False
    d_tenant = d.get("tenant_id")
    if d_tenant is not None and (not isinstance(d_tenant, str) or d_tenant != tenant_id):
        return False
    for key in ("persona_id", "sponsor_persona_id", "owner_persona_id", "accountable_persona_id", "owner"):
        val = d.get(key)
        if val is not None and (not isinstance(val, str) or val != owner_persona_id):
            return False
    if d.get("case_file_scope") != "cycle":
        return False
    cid = d.get("case_file_id")
    state = bound_cases.get(cid) if isinstance(cid, str) and cid else None
    if state is None:
        return False
    raw_digest, visible_ok, verified_results = state
    d_digest = d.get("case_file_digest")
    if not isinstance(d_digest, str) or d_digest != raw_digest:
        return False
    header = cycle.get("case_file")
    if header is not None:
        if (not isinstance(header, Mapping)
                or header.get("case_file_id") != cid
                or header.get("digest") != raw_digest
                or (header.get("scope") is not None and header.get("scope") != "cycle")):
            return False
    refs = d.get("cited_case_file_item_ids")
    if not isinstance(refs, list) or not refs:
        return False
    if not all(isinstance(r, str) and r in visible_ok for r in refs):
        return False
    return any(r in verified_results for r in refs)


def _decision_reason(
    d: Mapping[str, Any],
    *,
    cycle: Optional[Mapping[str, Any]] = None,
    bound_cases: Optional[Mapping[str, Optional[tuple[str, frozenset[str], frozenset[str]]]]] = None,
    tenant_id: Any = None,
    owner_persona_id: Optional[str] = None,
) -> dict:
    """The decision record's own recorded reason, verbatim; nothing derived or truncated."""
    kind = d.get("kind")
    if kind == "meeting_action":
        return _bounded_reason(d)
    if (kind == "no_action" and cycle is not None and bound_cases is not None
            and _no_action_cites_meeting_action_result(
                d,
                cycle=cycle,
                bound_cases=bound_cases,
                tenant_id=tenant_id,
                owner_persona_id=owner_persona_id,
            )):
        return _bounded_reason(d)
    return {}


def project_packet(packet: Mapping[str, Any]) -> dict:
    """Case file(s) of an OODA packet plus the decisions that cite them."""
    cycle = packet.get("persona_cycle")
    if not isinstance(cycle, Mapping):
        return unavailable_case("packet_has_no_persona_cycle")
    cases = cycle.get("case_files")
    if not isinstance(cases, Mapping) or not cases:
        return unavailable_case(str(cycle.get("failure_reason") or "no_case_file_recorded"))
    tenant, personas = packet.get("tenant_id"), frozenset(packet.get("persona_ids") or [])
    views = {cid: project_case_file(c, tenant_id=tenant, private_persona_ids=personas) for cid, c in cases.items()}
    out = []
    projected_by_id: dict[str, dict[str, Any]] = {}
    for cid, view in views.items():
        if view["status"] == "ok" and view["case_file"]["case_file_id"] == cid:
            out.append(view["case_file"])
            projected_by_id[cid] = view["case_file"]
    if not out:
        return unavailable_case("case_file_invalid")
    known = {i["item_id"] for c in out for g in c["groups"].values() for i in g["items"]}
    owner_persona_id = _single_owner_persona(packet)
    bound_cases: dict[str, Optional[tuple[str, frozenset[str], frozenset[str]]]] = {}
    decisions = []
    for d in cycle.get("decisions") or []:
        if not isinstance(d, Mapping):
            continue
        if d.get("kind") == "no_action":
            cid = d.get("case_file_id")
            if isinstance(cid, str) and cid and cid not in bound_cases:
                bound_cases[cid] = (
                    _bound_case_file_result_state(
                        cases.get(cid),
                        projected_by_id.get(cid),
                        cid=cid,
                        tenant_id=tenant,
                        owner_persona_id=owner_persona_id,
                    )
                    if cid in projected_by_id
                    else None
                )
        decisions.append({"kind": d.get("kind"), "status": d.get("status"), "case_file_id": d.get("case_file_id"),
                          "case_file_scope": d.get("case_file_scope"),
                          "none_applicable_reason": d.get("none_applicable_reason"),
                          **_decision_reason(
                              d,
                              cycle=cycle,
                              bound_cases=bound_cases,
                              tenant_id=tenant,
                              owner_persona_id=owner_persona_id,
                          ),
                          **_citations(d.get("cited_case_file_item_ids"), known)})
    return {"status": "ok", "reason": None, "case_files": out, "decisions": decisions}


def project_panel(transcript: Any, *, request_id: str, tenant_id: str) -> dict:
    """Case file, per-claim citations and rejections of one persona panel."""
    if not isinstance(transcript, Mapping) or transcript.get("request_id") != request_id:
        return unavailable_case("invalid_transcript_response")
    events = [e for e in transcript.get("events") or [] if isinstance(e, Mapping)]
    attached = [e for e in events if e.get("event_type") == "panel_case_file_attached"]
    if not attached:
        return unavailable_case("no_case_file_recorded")
    content = attached[-1].get("content") or {}
    view = project_case_file(content.get("case_file"), tenant_id=tenant_id)
    if view["status"] != "ok" or view["case_file"]["case_file_id"] != content.get("case_file_id"):
        return unavailable_case("case_file_invalid")
    case_id, known = content["case_file_id"], item_ids(view)
    contributions, rejected = [], []
    for e in events:
        c, actor = e.get("content") or {}, e.get("actor") or {}
        if c.get("case_file_id") != case_id:
            continue
        if e.get("event_type") == "panel_contribution_rejected":
            rejected.append({"persona_id": c.get("persona_id"), "contribution_id": c.get("contribution_id"),
                             "reason": c.get("reason"), "cited": False})
        elif actor.get("actor_type") == "persona" and isinstance(c.get("claims"), list):
            contributions.append({"persona_id": actor.get("actor_id"), "event_id": e.get("event_id"),
                "recommendation": c.get("recommendation"), "role": c.get("role"),
                "claims": [{"claim": cl.get("claim"), **_citations(cl.get("evidence_refs"), known)}
                           for cl in c["claims"] if isinstance(cl, Mapping)],
                **{"summary_" + k: v for k, v in _citations(c.get("summary_evidence_refs"), known).items()}})
    return {"status": "ok", "reason": None, **view, "contributions": contributions,
            "rejected_contributions": rejected}


def project_panel_rounds(transcript: Any = None, *, case_file_view: Optional[Mapping[str, Any]] = None) -> list[dict]:
    """Project the single independent round of a gate panel for unified session reads."""
    positions: list[dict] = []
    if isinstance(case_file_view, Mapping):
        for contrib in case_file_view.get("contributions") or []:
            if not isinstance(contrib, Mapping):
                continue
            claims = contrib.get("claims") or []
            citations = [
                cid
                for cl in claims if isinstance(cl, Mapping)
                for cid in (cl.get("cited_item_ids") or [])
                if isinstance(cid, str)
            ]
            positions.append({
                "label": str(contrib.get("role") or contrib.get("persona_id") or "panel_reviewer"),
                "persona_id": contrib.get("persona_id"),
                "role": contrib.get("role") or "panel_reviewer",
                "style": "independent_gate_panel",
                "stance": contrib.get("recommendation") or "review",
                "confidence": None,
                "citations": list(dict.fromkeys(citations)),
                "changed": False,
            })
    if not positions and isinstance(transcript, Mapping):
        for event in transcript.get("events") or []:
            if not isinstance(event, Mapping):
                continue
            actor = event.get("actor") if isinstance(event.get("actor"), Mapping) else {}
            content = event.get("content") if isinstance(event.get("content"), Mapping) else {}
            if actor.get("actor_type") == "persona" or event.get("event_type") == "persona_contribution":
                positions.append({
                    "label": str(content.get("role") or actor.get("actor_id") or "panel_reviewer"),
                    "persona_id": actor.get("actor_id") or content.get("persona_id"),
                    "role": content.get("role") or "panel_reviewer",
                    "style": "independent_gate_panel",
                    "stance": content.get("recommendation") or content.get("claim") or "submitted",
                    "confidence": content.get("confidence"),
                    "citations": [r for r in (content.get("evidence_refs") or []) if isinstance(r, str)],
                    "changed": False,
                })
    return [{"round": 1, "mode": "independent", "positions": positions}]


def project_meeting_proposal(proposal: Any, *, meeting_id: Optional[str] = None) -> dict:
    """Normalize a meeting proposal and mark unsponsored proposals for Agora candidate decisions."""
    if not isinstance(proposal, Mapping):
        raise unavailable("consultation", "invalid_meeting_proposal_response")
    pid = str(proposal.get("proposal_id") or proposal.get("id") or "").strip()
    if not pid:
        raise unavailable("consultation", "invalid_meeting_proposal_response")
    sponsor = proposal.get("sponsor_persona_id")
    sponsor_clean = str(sponsor).strip() if sponsor is not None and str(sponsor).strip() else None
    kind = str(proposal.get("kind") or ("agora_candidate_decision" if sponsor_clean is None else "research_demand")).strip()
    is_unsponsored = sponsor_clean is None or kind == "agora_candidate_decision"
    downstream = proposal.get("downstream") if isinstance(proposal.get("downstream"), Mapping) else {}
    target = str(
        downstream.get("target")
        or proposal.get("downstream_target")
        or ("agora_candidate_decision" if is_unsponsored else kind)
    )
    downstream_id = downstream.get("id") or proposal.get("downstream_id") or (pid if is_unsponsored else None)
    downstream_status = str(downstream.get("status") or proposal.get("status") or "draft")
    return {
        **{k: v for k, v in proposal.items() if not _private({k: v})},
        "proposal_id": pid,
        "meeting_id": str(proposal.get("meeting_id") or meeting_id or ""),
        "kind": "agora_candidate_decision" if is_unsponsored and kind == "agora_candidate_decision" else kind,
        "sponsor_persona_id": None if is_unsponsored else sponsor_clean,
        "approval_path": "agora_candidate_decision" if is_unsponsored else "governed_owner_entry_point",
        "downstream": {
            "target": target,
            "id": downstream_id,
            "status": downstream_status,
        },
        "execution_authority": "none",
    }


def project_meeting_case_file(
    meeting: Mapping[str, Any],
    *,
    tenant_id: str,
    meeting_id: Optional[str] = None,
) -> dict:
    """Case file, round position citations, and rejected positions of one deliberative meeting."""
    raw_case = meeting.get("case_file")
    if raw_case is None or (isinstance(raw_case, Mapping) and not raw_case):
        return unavailable_case("no_case_file_recorded")
    view = project_case_file(raw_case, tenant_id=tenant_id)
    if view["status"] != "ok":
        return view
    mid = str(meeting_id or meeting.get("meeting_id") or meeting.get("request_id") or "").strip()
    known = item_ids(view)
    contributions: list[dict[str, Any]] = []
    raw_rounds = meeting.get("rounds")
    if isinstance(raw_rounds, list):
        for r in raw_rounds:
            if not isinstance(r, Mapping) or not isinstance(r.get("positions"), list):
                continue
            round_no = r.get("round")
            for idx, pos in enumerate(r["positions"]):
                if not isinstance(pos, Mapping) or _private(pos):
                    continue
                pid = pos.get("persona_id")
                event_id = pos.get("event_id") or (
                    f"evt-{mid}-r{round_no}-{pid or idx + 1}"
                    if mid and round_no is not None
                    else f"r{round_no}-{pid or idx + 1}"
                )
                recommendation = pos.get("recommendation") or pos.get("stance")
                pos_citations = (
                    pos.get("citations")
                    if isinstance(pos.get("citations"), list)
                    else pos.get("evidence_refs")
                )
                raw_claims = pos.get("claims")
                if isinstance(raw_claims, list) and raw_claims:
                    claims = [
                        {
                            "claim": cl.get("claim") if cl.get("claim") is not None else cl.get("summary"),
                            **_citations(
                                cl.get("evidence_refs")
                                if cl.get("evidence_refs") is not None
                                else cl.get("citations"),
                                known,
                            ),
                        }
                        for cl in raw_claims
                        if isinstance(cl, Mapping) and not _private(cl)
                    ]
                else:
                    claim_text = (
                        pos.get("summary")
                        or pos.get("claim")
                        or pos.get("stance")
                        or pos.get("recommendation")
                        or pos.get("label")
                    )
                    claims = [{"claim": claim_text, **_citations(pos_citations, known)}]
                summary_refs = (
                    pos.get("summary_evidence_refs")
                    if pos.get("summary_evidence_refs") is not None
                    else pos_citations
                )
                contributions.append({
                    "persona_id": pid,
                    "event_id": event_id,
                    "recommendation": recommendation,
                    "role": pos.get("role"),
                    "claims": claims,
                    **{"summary_" + k: v for k, v in _citations(summary_refs, known).items()},
                })
    rejected: list[dict[str, Any]] = []
    raw_rejected = meeting.get("rejected_positions")
    if isinstance(raw_rejected, list):
        for idx, rej in enumerate(raw_rejected):
            if not isinstance(rej, Mapping) or _private(rej):
                continue
            pid = rej.get("persona_id")
            r_no = rej.get("round")
            contrib_id = (
                rej.get("contribution_id")
                or rej.get("event_id")
                or (
                    f"evt-{mid}-r{r_no}-{pid or idx + 1}-rejected"
                    if mid and r_no is not None
                    else f"rej-{mid or 'meeting'}-{idx + 1}"
                )
            )
            rejected.append({
                "persona_id": pid,
                "contribution_id": contrib_id,
                "reason": rej.get("reason"),
                "cited": False,
            })
    return {
        "status": "ok",
        "reason": None,
        **view,
        "contributions": contributions,
        "rejected_contributions": rejected,
    }


def project_meeting(
    item: Any,
    *,
    tenant_id: str,
    user_id: Optional[str] = None,
    detail: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Validate and project a deliberative persona meeting from the consultation owner.

    Enforces tenant and private-servant audience boundaries and strips any
    persona_private or user_private memory items before leaving the BFF.
    """
    if not isinstance(item, Mapping):
        raise unavailable("consultation", "invalid_meeting_response")
    merged: dict[str, Any] = dict(item)
    if isinstance(detail, Mapping):
        merged.update(detail)
    meeting_id = str(merged.get("meeting_id") or merged.get("request_id") or "").strip()
    meeting_type = str(merged.get("meeting_type") or "").strip()
    if not meeting_id or not meeting_type:
        raise unavailable("consultation", "invalid_meeting_response")
    item_tenant = merged.get("tenant_id")
    if item_tenant is not None and str(item_tenant).strip() and str(item_tenant).strip() != tenant_id:
        raise unavailable("consultation", "meeting_tenant_mismatch", 404)

    convened_by = merged.get("convened_by") if isinstance(merged.get("convened_by"), Mapping) else None
    if (
        isinstance(convened_by, Mapping)
        and str(convened_by.get("kind") or "").strip() == "agora_user"
        and user_id
        and str(convened_by.get("id") or "").strip()
        and str(convened_by.get("id") or "").strip() != user_id
    ):
        raise unavailable("consultation", "meeting_not_found", 404)

    raw_participants = merged.get("participants")
    participants: list[dict[str, Any]] = []
    if isinstance(raw_participants, list):
        for p in raw_participants:
            if isinstance(p, str):
                participants.append({"persona_id": p, "role": "participant", "origin": "institutional"})
                continue
            if not isinstance(p, Mapping) or not p.get("persona_id"):
                raise unavailable("consultation", "invalid_meeting_response")
            origin = str(p.get("origin") or "institutional").strip()
            servant_user = str(p.get("agora_user_id") or "").strip() or None
            if (origin == "private_servant" or servant_user) and user_id and servant_user and servant_user != user_id:
                raise unavailable("consultation", "meeting_not_found", 404)
            entry: dict[str, Any] = {
                "persona_id": str(p["persona_id"]),
                "role": str(p.get("role") or "participant"),
                "origin": origin,
            }
            if servant_user is not None:
                entry["agora_user_id"] = servant_user
            participants.append(entry)

    private_withheld = 0
    withheld_case_item_ids: set[str] = set()
    case_file_items: list[dict[str, Any]] = []
    for citem in merged.get("case_file_items") or []:
        if not isinstance(citem, Mapping):
            continue
        if _private(citem):
            private_withheld += 1
            if citem.get("item_id"):
                withheld_case_item_ids.add(str(citem["item_id"]))
            continue
        case_file_items.append({
            k: v for k, v in citem.items()
            if k not in {"private_memory", "persona_private_memory"}
        })

    raw_case = merged.get("case_file")
    if isinstance(raw_case, Mapping) and isinstance(raw_case.get("groups"), Mapping):
        for grp in raw_case["groups"].values():
            if not isinstance(grp, Mapping):
                continue
            for gitem in grp.get("items") or []:
                if isinstance(gitem, Mapping) and _private(gitem):
                    gid = str(gitem.get("item_id") or "")
                    if not gid or gid not in withheld_case_item_ids:
                        private_withheld += 1
                        if gid:
                            withheld_case_item_ids.add(gid)

    pre_read_raw = merged.get("pre_read")
    if isinstance(pre_read_raw, list):
        pre_read: Any = []
        for pitem in pre_read_raw:
            if isinstance(pitem, Mapping):
                if _private(pitem):
                    private_withheld += 1
                    continue
                pre_read.append({
                    k: v for k, v in pitem.items()
                    if k not in {"private_memory", "persona_private_memory"}
                })
    elif isinstance(pre_read_raw, Mapping):
        pre_read = {}
        for k, v in pre_read_raw.items():
            if isinstance(v, Mapping) and _private(v):
                private_withheld += 1
                continue
            if isinstance(v, list):
                filtered_list = []
                for elem in v:
                    if isinstance(elem, Mapping) and _private(elem):
                        private_withheld += 1
                        continue
                    filtered_list.append(elem)
                pre_read[k] = filtered_list
            else:
                pre_read[k] = v
    else:
        pre_read = pre_read_raw

    raw_rounds = merged.get("rounds")
    rounds: list[dict[str, Any]] = []
    if isinstance(raw_rounds, list):
        for r in raw_rounds:
            if not isinstance(r, Mapping) or r.get("round") is None or not isinstance(r.get("positions"), list):
                raise unavailable("consultation", "invalid_meeting_rounds_response")
            positions = []
            for pos in r["positions"]:
                if not isinstance(pos, Mapping):
                    raise unavailable("consultation", "invalid_meeting_rounds_response")
                if _private(pos):
                    private_withheld += 1
                    continue
                if isinstance(pos.get("claims"), list):
                    for cl in pos["claims"]:
                        if isinstance(cl, Mapping) and _private(cl):
                            private_withheld += 1
                positions.append({
                    "label": pos.get("label"),
                    "persona_id": pos.get("persona_id"),
                    "role": pos.get("role"),
                    "style": pos.get("style"),
                    "stance": pos.get("stance"),
                    "confidence": pos.get("confidence"),
                    "citations": list(pos.get("citations") or []),
                    "changed": bool(pos.get("changed", False)),
                })
            rounds.append({
                "round": int(r["round"]),
                "positions": positions,
            })

    if isinstance(merged.get("rejected_positions"), list):
        for rej in merged["rejected_positions"]:
            if isinstance(rej, Mapping) and _private(rej):
                private_withheld += 1

    synthesis_raw = merged.get("synthesis")
    synthesis: Optional[dict[str, Any]] = None
    projected_proposals: list[dict[str, Any]] = []
    if isinstance(synthesis_raw, Mapping):
        raw_props = synthesis_raw.get("proposals") or []
        if isinstance(raw_props, list):
            projected_proposals = [project_meeting_proposal(p, meeting_id=meeting_id) for p in raw_props]
        synthesis = {
            **dict(synthesis_raw),
            "proposals": projected_proposals,
        }
    elif isinstance(merged.get("proposals"), list):
        projected_proposals = [project_meeting_proposal(p, meeting_id=meeting_id) for p in merged["proposals"]]

    round_count = merged.get("round")
    if round_count is None:
        round_count = len(rounds)

    case_file_view = project_meeting_case_file(merged, tenant_id=tenant_id, meeting_id=meeting_id)

    return {
        **{
            k: v
            for k, v in merged.items()
            # Consultation's internal wait_state can arrive on either the list row or the detail.
            if k not in {
                "case_file", "case_file_items", "pre_read", "rounds", "synthesis", "rejected_positions", "wait_state",
            }
        },
        "session_id": meeting_id,
        "meeting_id": meeting_id,
        "request_id": meeting_id,
        "meeting_type": meeting_type,
        "consultation_type": "persona_meeting",
        "session_class": "deliberative_meeting",
        "status": str(merged.get("status") or "open"),
        "outcome": merged.get("outcome") or (synthesis.get("outcome") if isinstance(synthesis, Mapping) else None),
        "chair_persona_id": merged.get("chair_persona_id"),
        "participants": participants,
        "round": round_count,
        "rounds": rounds,
        "agenda": merged.get("agenda") or merged.get("topic"),
        "case_file_items": case_file_items,
        "case_file_view": case_file_view,
        "pre_read": pre_read,
        "synthesis": synthesis,
        "proposals": projected_proposals,
        "writebacks": list(merged.get("writebacks") or []),
        "usage": merged.get("usage"),
        "private_items_withheld": private_withheld,
        "environment_ceiling": "paper",
        "execution_authority": "none",
    }


# ---- Trader scope (operator decision 2026-11-26) ---------------------------------
# The Agora committee lists only meetings the calling trader convened plus MT-4
# reviews whose subject is that trader (amended rule A2). Persona gate panels and
# institutional persona meetings belong to the Management meetings center.

TRADER_MEETING_NOT_FOUND = "meeting_not_found"
_MT4_TYPES = frozenset({"mt-4", "mt4", "performance_attribution_review"})
_TRADER_PREFIXES = ("trader:", "agora_user:", "user:")


def _clean(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _subject_trader_id(item: Mapping[str, Any]) -> str:
    attribution = item.get("attribution_record")
    if isinstance(attribution, Mapping):
        for key in ("agora_user_id", "trader_id", "user_id"):
            value = _clean(attribution.get(key))
            if value:
                return value.removeprefix("trader:").removeprefix("agora_user:")
        subject = attribution.get("subject")
        if isinstance(subject, Mapping) and _clean(subject.get("kind")).lower() in {"trader", "agora_user", "user"}:
            value = _clean(subject.get("id") or subject.get("agora_user_id"))
            if value:
                return value
        ref = _clean(attribution.get("subject_ref"))
        if ref.startswith(_TRADER_PREFIXES):
            return ref.split(":", 1)[1].strip()
    ref = _clean(item.get("subject_ref"))
    if ref.startswith(_TRADER_PREFIXES):
        return ref.split(":", 1)[1].strip()
    return ref


def trader_owns_meeting(item: Any, user_id: Optional[str]) -> bool:
    """True only for a deliberative meeting the caller convened, or an MT-4 review of the caller."""
    uid = _clean(user_id)
    if not uid or not isinstance(item, Mapping):
        return False
    if _clean(item.get("session_class")) == "gate_panel" or _clean(item.get("consultation_type")) == "persona_panel":
        return False
    convened_by = item.get("convened_by") if isinstance(item.get("convened_by"), Mapping) else {}
    if _clean(convened_by.get("kind")) == "agora_user" and _clean(convened_by.get("id")) == uid:
        return True
    kinds = {_clean(item.get(k)).lower() for k in ("meeting_code", "meeting_type", "meeting_slug")}
    return bool(kinds & _MT4_TYPES) and _subject_trader_id(item) == uid


def trader_meeting_not_found() -> HTTPException:
    """Same answer for a missing meeting and one outside the caller's set (non-enumerating)."""
    return unavailable("consultation", TRADER_MEETING_NOT_FOUND, 404)


def newest_first(items: list) -> list:
    return sorted(
        items,
        key=lambda m: (_clean(m.get("created_at")), _clean(m.get("meeting_id") or m.get("session_id"))),
        reverse=True,
    )


CALLER_SERVANT_LABEL = "Your servant"


def annotate_trader_meeting_names(item: dict, *, user_id: Optional[str], names: Any) -> dict:
    """Add persona display names to the chair, participants and round positions, in place."""
    uid = _clean(user_id)
    servants = {
        _clean(p.get("persona_id"))
        for p in item.get("participants") or []
        if isinstance(p, Mapping)
        and (_clean(p.get("origin")) == "private_servant" or _clean(p.get("agora_user_id")))
        and _clean(p.get("agora_user_id") or uid) == uid
    }

    def label(persona_id: Any) -> tuple[str, bool]:
        pid = _clean(persona_id)
        if pid in servants:
            return CALLER_SERVANT_LABEL, False
        if names is None:
            return pid, True
        return names.persona(pid)

    def put(row: dict, key: str, out_key: str) -> None:
        if not _clean(row.get(key)):
            return
        name, missing = label(row.get(key))
        row[out_key] = name
        if missing:
            row[out_key.removesuffix("display_name") + "name_missing"] = True

    put(item, "chair_persona_id", "chair_display_name")
    for participant in item.get("participants") or []:
        if isinstance(participant, dict):
            put(participant, "persona_id", "display_name")
            if _clean(participant.get("persona_id")) in servants:
                participant["is_caller_servant"] = True
    for rnd in item.get("rounds") or []:
        for position in (rnd.get("positions") or []) if isinstance(rnd, Mapping) else []:
            if isinstance(position, dict):
                put(position, "persona_id", "display_name")
    return item
