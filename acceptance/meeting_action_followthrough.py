"""GET-only meeting execution observations. Missing natural events never pass.

Minutes omit tenant_id and prior_action_evidence. Bind tenant through /bff/me
and expected scope; join recorded Research history, prior_actions/action_read
and Persona cycle receipts. Never output bodies, prompts or private notes.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlencode

VALID_EVIDENCE_MODES = frozenset({"hosted_live", "deterministic_replay"})
REPLAY_MAX_BYTES = 8 * 1024 * 1024


def build_verification_boundary(
    verdict: str,
    *,
    evidence_mode: str = "hosted_live",
    pending_observations: list[str] | tuple[str, ...] = (),
    not_applicable_reasons: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Classify deterministic replay vs non-blocking operational monitoring."""
    if evidence_mode not in VALID_EVIDENCE_MODES:
        raise ValueError("invalid_evidence_mode")
    pending_list = list(pending_observations) if verdict == "pending" else []
    return {
        "policy": "agents_2026_12_20_no_natural_wait",
        "evidence_mode": evidence_mode,
        "hosted_acceptance_claim": evidence_mode == "hosted_live" and verdict == "passed",
        "blocking": verdict in {"violation", "denied", "unavailable", "failed"},
        "operational_monitoring": {
            "non_blocking": True,
            "natural_event_wait": verdict == "pending",
            "reasons": pending_list,
        },
        "historical_verdict_preserved": verdict,
        "not_applicable_reasons": list(not_applicable_reasons),
    }


def _not_applicable_reasons(report: Mapping[str, Any]) -> list[str]:
    return [
        f"return_feedback:{item['ticket_id']}:not_applicable"
        for item in (report.get("return_feedback") or [])
        if isinstance(item, dict) and item.get("status") == "not_applicable" and item.get("ticket_id")
    ]


def check_viewer_negative(viewer: Fetch, report: dict[str, Any], scope: tuple) -> dict[str, Any]:
    """Verify an unrelated same-tenant viewer cannot read or list private tickets."""
    if not report.get("tickets"):
        return report
    me, err = read(viewer, "/bff/me")
    if err:
        report["unavailable"].append("BFF:viewer_identity:" + err)
    elif (me.get("tenant_id") != scope[0] or me.get("operator_id") == report.get("reader", {}).get("actor_id")
          or not me.get("operator_id") or set(me.get("roles") or []) != {"viewer"}):
        report["failed"].append("viewer_not_unrelated_same_tenant")
    else:
        denied = []
        for ticket in report["tickets"]:
            tid = ticket["ticket_id"]
            _, err = read(viewer, TICKET_PATH.format(quote(tid, safe="")))
            if err == "http_404":
                denied.append(tid)
            elif err:
                report["unavailable"].append(f"Research:viewer_denial:{tid}:{err}")
            else:
                report["failed"].append(f"unrelated_viewer_read_private_ticket:{tid}")
        query = urlencode({"meeting_linked": "true", "meeting_type": scope[1],
                           "subject_ref": scope[2], "page_size": 24})
        # The list is an envelope with data: [] (not a single-object data wrapper).
        try:
            page = viewer("/api/v1/research/tickets?" + query)
            if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                report["unavailable"].append("Research:viewer_list_shape")
            elif page["data"]:
                report["failed"].append("unrelated_viewer_listed_private_tickets")
        except Exception:
            report["unavailable"].append("Research:viewer_list_read")
        report["viewer_negative"] = {"actor_id": me["operator_id"], "role": "viewer", "denied_ticket_ids": denied}
    if report["failed"] or report["unavailable"]:
        report["denied"] = [s for s in report["unavailable"] if s.endswith((":http_401", ":http_403", ":denied"))]
        report.update(passed=False, pending=False, verdict="violation" if report["failed"] else
                      "denied" if report["denied"] else "unavailable")
        if (isinstance(report.get("verification_boundary"), dict)
                and report["verification_boundary"].get("evidence_mode") in VALID_EVIDENCE_MODES):
            report["verification_boundary"] = build_verification_boundary(
                report["verdict"],
                evidence_mode=report["verification_boundary"]["evidence_mode"],
                pending_observations=report.get("pending_observations") or [],
                not_applicable_reasons=_not_applicable_reasons(report),
            )
    return report

LEGACY_W47_MEETING_ID = "mtg-0f7fa4993625ca47"
MEETING_PATH = "/bff/management/meetings/{}"
MEETINGS_WAIT_LIST_PATH = "/bff/management/meetings?status=waiting_for_evidence&limit=50"
TICKET_PATH = "/api/v1/research/tickets/{}"
PACKET_PATH = "/bff/ooda/packets/{}"
MAX_ACTIONS, MAX_PACKETS = 24, 12
WAIT_STATE_SAFE_KEYS = frozenset({"ticket_id", "assignee", "question", "deadline_at"})
WAIT_STATE_TICKET_ID_MAX_CHARS = 256
WAIT_STATE_ASSIGNEE_MAX_CHARS = 256
WAIT_STATE_QUESTION_MAX_CHARS = 500
WAIT_STATE_DEADLINE_MAX_CHARS = 64
EVIDENCE_STATES = {"submitted", "accepted", "returned"}
OPEN_STATES = {"open", "in_progress", "waiting_for_input", "returned"}
# Provenance the Consultation owner compares when one item_id is recorded again.
EVIDENCE_PROVENANCE_KEYS = ("ticket_id", "origin_meeting_id", "tenant_id", "source_context",
                            "visibility_scope", "relevance_scope", "source_ref", "source_url",
                            "evidence_bundle_id", "source_kind", "revision", "artifact_id", "checksum")
Fetch = Callable[[str], Any]


def _data(body):
    if not isinstance(body, dict):
        return {}
    return body["data"] if isinstance(body.get("data"), dict) else body


def _rows(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _time(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def read(fetch, path):
    """Never echo exception text, URLs or response bodies."""
    try:
        body = fetch(path)
        return (_data(body), None) if isinstance(body, dict) else ({}, "malformed_response")
    except Exception as exc:
        code = str(exc)
        return {}, code if code in {f"http_{n}" for n in (401, 403, 404, 429, 500, 502, 503, 504)} else "read_unavailable"


def _read_raw(fetch: Fetch, path: str) -> tuple[dict[str, Any], str | None]:
    """Read raw JSON envelope without unwrapping data; never echo exception bodies."""
    try:
        body = fetch(path)
        return (body, None) if isinstance(body, dict) else ({}, "malformed_response")
    except Exception as exc:
        code = str(exc)
        return {}, code if code in {f"http_{n}" for n in (401, 403, 404, 429, 500, 502, 503, 504)} else "read_unavailable"


def _validate_safe_wait_state(ws: Any) -> tuple[bool, str | None]:
    if not isinstance(ws, dict):
        return False, "wait_state_not_object"
    keys = set(ws.keys())
    if keys != WAIT_STATE_SAFE_KEYS:
        extra = sorted(keys - WAIT_STATE_SAFE_KEYS)
        missing = sorted(WAIT_STATE_SAFE_KEYS - keys)
        if extra:
            return False, "wait_state_unexpected_keys"
        if missing:
            return False, "wait_state_missing_keys"
    for k in WAIT_STATE_SAFE_KEYS:
        if not isinstance(ws.get(k), str):
            return False, f"wait_state_{k}_not_string"
    tid = ws["ticket_id"]
    if (
        not tid.strip()
        or tid != tid.strip()
        or len(tid) > WAIT_STATE_TICKET_ID_MAX_CHARS
        or any(ch.isspace() or ord(ch) < 0x20 for ch in tid)
    ):
        return False, "wait_state_ticket_id_invalid"
    assignee = ws["assignee"]
    if (
        not assignee.strip()
        or assignee != assignee.strip()
        or len(assignee) > WAIT_STATE_ASSIGNEE_MAX_CHARS
        or any(ord(ch) < 0x20 for ch in assignee)
    ):
        return False, "wait_state_assignee_invalid"
    question = ws["question"]
    if not question.strip() or len(question) > WAIT_STATE_QUESTION_MAX_CHARS:
        return False, "wait_state_question_invalid"
    deadline = ws["deadline_at"]
    if (
        not deadline.strip()
        or deadline != deadline.strip()
        or len(deadline) > WAIT_STATE_DEADLINE_MAX_CHARS
        or any(ord(ch) < 0x20 for ch in deadline)
        or ("T" not in deadline and " " not in deadline)
        or _time(deadline) is None
    ):
        return False, "wait_state_deadline_invalid"
    return True, None


def check_wait_evidence_readback(
    operator_fetch: Fetch,
    meeting_id: str | None,
    *,
    expected_scope: tuple | None = None,
    expected_ticket_id: str | None = None,
    viewer_fetch: Fetch | None = None,
    list_path: str = MEETINGS_WAIT_LIST_PATH,
    detail_path_template: str = MEETING_PATH,
    evidence_mode: str = "hosted_live",
) -> dict[str, Any]:
    """GET-only verifier for safe wait_state parity and viewer withholding.

    Never echoes question prose, tokens or response bodies — only IDs, lengths,
    digests, counts and reason codes.
    """
    if evidence_mode not in VALID_EVIDENCE_MODES:
        raise ValueError("invalid_evidence_mode")
    report: dict[str, Any] = {
        "passed": False,
        "pending": False,
        "failed": [],
        "unavailable": [],
        "pending_observations": [],
        "meeting": meeting_id,
    }
    fails, unavailable, pending = (
        report[k] for k in ("failed", "unavailable", "pending_observations")
    )

    def finish() -> dict[str, Any]:
        report["denied"] = [
            s for s in unavailable if s.endswith((":http_401", ":http_403"))
        ]
        report["pending"] = bool(pending) and not fails and not unavailable
        report["passed"] = not (fails or unavailable or pending)
        report["verdict"] = (
            "violation"
            if fails
            else "denied"
            if report["denied"]
            else "unavailable"
            if unavailable
            else "pending"
            if pending
            else "passed"
        )
        report["verification_boundary"] = build_verification_boundary(
            report["verdict"],
            evidence_mode=evidence_mode,
            pending_observations=pending,
        )
        return report

    if not meeting_id or not str(meeting_id).strip():
        pending.append("waiting_meeting_not_yet_observed")
        return finish()
    clean_mid = str(meeting_id).strip()
    report["meeting"] = clean_mid
    if (
        not expected_scope
        or len(expected_scope) != 3
        or not all(isinstance(v, str) and v.strip() for v in expected_scope)
    ):
        unavailable.append("Operator:expected_tenant_type_series_required")
        return finish()
    me, err = read(operator_fetch, "/bff/me")
    if err:
        unavailable.append(f"BFF:authenticated_actor:{err}")
        return finish()
    actor = me.get("operator_id")
    if (
        not actor
        or "operator" not in (me.get("roles") or [])
        or me.get("tenant_id") != expected_scope[0]
    ):
        fails.append("authenticated_operator_or_tenant_mismatch")
        return finish()
    report["reader"] = {
        "actor_id": actor,
        "role": "operator",
        "tenant_id": me["tenant_id"],
    }

    def _item_id(row: Mapping[str, Any]) -> tuple[str, bool]:
        raw_mid = row.get("meeting_id")
        raw_id = row.get("id")
        if (raw_mid is not None and not isinstance(raw_mid, str)) or (
            raw_id is not None and not isinstance(raw_id, str)
        ):
            return "", False
        mid = raw_mid.strip() if isinstance(raw_mid, str) else ""
        alt = raw_id.strip() if isinstance(raw_id, str) else ""
        if mid and alt and mid != alt:
            return mid, False
        return (mid or alt), True

    def _item_statuses(row: Mapping[str, Any]) -> tuple[str, str]:
        raw_status = row.get("status")
        raw_eff = row.get("effective_status")
        status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
        if raw_eff is None or (isinstance(raw_eff, str) and not raw_eff.strip()):
            eff = status
        elif isinstance(raw_eff, str):
            eff = raw_eff.strip().lower()
        else:
            eff = ""
        return status, eff

    list_env, err = _read_raw(operator_fetch, list_path)
    if err:
        unavailable.append(f"BFF:meetings_list:{err}")
        return finish()
    top_items = list_env.get("items")
    data_env = list_env.get("data") if isinstance(list_env.get("data"), dict) else {}
    data_items = data_env.get("items")
    if not isinstance(top_items, list) or not isinstance(data_items, list):
        fails.append("meetings_list_envelope_invalid")
        return finish()
    if len(top_items) != len(data_items):
        fails.append("meetings_list_items_data_mismatch")
    matching_list_idx: int | None = None
    matching_list_item: dict[str, Any] | None = None
    for idx, row in enumerate(top_items):
        if not isinstance(row, dict):
            _append_unique(fails, "meetings_list_item_not_object")
            continue
        rid, rid_ok = _item_id(row)
        r_status, r_eff = _item_statuses(row)
        if "wait_state" in row:
            if r_status != "waiting_for_evidence" or r_eff != "waiting_for_evidence":
                fails.append(f"non_waiting_list_item_exposes_wait_state:{rid}")
            else:
                ok, reason = _validate_safe_wait_state(row.get("wait_state"))
                if not ok:
                    fails.append(f"list_item_{reason}:{rid}")
        alt_id = row.get("id").strip() if isinstance(row.get("id"), str) else ""
        if rid == clean_mid or alt_id == clean_mid:
            if not rid_ok or rid != clean_mid:
                _append_unique(fails, "list_item_id_inconsistent")
            if rid == clean_mid:
                if matching_list_item is not None:
                    _append_unique(fails, "duplicate_target_meeting_in_list")
                matching_list_idx = idx
                matching_list_item = row
    data_target_count = 0
    for d_row in data_items:
        if not isinstance(d_row, dict):
            _append_unique(fails, "meetings_list_data_item_not_object")
            continue
        d_rid, d_rid_ok = _item_id(d_row)
        d_status, d_eff = _item_statuses(d_row)
        if "wait_state" in d_row:
            if d_status != "waiting_for_evidence" or d_eff != "waiting_for_evidence":
                _append_unique(fails, f"non_waiting_data_list_item_exposes_wait_state:{d_rid}")
            else:
                ok, reason = _validate_safe_wait_state(d_row.get("wait_state"))
                if not ok:
                    _append_unique(fails, f"data_list_item_{reason}:{d_rid}")
        d_alt_id = d_row.get("id").strip() if isinstance(d_row.get("id"), str) else ""
        if d_rid == clean_mid or d_alt_id == clean_mid:
            data_target_count += 1
            if not d_rid_ok or d_rid != clean_mid:
                _append_unique(fails, "list_items_and_data_items_id_mismatch")
    if data_target_count > 1:
        _append_unique(fails, "duplicate_target_meeting_in_data_list")
    if matching_list_item is not None and matching_list_idx is not None:
        if matching_list_idx >= len(data_items):
            _append_unique(fails, "meetings_list_items_data_mismatch")
        elif not isinstance(data_items[matching_list_idx], dict):
            _append_unique(fails, "meetings_list_data_item_not_object")
        else:
            matching_data_item = data_items[matching_list_idx]
            d_rid, d_rid_ok = _item_id(matching_data_item)
            if not d_rid_ok or d_rid != clean_mid:
                _append_unique(fails, "list_items_and_data_items_id_mismatch")
            if _item_statuses(matching_list_item) != _item_statuses(matching_data_item):
                _append_unique(fails, "list_items_and_data_items_status_mismatch")
            if matching_list_item.get("wait_state") != matching_data_item.get("wait_state"):
                fails.append("list_items_and_data_items_wait_state_mismatch")
            if ("wait_state" in matching_list_item) != ("wait_state" in matching_data_item):
                fails.append("list_items_and_data_items_wait_state_presence_mismatch")
    elif data_target_count > 0:
        _append_unique(fails, "list_items_and_data_items_id_mismatch")

    detail_env, err = _read_raw(
        operator_fetch, detail_path_template.format(quote(clean_mid, safe=""))
    )
    if err:
        unavailable.append(f"BFF:meeting_detail:{err}")
        return finish()
    detail_data = detail_env.get("data") if isinstance(detail_env.get("data"), dict) else None
    if detail_data is None:
        fails.append("meeting_detail_data_missing")
        return finish()
    if (
        str(detail_env.get("meeting_id") or "") != clean_mid
        or str(detail_data.get("meeting_id") or "") != clean_mid
    ):
        fails.append("meeting_detail_id_mismatch")
    detail_tenant = detail_data.get("tenant_id", detail_env.get("tenant_id"))
    if detail_tenant is not None and detail_tenant != expected_scope[0]:
        fails.append("meeting_tenant_mismatch")
    detail_type = detail_data.get("meeting_type", detail_env.get("meeting_type"))
    if detail_type is not None and detail_type != expected_scope[1]:
        fails.append("meeting_type_mismatch")
    detail_series = detail_data.get("series_subject_ref", detail_env.get("series_subject_ref"))
    if detail_series is not None and detail_series != expected_scope[2]:
        fails.append("meeting_series_mismatch")

    stored = str(detail_data.get("status") or "").strip().lower()
    effective = str(detail_data.get("effective_status") or detail_data.get("status") or "").strip().lower()
    actively_waiting = stored == "waiting_for_evidence" and effective == "waiting_for_evidence"
    if actively_waiting:
        if matching_list_item is None:
            fails.append("waiting_meeting_missing_from_list")
        elif _item_statuses(matching_list_item) != ("waiting_for_evidence", "waiting_for_evidence"):
            _append_unique(fails, "list_and_detail_status_mismatch")
        if "wait_state" not in detail_env or "wait_state" not in detail_data:
            fails.append("detail_wait_state_missing")
        else:
            ok_top, r_top = _validate_safe_wait_state(detail_env.get("wait_state"))
            ok_data, r_data = _validate_safe_wait_state(detail_data.get("wait_state"))
            if not ok_top:
                fails.append(f"detail_{r_top}")
            if not ok_data:
                fails.append(f"detail_data_{r_data}")
            if detail_env.get("wait_state") != detail_data.get("wait_state"):
                fails.append("detail_top_and_data_wait_state_mismatch")
            ws_detail = detail_data.get("wait_state")
            if matching_list_item is not None:
                if "wait_state" not in matching_list_item:
                    fails.append("list_wait_state_missing")
                elif matching_list_item.get("wait_state") != ws_detail:
                    fails.append("list_and_detail_wait_state_mismatch")
            if ok_data and isinstance(ws_detail, dict):
                if expected_ticket_id and ws_detail["ticket_id"] != expected_ticket_id:
                    fails.append("wait_state_ticket_id_mismatch")
                report["wait_state_summary"] = {
                    "ticket_id": ws_detail["ticket_id"],
                    "deadline_at": ws_detail["deadline_at"],
                    "question_chars": len(ws_detail["question"]),
                    "digest": _digest(ws_detail),
                }
    else:
        if "wait_state" in detail_env or "wait_state" in detail_data:
            fails.append("non_waiting_detail_exposes_wait_state")
        if matching_list_item is not None and "wait_state" in matching_list_item:
            fails.append("non_waiting_list_item_exposes_wait_state")
        pending.append("meeting_not_actively_waiting")

    if viewer_fetch is not None:
        v_me, err = read(viewer_fetch, "/bff/me")
        if err:
            unavailable.append(f"BFF:viewer_identity:{err}")
        elif (
            v_me.get("tenant_id") != expected_scope[0]
            or not v_me.get("operator_id")
            or v_me.get("operator_id") == actor
            or set(v_me.get("roles") or []) != {"viewer"}
        ):
            fails.append("viewer_not_unrelated_same_tenant")
        else:
            v_list, err = _read_raw(viewer_fetch, list_path)
            if err:
                unavailable.append(f"BFF:viewer_meetings_list:{err}")
            else:
                v_top = v_list.get("items")
                v_data_env = v_list.get("data") if isinstance(v_list.get("data"), dict) else {}
                v_data_items = v_data_env.get("items")
                if not isinstance(v_top, list) or not isinstance(v_data_items, list):
                    fails.append("viewer_meetings_list_envelope_invalid")
                else:
                    for row in v_top + v_data_items:
                        if not isinstance(row, dict):
                            _append_unique(fails, "viewer_meetings_list_item_not_object")
                        elif "wait_state" in row:
                            fails.append("viewer_list_exposes_wait_state")
                            break
            v_detail, err = _read_raw(
                viewer_fetch, detail_path_template.format(quote(clean_mid, safe=""))
            )
            if err:
                unavailable.append(f"BFF:viewer_meeting_detail:{err}")
            else:
                v_detail_data = (
                    v_detail.get("data") if isinstance(v_detail.get("data"), dict) else {}
                )
                if "wait_state" in v_detail or "wait_state" in v_detail_data:
                    fails.append("viewer_detail_exposes_wait_state")
            report["viewer_negative"] = {
                "actor_id": v_me["operator_id"],
                "role": "viewer",
                "wait_state_withheld": not any(
                    f.startswith("viewer_") for f in fails
                )
                and not any(u.startswith("BFF:viewer_") for u in unavailable),
            }

    return finish()


def _series(meeting):
    # subject_ref identifies the participant; series_subject_ref identifies the pool series.
    return meeting.get("meeting_type"), meeting.get("series_subject_ref")


def _event(ticket, action):
    return next((e for e in reversed(_rows(ticket.get("lifecycle_history"))) if e.get("action") == action), {})


def _refs(refs):
    return {(r.get("kind"), r.get("artifact_id"), r.get("checksum")) for r in _rows(refs)}


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _ref_tuples(refs, tenant, *, require_tenant=True, allow_empty=False, max_len=8):
    if not isinstance(refs, list) or len(refs) > max_len or (not allow_empty and not refs):
        return None
    if not isinstance(tenant, str) or not tenant:
        return None
    out = []
    seen = set()
    for r in refs:
        if not isinstance(r, dict):
            return None
        kind, rid, chk = r.get("kind"), r.get("artifact_id"), r.get("checksum")
        if kind not in {"research_note", "research_artifact"}:
            return None
        if not isinstance(rid, str) or not rid or not isinstance(chk, str) or not chk:
            return None
        ref_tenant = r.get("tenant_id") if (require_tenant or "tenant_id" in r) else tenant
        if not isinstance(ref_tenant, str) or ref_tenant != tenant:
            return None
        key = (kind, rid, chk, ref_tenant)
        if key in seen:
            return None
        seen.add(key)
        out.append(key)
    return sorted(out)


def _refs_match(left, right, tenant, *, left_require_tenant=True, right_require_tenant=True):
    lt = _ref_tuples(left, tenant, require_tenant=left_require_tenant)
    rt = _ref_tuples(right, tenant, require_tenant=right_require_tenant)
    return lt is not None and rt is not None and lt == rt


def _human_input_matches(actual, expected, tenant):
    if not isinstance(actual, dict) or not isinstance(expected, dict):
        return False
    provider = actual.get("provided_by")
    if not provider or provider != expected.get("provided_by"):
        return False
    if not _refs_match(actual.get("evidence_refs"), expected.get("evidence_refs"), tenant):
        return False
    act_at, exp_at = actual.get("provided_at"), expected.get("provided_at")
    return act_at is None or exp_at is None or act_at == exp_at


def _expected_review_decision_at(events, snap_rev, snap_state):
    if type(snap_rev) is not int or snap_rev < 1:
        return None
    if snap_state in {"accepted", "returned"}:
        target = "accept" if snap_state == "accepted" else "return"
        matches = [
            e for e in events
            if e.get("action") == target
            and type(e.get("revision")) is int
            and e["revision"] == snap_rev
        ]
        if len(matches) != 1:
            return None
        dec = matches[0].get("review_decision")
        return dec if isinstance(dec, dict) else None
    prior_reviews = [
        e for e in events
        if e.get("action") in {"return", "accept"}
        and type(e.get("revision")) is int
        and e["revision"] < snap_rev
    ]
    if not prior_reviews:
        return None
    latest = max(prior_reviews, key=lambda e: e["revision"])
    dec = latest.get("review_decision")
    return dec if latest.get("action") == "return" and isinstance(dec, dict) else None


def _submission_result_revision_ok(ticket, submit_event, result, tenant):
    submit_rev = submit_event.get("revision") if isinstance(submit_event, dict) else None
    res_rev = result.get("revision") if isinstance(result, dict) else None
    if type(submit_rev) is not int or submit_rev < 1 or type(res_rev) is not int or res_rev < 1:
        return False
    owner_state = result.get("owner_state")
    if res_rev == submit_rev:
        return owner_state is None or owner_state == "submitted"
    if res_rev <= submit_rev or owner_state not in {"accepted", "returned"}:
        return False
    target_action = "accept" if owner_state == "accepted" else "return"
    return any(
        e.get("action") == target_action
        and type(e.get("revision")) is int
        and e["revision"] == res_rev
        and (e.get("review_decision") or {}).get("submission_revision") == submit_rev
        and _refs_match(submit_event.get("evidence_refs"), e.get("evidence_refs"), tenant)
        for e in _rows(ticket.get("lifecycle_history"))
    )


_PLAN_NOTE_KEYS = frozenset({
    "meeting_ticket_id", "idempotency_key", "title", "body", "source_refs", "tenant_id", "actor_id",
})


def _verify_plan_note(ticket, submit_event, result_refs, note, *, allow_historical_fallback=False):
    if not isinstance(note, dict) or not isinstance(submit_event, dict) or submit_event.get("action") != "submit":
        return "mismatch", None
    submit_rev = submit_event.get("revision")
    submit_actor = submit_event.get("transitioned_by")
    tenant = ticket.get("tenant_id")
    tid = ticket.get("ticket_id")
    if (type(submit_rev) is not int or submit_rev < 1
            or not isinstance(submit_actor, str) or not submit_actor.strip()
            or not isinstance(tenant, str) or not tenant.strip()
            or not isinstance(tid, str) or not tid.strip()):
        return "mismatch", None
    if set(note) - _PLAN_NOTE_KEYS:
        return "mismatch", None
    submit_key = submit_event.get("idempotency_key")
    for field, expected in (
        ("meeting_ticket_id", tid),
        ("idempotency_key", submit_key),
        ("tenant_id", tenant),
        ("actor_id", submit_actor),
    ):
        if field in note:
            actual = note[field]
            if (not isinstance(actual, str) or not actual.strip()
                    or not isinstance(expected, str) or not expected.strip()
                    or actual != expected):
                return "mismatch", None
    note_title = note.get("title")
    note_body = note.get("body")
    note_srefs = note.get("source_refs")
    if (not isinstance(note_title, str) or not note_title.strip()
            or not isinstance(note_body, str) or not note_body.strip()
            or not isinstance(note_srefs, list) or len(note_srefs) > 8):
        return "mismatch", None
    result_tuples = _refs(result_refs)
    candidates = [
        (r.get("artifact_id"), r.get("checksum"))
        for r in _rows(submit_event.get("evidence_refs"))
        if r.get("kind") == "research_note"
        and r.get("tenant_id") == tenant
        and ("research_note", r.get("artifact_id"), r.get("checksum")) in result_tuples
    ]
    if not candidates:
        return "mismatch", None
    latest_submit = _latest_action_revision(ticket, "submit")
    is_current = latest_submit is not None and submit_rev == latest_submit
    has_historical = "historical_evidence_receipts" in ticket
    raw_receipts = ticket.get("historical_evidence_receipts")
    notes_by_id = {n.get("note_id"): n for n in _rows(ticket.get("evidence_notes"))}
    srefs_digest = _digest(note_srefs)
    body_bytes = len(note_body.encode("utf-8"))

    def _check_historical(nid, chk):
        if not isinstance(raw_receipts, list):
            return "mismatch", None
        by_id = [r for r in _rows(raw_receipts) if r.get("note_id") == nid]
        if not by_id:
            return "unavailable", nid
        matched = [
            r for r in by_id
            if type(r.get("revision")) is int
            and r["revision"] == submit_rev
            and r.get("action") == "submit"
        ]
        if len(matched) != 1:
            return "mismatch", None
        rec = matched[0]
        valid = (
            rec.get("current") is False
            and rec.get("tenant_id") == tenant
            and rec.get("ticket_id") == tid
            and rec.get("actor_id") == submit_actor
            and _is_sha256(chk)
            and rec.get("checksum") == chk
            and rec.get("digest_verified") is True
            and rec.get("body_present") is True
            and type(rec.get("body_bytes")) is int
            and rec["body_bytes"] == body_bytes
            and "body" not in rec
            and "title" not in rec
            and "source_refs" not in rec
            and type(rec.get("source_refs_count")) is int
            and rec["source_refs_count"] == len(note_srefs)
            and _is_sha256(rec.get("source_refs_digest"))
            and rec["source_refs_digest"] == srefs_digest
        )
        if not valid:
            return "mismatch", None
        payload = {
            "note_id": nid,
            "id": nid,
            "title": note_title,
            "body": note_body,
            "source_refs": note_srefs,
            "_meeting_binding": {
                "tenant_id": tenant,
                "ticket_id": tid,
                "actor_id": submit_actor,
            },
        }
        return ("ok", None) if _digest(payload) == chk else ("mismatch", None)

    missing_nid = None
    for nid, chk in candidates:
        if not isinstance(nid, str) or not nid or not isinstance(chk, str) or not chk:
            continue
        if not is_current and has_historical:
            status, miss = _check_historical(nid, chk)
            if status == "ok":
                return "ok", None
            if status == "unavailable" and missing_nid is None:
                missing_nid = miss
            continue
        stored = notes_by_id.get(nid)
        if stored is None:
            if allow_historical_fallback and has_historical:
                status, miss = _check_historical(nid, chk)
                if status == "ok":
                    return "ok", None
                if status == "unavailable" and missing_nid is None:
                    missing_nid = miss
                continue
            if missing_nid is None:
                missing_nid = nid
            continue
        payload = {
            "note_id": nid,
            "id": nid,
            "title": note_title,
            "body": note_body,
            "source_refs": note_srefs,
            "_meeting_binding": {
                "tenant_id": tenant,
                "ticket_id": tid,
                "actor_id": submit_actor,
            },
        }
        if (stored.get("tenant_id") == tenant
                and stored.get("ticket_id") == tid
                and stored.get("actor_id") == submit_actor
                and stored.get("checksum") == chk
                and _digest(payload) == chk
                and all(stored.get(k) == note.get(k) for k in ("title", "body", "source_refs"))):
            return "ok", None
    if missing_nid is not None:
        return "unavailable", missing_nid
    return "mismatch", None


def _append_unique(items, message):
    if message not in items:
        items.append(message)


_LIFECYCLE_ALLOWED = {
    "start": ({"open", "returned"}, "in_progress"),
    "request_input": ({"open", "in_progress", "returned"}, "waiting_for_input"),
    "provide_input": ({"waiting_for_input"}, "in_progress"),
    "submit": ({"open", "in_progress", "returned"}, "submitted"),
    "return": ({"submitted"}, "returned"),
    "accept": ({"submitted"}, "accepted"),
    "retire_duplicate": ({"open"}, "superseded"),
}


def _check_lifecycle_history(t, fails, unavailable=None):
    aid = t["ticket_id"]
    owner = t.get("owner")
    tenant = t.get("tenant_id")
    ticket_rev = t.get("revision")
    raw_history = t.get("lifecycle_history")
    if raw_history is None:
        return
    if not isinstance(raw_history, list) or any(not isinstance(e, dict) for e in raw_history):
        _append_unique(fails, f"lifecycle_history_invalid:{aid}")
        return
    events = raw_history
    action_events = [e for e in events if e.get("action") is not None]
    if not action_events:
        return
    assignee_kind = (t.get("meeting_action") or {}).get("assignee_kind")
    numbered = []
    bad_rev = False
    state = "open"
    terminal = False
    pending_submit = None
    last_review = None
    last_human_input = None
    prev_ts = None
    for idx, e in enumerate(events):
        ev_ts = None
        if "transitioned_at" in e and e["transitioned_at"] is not None:
            ev_ts = _time(e["transitioned_at"])
            if ev_ts is None or (prev_ts is not None and ev_ts < prev_ts):
                _append_unique(fails, f"lifecycle_timestamp_order_invalid:{aid}")
            else:
                prev_ts = ev_ts
        action = e.get("action")
        if action is None:
            if idx > 0:
                _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
            if e.get("review_decision") is not None:
                _append_unique(fails, f"lifecycle_review_unbound:{aid}")
            if e.get("human_input") is not None:
                _append_unique(fails, f"human_input_projection_mismatch:{aid}")
            continue
        if "accountable_owner" in e and e["accountable_owner"] is not None and e["accountable_owner"] != owner:
            _append_unique(fails, f"lifecycle_owner_mismatch:{aid}")
        ev_rev = None
        if action == "recover_input_recipient" and "revision" not in e:
            pass
        else:
            rev = e.get("revision")
            if type(rev) is not int or rev < 1:
                bad_rev = True
            else:
                ev_rev = rev
                numbered.append(rev)
        if action in {"submit", "return", "accept"}:
            if _ref_tuples(e.get("evidence_refs"), tenant) is None:
                _append_unique(fails, f"lifecycle_evidence_refs_invalid:{aid}")
        elif "evidence_refs" in e and e["evidence_refs"] is not None:
            if _ref_tuples(e["evidence_refs"], tenant, allow_empty=True) is None:
                _append_unique(fails, f"lifecycle_evidence_refs_invalid:{aid}")
        next_state = None
        if terminal:
            _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
        elif action == "recover_input_recipient":
            rec = e.get("recipient_recovery")
            resolution = rec.get("resolution") if isinstance(rec, dict) else None
            if assignee_kind == "human" or state != "waiting_for_input" or resolution not in {"retry_persona", "operator_input"}:
                _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
            else:
                next_state = "in_progress" if resolution == "retry_persona" else "waiting_for_input"
        elif action in _LIFECYCLE_ALLOWED:
            allowed_from, target_state = _LIFECYCLE_ALLOWED[action]
            if state not in allowed_from:
                _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
            else:
                next_state = target_state
        else:
            _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
        if next_state is not None:
            if "from_action_state" in e and e["from_action_state"] is not None and e["from_action_state"] != state:
                _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
            if "to_action_state" in e and e["to_action_state"] is not None and e["to_action_state"] != next_state:
                _append_unique(fails, f"lifecycle_transition_invalid:{aid}")
            state = next_state
            if action in {"accept", "retire_duplicate"}:
                terminal = True
        if action == "submit":
            if not e.get("transitioned_by") or e.get("accountable_owner") != owner:
                _append_unique(fails, f"lifecycle_submit_unbound:{aid}")
            pending_submit = e
        if action in {"return", "accept"}:
            dec = e.get("review_decision")
            if action == "return" and dec is None:
                if unavailable is not None and assignee_kind != "persona":
                    _append_unique(unavailable, f"Research:lifecycle_history.return.review_decision:{aid}")
            else:
                verifier = e.get("transitioned_by")
                if (not isinstance(dec, dict)
                        or dec.get("decision") != action
                        or pending_submit is None
                        or type(dec.get("submission_revision")) is not int
                        or dec["submission_revision"] != pending_submit.get("revision")
                        or (type(ev_rev) is int and dec["submission_revision"] != ev_rev - 1)
                        or not verifier
                        or dec.get("reviewed_by") != verifier
                        or verifier in {owner, pending_submit.get("transitioned_by")}
                        or not isinstance(dec.get("reason"), str) or not dec["reason"].strip()
                        or not isinstance(dec.get("review_source"), str) or not dec["review_source"].strip()
                        or not _refs_match(pending_submit.get("evidence_refs"), e.get("evidence_refs"), tenant)):
                    _append_unique(fails, f"lifecycle_review_unbound:{aid}")
            if isinstance(dec, dict) and "reviewed_at" in dec and dec["reviewed_at"] is not None:
                rev_ts = _time(dec["reviewed_at"])
                if rev_ts is None or (ev_ts is not None and rev_ts != ev_ts):
                    _append_unique(fails, f"lifecycle_timestamp_order_invalid:{aid}")
                elif ev_ts is None:
                    if prev_ts is not None and rev_ts < prev_ts:
                        _append_unique(fails, f"lifecycle_timestamp_order_invalid:{aid}")
                    else:
                        prev_ts = rev_ts
            pending_submit = None
            last_review = e
        elif "review_decision" in e and e["review_decision"] is not None:
            if (last_review is None or last_review.get("action") != "return"
                    or not isinstance(last_review.get("review_decision"), dict)
                    or e["review_decision"] != last_review["review_decision"]):
                _append_unique(fails, f"lifecycle_review_unbound:{aid}")
        if action == "provide_input":
            last_human_input = e.get("human_input")
        elif "human_input" in e and e["human_input"] is not None:
            if last_human_input is None or not _human_input_matches(e["human_input"], last_human_input, tenant):
                _append_unique(fails, f"human_input_projection_mismatch:{aid}")
    if bad_rev or (numbered and (
        numbered != list(range(1, len(numbered) + 1))
        or type(ticket_rev) is not int
        or ticket_rev != numbered[-1]
    )):
        _append_unique(fails, f"lifecycle_revision_unbound:{aid}")
    if t.get("action_state") != state:
        _append_unique(fails, f"lifecycle_final_state_mismatch:{aid}")
    if t.get("status") is not None:
        expected_closed = state in {"accepted", "superseded"}
        if (t["status"] == "closed") != expected_closed:
            _append_unique(fails, f"lifecycle_final_state_mismatch:{aid}")
    if last_review is None:
        if t.get("review_decision") is not None:
            _append_unique(fails, f"lifecycle_review_unbound:{aid}")
    elif isinstance(last_review.get("review_decision"), dict):
        if t.get("review_decision") != last_review["review_decision"]:
            _append_unique(fails, f"lifecycle_review_unbound:{aid}")


def _projection_refs_ok(raw_refs, tenant):
    if raw_refs is None:
        return True
    if not isinstance(raw_refs, list):
        return False
    seen = set()
    for r in raw_refs:
        if not isinstance(r, dict):
            return False
        if "tenant_id" in r and r["tenant_id"] != tenant:
            return False
        kind = r.get("kind")
        if kind in {"research_note", "research_artifact"}:
            rid, chk = r.get("artifact_id"), r.get("checksum")
            if not isinstance(rid, str) or not rid or not isinstance(chk, str) or not chk:
                return False
            key = (kind, rid)
        elif kind == "meeting_case_item":
            key = (kind, r.get("artifact_id"), r.get("meeting_id"), r.get("case_file_id"))
        elif kind is not None or r.get("artifact_id") is not None:
            key = (kind, r.get("artifact_id"), r.get("checksum"), r.get("meeting_id"), r.get("case_file_id"), r.get("source_id"))
        else:
            key = _digest(r)
        if key in seen:
            return False
        seen.add(key)
    return True


def _latest_action_revision(ticket, action):
    return max(
        (e["revision"] for e in _rows(ticket.get("lifecycle_history"))
         if e.get("action") == action and type(e.get("revision")) is int),
        default=None,
    )


def _evidence(ticket, refs, actor, fails, unavailable, fetch, *,
              expected_revision=None, expected_action=None, require_current=False):
    aid, tenant = ticket["ticket_id"], ticket.get("tenant_id")
    if not isinstance(refs, list) or not 1 <= len(refs) <= 8 or len(_rows(refs)) != len(refs) or not actor:
        fails.append(f"evidence_or_actor_missing:{aid}")
        return "unresolved", []
    if require_current or expected_action not in {"submit", "provide_input"} or type(expected_revision) is not int:
        is_current = True
    else:
        latest = _latest_action_revision(ticket, expected_action)
        is_current = (latest is not None and expected_revision == latest)
    notes = {n.get("note_id"): n for n in _rows(ticket.get("evidence_notes"))}
    has_historical_receipts = "historical_evidence_receipts" in ticket
    raw_receipts = ticket.get("historical_evidence_receipts")
    used_historical_receipt = False
    used_current_note = False
    used_owner_artifact = False
    verified_ids = []
    seen_refs = set()
    for ref in _rows(refs):
        rid, kind = ref.get("artifact_id"), ref.get("kind")
        if not rid or kind not in {"research_note", "research_artifact"} or ref.get("tenant_id") != tenant:
            fails.append(f"evidence_not_owner_artifact:{aid}")
            continue
        ref_key = (kind, rid, ref.get("checksum"), ref.get("tenant_id"))
        if ref_key in seen_refs:
            fails.append(f"evidence_unresolved:{aid}:{rid}")
            continue
        seen_refs.add(ref_key)
        if kind == "research_note":
            if not is_current and has_historical_receipts:
                if not isinstance(raw_receipts, list):
                    fails.append(f"evidence_unresolved:{aid}:{rid}")
                    continue
                by_id = [r for r in _rows(raw_receipts) if r.get("note_id") == rid]
                if not by_id:
                    unavailable.append(f"Research:evidence_notes:{aid}:{rid}")
                    continue
                matched = [
                    r for r in by_id
                    if type(r.get("revision")) is int
                    and r["revision"] == expected_revision
                    and r.get("action") == expected_action
                ]
                if len(matched) != 1:
                    fails.append(f"evidence_unresolved:{aid}:{rid}")
                    continue
                rec = matched[0]
                src_digest = rec.get("source_refs_digest")
                src_count = rec.get("source_refs_count")
                valid = (
                    rec.get("current") is False
                    and rec.get("tenant_id") == tenant
                    and rec.get("ticket_id") == aid
                    and rec.get("actor_id") == actor
                    and _is_sha256(ref.get("checksum"))
                    and rec.get("checksum") == ref["checksum"]
                    and rec.get("digest_verified") is True
                    and rec.get("body_present") is True
                    and type(rec.get("body_bytes")) is int
                    and rec["body_bytes"] > 0
                    and "body" not in rec
                    and "title" not in rec
                    and "source_refs" not in rec
                    and type(src_count) is int
                    and 0 <= src_count <= 8
                    and _is_sha256(src_digest)
                )
                if not valid:
                    fails.append(f"evidence_unresolved:{aid}:{rid}")
                else:
                    used_historical_receipt = True
                    verified_ids.append(rid)
                continue
            note = notes.get(rid)
            if not note:
                unavailable.append(f"Research:evidence_notes:{aid}:{rid}")
                continue
            bound = {"tenant_id": tenant, "ticket_id": aid, "actor_id": actor}
            payload = {"note_id": rid, "id": rid, "title": note.get("title"), "body": note.get("body"),
                       "source_refs": note.get("source_refs"), "_meeting_binding": bound}
            if (any(note.get(k) != v for k, v in bound.items()) or not note.get("body")
                    or not ref.get("checksum") or _digest(payload) != ref["checksum"]
                    or note.get("checksum") != ref["checksum"]):
                fails.append(f"evidence_unresolved:{aid}:{rid}")
            else:
                used_current_note = True
                verified_ids.append(rid)
        else:
            if fetch is None:
                unavailable.append(f"Research:artifact:{aid}:{rid}:read_unavailable")
                continue
            artifact, err = read(fetch, "/api/v1/research/artifacts/" + quote(str(rid), safe=""))
            if err:
                unavailable.append(f"Research:artifact:{aid}:{rid}:{err}")
            elif (artifact.get("artifact_id") != rid or artifact.get("tenant_id") != tenant
                  or not ref.get("checksum") or artifact.get("checksum") != ref["checksum"]
                  or not any(artifact.get(k) for k in ("summary", "result", "metrics"))):
                fails.append(f"evidence_unresolved:{aid}:{rid}")
            else:
                used_owner_artifact = True
                verified_ids.append(rid)
    if used_historical_receipt:
        proof_scope = "historical_owner_receipt_metadata_only"
    elif used_current_note:
        proof_scope = "current_body_digest"
    elif used_owner_artifact:
        proof_scope = "owner_artifact_readback"
    else:
        proof_scope = "unresolved"
    return proof_scope, verified_ids


def check_ticket(action, t, meeting, scope, fetch, unavailable):
    """Join the assignment, deterministic ticket identity, owner, series and citations."""
    aid, mid = action.get("action_id"), meeting.get("meeting_id")
    fails = []
    origin = t.get("meeting_action") or {}
    if (not isinstance(origin, Mapping) or not aid or t.get("ticket_id") != aid
            or t.get("action_id") != aid or action.get("ticket_id") != aid):
        return {}, ["ticket_not_canonical"]
    if t.get("tenant_id") != scope[0]:
        fails.append(f"ticket_wrong_tenant:{aid}")
    if origin.get("meeting_id") != mid:
        fails.append(f"ticket_wrong_meeting:{aid}")
    if (origin.get("meeting_type"), origin.get("subject_ref")) != scope[1:]:
        fails.append(f"ticket_wrong_series:{aid}")
    source = origin.get("source_action_id")
    if (not source or source != action.get("source_action_id")
            or aid != "rt-action-" + _digest([scope[0], mid, source])[:32]):
        fails.append(f"ticket_origin_identity_mismatch:{aid}")
    if (not t.get("owner") or t["owner"] != t.get("assignee") or t["owner"] != action.get("assignee")
            or origin.get("assignee_kind") != action.get("assignee_kind")
            or origin.get("assignee_kind") not in {"persona", "human"}):
        fails.append(f"ticket_owner_mismatch:{aid}")
    for key in ("deliverable", "acceptance_criterion"):
        if not origin.get(key) or origin[key] != action.get(key):
            fails.append(f"ticket_{key}_mismatch:{aid}")
    if not (origin.get("due_at") or origin.get("next_review")):
        fails.append(f"ticket_due_or_review_missing:{aid}")
    cited = {i.get("item_id") for i in _rows(meeting.get("case_file_items")) if i.get("excerpt")}
    sources = origin.get("source_refs")
    if (not isinstance(sources, list) or not sources or sources != action.get("source_refs")
            or any(not isinstance(s, str) or s not in cited for s in sources)):
        if meeting.get("private_items_withheld"):
            unavailable.append(f"Consultation:case_file_items.source_refs:{aid}")
        else:
            fails.append(f"recorded_source_unresolved:{aid}")
    state = t.get("action_state")
    if state not in OPEN_STATES | EVIDENCE_STATES:
        fails.append(f"ticket_state_invalid:{aid}")
    summary = {"ticket_id": aid, "state": state, "owner": t.get("owner"),
               "assignee_kind": origin.get("assignee_kind"), "revision": t.get("revision"),
               "submitted": bool(_event(t, "submit")), "accepted": state == "accepted"}
    _check_lifecycle_history(t, fails, unavailable)
    if state in EVIDENCE_STATES:
        submit = _event(t, "submit")
        actor = submit.get("transitioned_by")
        summary["submitter"] = actor
        if not actor or submit.get("accountable_owner") != t.get("owner"):
            fails.append(f"submitter_missing_or_unbound:{aid}")
        if not _refs_match(submit.get("evidence_refs"), t.get("evidence_refs"), t.get("tenant_id")):
            fails.append(f"submission_evidence_mismatch:{aid}")
        _evidence(t, t.get("evidence_refs"), actor, fails, unavailable, fetch,
                  expected_revision=submit.get("revision"), expected_action="submit", require_current=True)
        if origin.get("assignee_kind") != "persona":
            for ev in _rows(t.get("lifecycle_history")):
                if ev.get("action") == "submit" and ev.get("revision") != submit.get("revision"):
                    _evidence(t, ev.get("evidence_refs"), ev.get("transitioned_by"), fails, unavailable, fetch,
                              expected_revision=ev.get("revision"), expected_action="submit")
        if state in {"accepted", "returned"}:
            review = _event(t, "accept" if state == "accepted" else "return")
            decision = t.get("review_decision") or {}
            verifier = review.get("transitioned_by")
            summary["verifier"] = verifier
            if not verifier or verifier != decision.get("reviewed_by"):
                fails.append(f"verifier_missing:{aid}")
            if verifier and verifier in {actor, t.get("owner")}:
                fails.append(f"submitter_is_verifier:{aid}")
            if (not decision.get("reason") or not decision.get("review_source")
                    or review.get("review_decision") != decision
                    or decision.get("submission_revision") != submit.get("revision")
                    or not _refs_match(review.get("evidence_refs"), submit.get("evidence_refs"), t.get("tenant_id"))):
                fails.append(f"review_receipt_unbound:{aid}")
    return summary, fails


def _retired_duplicate(ticket, originals, meeting_id):
    """A frozen historical mistake is resolved only by a bound terminal owner event.

    Never rewrite minutes or infer completion from a chair comment. The real
    original still has to satisfy the ordinary submission/correction checks.
    """
    disposition = ticket.get("duplicate_disposition") or {}
    if not isinstance(disposition, dict):
        return False
    original = next((t for t in originals if t.get("ticket_id") == disposition.get("original_ticket_id")), None)
    if not original:
        return False
    origin, prior = ticket.get("meeting_action") or {}, original.get("meeting_action") or {}
    history = _rows(ticket.get("lifecycle_history"))
    event = history[-1] if history else {}
    revision = disposition.get("original_revision")
    return (ticket.get("action_state") == "superseded" and ticket.get("status") == "closed"
            and type(ticket.get("revision")) is int and ticket["revision"] == 1 and len(history) == 2
            and history[0].get("to_status") == "open" and history[0].get("from_status") is None
            and not history[0].get("action")
            and not ticket.get("required_actor") and bool(ticket.get("closed_at"))
            and not any(ticket.get(k) for k in ("submitted_at", "reviewed_at", "review_decision", "human_input",
                                                "input_request", "evidence_refs", "linked_artifacts", "linked_experiments"))
            and ticket.get("tenant_id") == original.get("tenant_id")
            and ticket.get("owner") == original.get("owner")
            and origin.get("assignee_kind") == prior.get("assignee_kind") == "persona"
            and all(origin.get(k) and origin.get(k) == prior.get(k) for k in ("meeting_type", "subject_ref"))
            and origin.get("source_action_id") == original.get("ticket_id") != ticket.get("ticket_id")
            and origin.get("meeting_id") == disposition.get("duplicate_meeting_id") == meeting_id
            and disposition.get("original_meeting_id") == prior.get("meeting_id") != meeting_id
            and type(revision) is int and revision > 0
            and bool(disposition.get("reason")) and bool(disposition.get("recorded_by"))
            and event.get("action") == "retire_duplicate" and event.get("revision") == 1
            and event.get("from_action_state") == "open" and event.get("to_action_state") == "superseded"
            and event.get("to_status") == "closed" and event.get("duplicate_disposition") == disposition
            and event.get("transitioned_by") == disposition.get("recorded_by")
            and event.get("transitioned_at") == disposition.get("recorded_at") == ticket.get("closed_at")
            and bool(event.get("idempotency_key")) and bool(event.get("command_digest"))
            and any(e.get("action") == "return" and e.get("revision") == revision
                    and (e.get("review_decision") or {}).get("decision") == "return"
                    and (e.get("review_decision") or {}).get("review_source") == meeting_id
                    for e in _rows(original.get("lifecycle_history"))))


def check_next_meeting(tickets, m1, m2, unavailable, fetch):
    """Use frozen owner snapshots; today's acceptance never excuses an omission."""
    fails = []
    mid, m2id = m1["meeting_id"], m2["meeting_id"]
    prior = {p.get("action_id"): p for p in _rows(m2.get("prior_actions"))}
    reviews = {p.get("action_id"): p for p in _rows(m2.get("prior_action_reviews"))}
    if len(prior) != len(_rows(m2.get("prior_actions"))) or len(reviews) != len(_rows(m2.get("prior_action_reviews"))):
        fails.append("m2_duplicate_action_records")
    citations = set()
    for rnd in _rows(m2.get("rounds")):
        for pos in _rows(rnd.get("positions")):
            for c in pos.get("citations") or []:
                cid = c.get("item_id") or c.get("source_id") if isinstance(c, dict) else c
                if isinstance(cid, str):
                    citations.add(cid.removeprefix("meeting_action:"))
    receipt = m2.get("action_read") or {}
    pages = receipt.get("pages") or {}
    scan_ok = (receipt.get("status") == "ok" and set(pages) == {"outstanding", "submitted", "reviewed"}
               and all(p.get("status") == "ok" and not p.get("has_more") and not p.get("next_page_token")
                       for p in pages.values()))
    if receipt.get("status") != "ok" or set(pages) != {"outstanding", "submitted", "reviewed"}:
        unavailable.append("Consultation:action_read.pages")
    elif any(p.get("status") != "ok" or p.get("has_more") or p.get("next_page_token") for p in pages.values()):
        unavailable.append("Consultation:action_read.pages:incomplete")
    if (receipt.get("scan") or {}).get("evidence_failed"):
        unavailable.append("Consultation:action_read.scan.evidence_failed")
    if any((p.get("owner_query") or {}).get("subject_ref", _series(m2)[1]) != _series(m2)[1]
           or (p.get("owner_query") or {}).get("meeting_type", _series(m2)[0]) != _series(m2)[0]
           for p in pages.values()):
        fails.append("m2_owner_query_wrong_series")
    presented, answered, reviewed_revisions = [], [], []
    for t in tickets:
        aid = t["ticket_id"]
        snap = prior.get(aid)
        if not snap:
            if scan_ok:
                fails.append(f"missing_opportunity:{aid}")
            else:
                unavailable.append(f"Consultation:prior_actions:{aid}:scan_incomplete")
            continue
        # action_snapshot intentionally omits type/subject; the stable series is
        # bound by M2's recorded owner queries and this canonical M1 ticket.
        events = _rows(t.get("lifecycle_history"))
        snap_rev = snap.get("revision")
        if (snap.get("meeting_id") != mid or snap.get("owner") != t.get("owner")
                or ("ticket_id" in snap and snap.get("ticket_id") != aid)
                or ("acceptance_criterion" in snap
                    and snap.get("acceptance_criterion") != (t.get("meeting_action") or {}).get("acceptance_criterion"))):
            fails.append(f"prior_action_wrong_origin:{aid}")
        if "review_decision" in snap and snap["review_decision"] is not None:
            expected_dec = _expected_review_decision_at(events, snap_rev, snap.get("state"))
            if expected_dec is None or snap["review_decision"] != expected_dec:
                _append_unique(fails, f"prior_action_wrong_origin:{aid}")
        if "human_input" in snap and snap["human_input"] is not None:
            prior_inputs = (
                [e for e in events if e.get("action") == "provide_input"
                 and type(e.get("revision")) is int and e["revision"] <= snap_rev]
                if type(snap_rev) is int else []
            )
            expected_hi = max(prior_inputs, key=lambda e: e["revision"]).get("human_input") if prior_inputs else None
            if expected_hi is None or not _human_input_matches(snap["human_input"], expected_hi, t.get("tenant_id")):
                _append_unique(fails, f"prior_action_wrong_origin:{aid}")
        presented.append(aid)
        if snap.get("state") in EVIDENCE_STATES:
            submit_event = None
            if type(snap_rev) is int and snap_rev >= 1:
                if snap.get("state") == "submitted":
                    submits = [
                        e for e in events
                        if e.get("action") == "submit"
                        and type(e.get("revision")) is int
                        and e["revision"] == snap_rev
                    ]
                    if len(submits) == 1:
                        submit_event = submits[0]
                else:
                    target_action = "accept" if snap.get("state") == "accepted" else "return"
                    reviews_at_rev = [
                        e for e in events
                        if e.get("action") == target_action
                        and type(e.get("revision")) is int
                        and e["revision"] == snap_rev
                    ]
                    if len(reviews_at_rev) == 1:
                        sub_rev = (reviews_at_rev[0].get("review_decision") or {}).get("submission_revision")
                        if type(sub_rev) is int and 1 <= sub_rev < snap_rev:
                            submits = [
                                e for e in events
                                if e.get("action") == "submit"
                                and type(e.get("revision")) is int
                                and e["revision"] == sub_rev
                            ]
                            if (len(submits) == 1
                                    and _refs_match(reviews_at_rev[0].get("evidence_refs"),
                                                    submits[0].get("evidence_refs"), t.get("tenant_id"))):
                                submit_event = submits[0]
            if snap.get("evidence_omitted") or not snap.get("evidence_available"):
                unavailable.append(f"Consultation:prior_actions.evidence_available:{aid}")
            if (not submit_event or not snap.get("evidence_refs")
                    or not _refs_match(submit_event.get("evidence_refs"), snap.get("evidence_refs"), t.get("tenant_id"))
                    or submit_event.get("accountable_owner") != t.get("owner")):
                fails.append(f"submitted_evidence_not_presented:{aid}")
            else:
                submitted_at = _time(submit_event.get("transitioned_at"))
                if not submitted_at:
                    unavailable.append(f"Research:lifecycle_history.submit.transitioned_at:{aid}")
                elif _time(m2.get("created_at")) and submitted_at > _time(m2.get("created_at")):
                    fails.append(f"m2_snapshot_from_future:{aid}")
                proof_scope, verified_ids = _evidence(
                    t, snap["evidence_refs"], submit_event.get("transitioned_by"), fails, unavailable, fetch,
                    expected_revision=submit_event["revision"], expected_action="submit",
                )
                latest_submit = _latest_action_revision(t, "submit")
                rev_scope = (
                    "current"
                    if latest_submit is not None and submit_event["revision"] == latest_submit
                    else "historical"
                )
                reviewed_revisions.append({
                    "ticket_id": aid,
                    "snapshot_revision": snap_rev,
                    "submission_revision": submit_event["revision"],
                    "scope": rev_scope,
                    "proof_scope": proof_scope,
                    "verified_artifact_ids": verified_ids,
                })
            review = reviews.get(aid)
            if review:
                criterion = (t.get("meeting_action") or {}).get("acceptance_criterion")
                review_bad = (
                    not isinstance(review.get("reason"), str) or not review["reason"].strip()
                    or review.get("decision") not in {"accept", "return"}
                    or ("ticket_id" in review and review.get("ticket_id") != aid)
                    or ("submitted_revision" in review and (
                        type(review.get("submitted_revision")) is not int
                        or review["submitted_revision"] != snap_rev
                        or (submit_event is not None and review["submitted_revision"] != submit_event.get("revision"))
                    ))
                    or ("evidence_refs" in review and (
                        not _refs_match(review.get("evidence_refs"), snap.get("evidence_refs"), t.get("tenant_id"))
                        or (submit_event is not None
                            and not _refs_match(review.get("evidence_refs"), submit_event.get("evidence_refs"), t.get("tenant_id")))
                    ))
                    or ("acceptance_criterion" in review and (
                        not isinstance(review.get("acceptance_criterion"), str)
                        or not review["acceptance_criterion"].strip()
                        or review["acceptance_criterion"] != criterion
                        or ("acceptance_criterion" in snap and review["acceptance_criterion"] != snap.get("acceptance_criterion"))
                    ))
                )
                if review_bad:
                    fails.append(f"m2_review_invalid:{aid}")
                if not any(e.get("action") == review.get("decision")
                           and (e.get("review_decision") or {}).get("review_source") == m2id
                           and (e.get("review_decision") or {}).get("decision") == review.get("decision")
                           and (e.get("review_decision") or {}).get("reason") == review.get("reason")
                           and (e.get("review_decision") or {}).get("submission_revision") == snap.get("revision")
                           and (submit_event is None
                                or (e.get("review_decision") or {}).get("submission_revision") == submit_event.get("revision"))
                           and _refs_match(e.get("evidence_refs"), snap.get("evidence_refs"), t.get("tenant_id"))
                           and e.get("transitioned_by") not in {None, "", t.get("owner"),
                                                                (submit_event or {}).get("transitioned_by")}
                           and (e.get("review_decision") or {}).get("reviewed_by") == e.get("transitioned_by")
                           for e in _rows(t.get("lifecycle_history"))):
                    fails.append(f"m2_review_not_recorded:{aid}")
            if not review and aid not in citations:
                fails.append(f"decision_neither_reviews_nor_cites:{aid}")
            else:
                answered.append(aid)
        elif aid in reviews:
            fails.append(f"m2_review_invalid:{aid}")
    if any(p.get("meeting_id") == m2id for p in prior.values()):
        fails.append("prior_actions_include_current_meeting")
    # A valid return does not excuse issuing that same owner identity as new
    # work in the same synthesis. Read every actually issued M2 ticket back
    # from Research; independent work (even for the same owner) remains valid.
    identities = set(prior) | {t["ticket_id"] for t in tickets}
    new_work = []
    actions = _rows(m2.get("actions"))
    if len(actions) > MAX_ACTIONS:
        fails.append("m2_excess_actions")
        actions = actions[:MAX_ACTIONS]
    for action in actions:
        source, aid = action.get("source_action_id"), action.get("action_id")
        if action.get("state") == "rejected" and not action.get("ticket_id"):
            new_work.append({"source_action_id": source, "status": "rejected"})
            continue
        collision = isinstance(source, str) and source.strip().removeprefix("meeting_action:") in identities
        new_work.append({"ticket_id": aid, "source_action_id": source,
                         "status": "original_identity_collision" if collision else "independent"})
        if not isinstance(aid, str) or not aid:
            fails.append("m2_new_action_missing_ticket")
            continue
        ticket, err = read(fetch, TICKET_PATH.format(quote(aid, safe="")))
        if err:
            unavailable.append(f"Research:m2_ticket:{aid}:{err}")
            continue
        _, errors = check_ticket(action, ticket, m2,
                                 (tickets[0].get("tenant_id"), *_series(m2)) if tickets else
                                 (m2.get("tenant_id"), *_series(m2)), fetch, unavailable)
        if collision and _retired_duplicate(ticket, tickets, m2id):
            new_work[-1]["status"] = "retired_duplicate"
            # All the adoption, tenant, series, owner and citation joins above
            # still apply; only this strictly verified terminal state is allowed.
            errors = [e for e in errors if e != f"ticket_state_invalid:{aid}"]
        elif collision:
            fails.append(f"m2_new_action_reuses_original_ticket:{aid}:{source}")
        fails.extend(errors)
    return {"presented": presented, "decision_answered": answered, "new_work": new_work,
            "reviewed_revisions": reviewed_revisions}, fails


def _human_observed(t, fails, unavailable, fetch):
    is_human_assignee = (t.get("meeting_action") or {}).get("assignee_kind") == "human"
    events = _rows(t.get("lifecycle_history"))
    aid = t["ticket_id"]
    owner = t.get("owner")
    internal_actors = {"consultation-svc", "persona-pool-cycle", owner}
    fails_start, unavail_start = len(fails), len(unavailable)
    _check_lifecycle_history(t, fails)
    observed = False
    open_request = None
    last_action_rev = 0
    last_provide_rev = 0
    last_provide = None
    ticket_rev = t.get("revision")

    for idx, event in enumerate(events):
        action = event.get("action")
        if action == "request_input":
            if open_request is not None:
                fails.append(f"human_request_unanswered:{aid}")
            req_rev = event.get("revision")
            rev_ok = (
                type(req_rev) is int
                and req_rev >= 1
                and req_rev > last_action_rev
                and (type(ticket_rev) is not int or req_rev <= ticket_rev)
            )
            if not rev_ok:
                fails.append(f"human_input_revision_unbound:{aid}")
            else:
                last_action_rev = req_rev
            req = event.get("input_request")
            req_ok = isinstance(req, dict) and bool(req.get("human_actor_id")) and bool(req.get("reason"))
            if not req_ok:
                fails.append(f"human_request_unbound:{aid}")
            open_request = {
                "req": req if isinstance(req, dict) else {},
                "eff_rev": req_rev if rev_ok else None,
                "recovered": False,
                "valid": rev_ok and req_ok,
            }
        elif action == "recover_input_recipient":
            if open_request is None or open_request["recovered"]:
                fails.append(f"human_recovery_unbound:{aid}")
                continue
            open_request["recovered"] = True
            rev_ok = True
            if "revision" in event and event["revision"] is not None:
                ev_rev = event["revision"]
                eff_rev = open_request["eff_rev"]
                rev_ok = (
                    type(ev_rev) is int
                    and ev_rev >= 1
                    and ev_rev > last_action_rev
                    and (eff_rev is None or ev_rev > eff_rev)
                    and (type(ticket_rev) is not int or ev_rev <= ticket_rev)
                )
                if not rev_ok:
                    fails.append(f"human_input_revision_unbound:{aid}")
                    open_request["valid"] = False
                else:
                    open_request["eff_rev"] = ev_rev
                    last_action_rev = ev_rev
            rec = event.get("recipient_recovery")
            resolution = rec.get("resolution") if isinstance(rec, dict) else None
            former = open_request["req"].get("human_actor_id")
            actor_bad = (
                event.get("transitioned_by") is not None
                and (not event.get("transitioned_by") or event.get("transitioned_by") in internal_actors)
            )
            from_bad = (
                isinstance(rec, dict)
                and rec.get("from_actor") is not None
                and rec.get("from_actor") != former
            )
            if (
                is_human_assignee
                or resolution not in {"retry_persona", "operator_input"}
                or former not in internal_actors
                or actor_bad
                or from_bad
            ):
                fails.append(f"human_recovery_unbound:{aid}")
                open_request["valid"] = False
                if resolution == "retry_persona":
                    open_request = None
                continue
            if resolution == "retry_persona":
                if rec.get("to_actor") is not None and rec.get("to_actor") != owner:
                    fails.append(f"human_recovery_unbound:{aid}")
                open_request = None
                continue
            new_req = event.get("input_request")
            if (
                not isinstance(new_req, dict)
                or new_req.get("human_actor_id") != "operator"
                or not new_req.get("reason")
                or (rec.get("to_actor") is not None and rec.get("to_actor") != "operator")
            ):
                fails.append(f"human_recovery_unbound:{aid}")
                open_request["valid"] = False
                continue
            open_request["req"] = new_req
            open_request["valid"] = open_request["valid"] and rev_ok
        elif action == "provide_input":
            had_request = open_request is not None
            req_valid = open_request["valid"] if had_request else False
            eff_rev = open_request["eff_rev"] if had_request else None
            human = open_request["req"].get("human_actor_id") if had_request else None
            open_request = None
            if not had_request:
                fails.append(f"human_input_without_request:{aid}")
            ev_rev = event.get("revision")
            rev_ok = (
                type(ev_rev) is int
                and ev_rev >= 1
                and ev_rev > last_provide_rev
                and ev_rev > last_action_rev
                and (eff_rev is None or ev_rev > eff_rev)
                and (type(ticket_rev) is not int or ev_rev <= ticket_rev)
            )
            if not rev_ok:
                fails.append(f"human_input_revision_unbound:{aid}")
            else:
                last_provide_rev = ev_rev
                last_action_rev = ev_rev
            supplied = event.get("human_input")
            provider = event.get("transitioned_by")
            actor_ok = (
                isinstance(supplied, dict)
                and bool(provider)
                and supplied.get("provided_by") == provider
                and provider not in internal_actors
                and (human is None or human == "operator" or provider == human)
            )
            if not actor_ok:
                fails.append(f"human_input_actor_mismatch:{aid}")
            last_provide = (ev_rev, provider, supplied)
            if rev_ok and actor_ok:
                fails_before, unavail_before = len(fails), len(unavailable)
                _evidence(
                    t, supplied.get("evidence_refs"), provider, fails, unavailable, fetch,
                    expected_revision=ev_rev, expected_action="provide_input",
                )
                if (
                    had_request
                    and req_valid
                    and len(fails) == fails_before
                    and len(unavailable) == unavail_before
                    and any(
                        e.get("action") == "submit"
                        and e.get("accountable_owner") == owner
                        and type(e.get("revision")) is int
                        and e["revision"] > ev_rev
                        for e in events[idx + 1:]
                    )
                ):
                    observed = True
        elif action is not None:
            if open_request is not None:
                fails.append(f"human_request_unanswered:{aid}")
                open_request = None
            if type(event.get("revision")) is int:
                if event["revision"] <= last_action_rev:
                    _append_unique(fails, f"human_input_revision_unbound:{aid}")
                else:
                    last_action_rev = event["revision"]

    if open_request is not None and t.get("action_state") != "waiting_for_input":
        fails.append(f"human_request_unanswered:{aid}")

    current_human = t.get("human_input")
    if current_human is not None:
        proj_ok = False
        if last_provide is not None and isinstance(current_human, dict):
            _last_rev, last_actor, last_supplied = last_provide
            proj_ok = (
                current_human.get("provided_by") == last_actor
                and _human_input_matches(current_human, last_supplied, t.get("tenant_id"))
            )
        if not proj_ok:
            fails.append(f"human_input_projection_mismatch:{aid}")

    if is_human_assignee and bool(_event(t, "submit")):
        observed = True

    return observed and len(fails) == fails_start and len(unavailable) == unavail_start


def check_pending_recipient(t, fetch, fails, unavailable):
    """Prove the original waiting ticket is actionable in the authenticated inbox.

    This observation never counts as a real response, submission or acceptance.
    Named-human history remains valid; the writer controls who may assign it.
    """
    if t.get("action_state") != "waiting_for_input":
        return None
    aid = t["ticket_id"]
    request = t.get("input_request") or {}
    recipient = request.get("human_actor_id")
    proof = {"ticket_id": aid, "recipient": recipient, "revision": t.get("revision"), "status": "unverified"}
    if (not recipient or recipient != t.get("required_actor") or not request.get("reason")
            or recipient in {"consultation-svc", "persona-pool-cycle", t.get("owner")}):
        fails.append(f"human_recipient_unreachable:{aid}")
        return proof
    item, err = read(fetch, "/bff/management/human-inbox/" + quote("meeting_action:" + aid, safe=""))
    if err:
        unavailable.append(f"BFF:human_recipient:{aid}:{err}")
        return proof
    if (item.get("ticket_id") != aid or item.get("required_actor") != recipient
            or item.get("revision") != t.get("revision") or item.get("owner") != t.get("owner")
            or item.get("status") != "waiting_for_input" or item.get("response_action") != "provide_input"
            or item.get("can_respond") is not True or item.get("input_request") != request):
        fails.append(f"human_inbox_recipient_unbound:{aid}")
        return proof
    proof["status"] = "awaiting_real_human_input"
    return proof


def _cycles(fetch, packet_ids, tickets, scope, fails, unavailable):
    observed, submitted = [], set()
    packets, submission_packets = {}, {}
    for pid in packet_ids:
        p, err = read(fetch, PACKET_PATH.format(quote(pid, safe="")))
        if err:
            unavailable.append(f"Persona:packet:{pid}:{err}")
            continue
        cycle = p.get("persona_cycle") or {}
        obs = cycle.get("observe_bundle") or {}
        if p.get("packet_id") != pid or p.get("tenant_id") != scope[0] or obs.get("tenant_id") != scope[0]:
            fails.append(f"cycle_scope_mismatch:{pid}")
            continue
        packets[pid] = p
        rows = (obs.get("meeting_actions") or {}).get("runnable") or []
        for t in tickets:
            aid, owner = t["ticket_id"], t.get("owner")
            if obs.get("persona_id") != owner:
                continue
            assigned = next((r for r in _rows(rows) if r.get("ticket_id") == aid), None)
            if not assigned:
                continue
            if (assigned.get("owner") != owner or assigned.get("meeting_id") != t["meeting_action"]["meeting_id"]
                    or (assigned.get("meeting_type"), assigned.get("subject_ref")) != scope[1:]
                    or not _projection_refs_ok(assigned.get("evidence_refs"), scope[0])):
                fails.append(f"cycle_assignment_mismatch:{aid}")
                continue
            decisions = [d for d in _rows(cycle.get("decisions")) if d.get("kind") == "meeting_action"
                         and "facts:meeting_action_ticket:" + aid in (d.get("cited_case_file_item_ids") or [])]
            observed.append({"packet_id": pid, "ticket_id": aid,
                             "decision_states": [d.get("status") for d in decisions]})
            for plan in _rows(cycle.get("meeting_action_attempts")):
                if plan.get("ticket_id") != aid:
                    continue
                result, command = plan.get("result") or {}, plan.get("command") or {}
                if (plan.get("tenant_id") != scope[0] or plan.get("persona_id") != owner
                        or plan.get("packet_id") != pid):
                    fails.append(f"cycle_receipt_scope_mismatch:{aid}")
                    continue
                if result.get("status") != "submitted":
                    continue
                view = p.get("case_file_view") or {}
                cases = _rows(view.get("case_files"))
                cited_decisions = []
                for decision in decisions:
                    case = next((c for c in cases if c.get("case_file_id") == decision.get("case_file_id")
                                 and c.get("digest") == decision.get("case_file_digest")
                                 and c.get("persona_id") == owner), {})
                    items = {i.get("item_id") for g in (case.get("groups") or {}).values()
                             for i in _rows(g.get("items")) if i.get("excerpt")}
                    if (case and decision.get("status") == "submitted"
                            and all(cid in items for cid in decision.get("cited_case_file_item_ids") or [])):
                        cited_decisions.append(decision)
                if not cases:
                    unavailable.append(f"Persona:case_file_view.case_files:{pid}")
                    continue
                if not cited_decisions and any(c.get("private_items_withheld") for c in cases):
                    unavailable.append(f"Persona:case_file_view.cited_items:{pid}")
                    continue
                event = next((e for e in _rows(t.get("lifecycle_history"))
                              if e.get("action") == "submit" and e.get("idempotency_key") == command.get("idempotency_key")
                              and e.get("transitioned_by") == "persona-pool-cycle"), {})
                tool = cycle.get("tool_use") or {}
                if (not cited_decisions or command.get("action") != "submit"
                        or result.get("ticket_id") != aid or result.get("packet_id") != pid
                        or result.get("delivered_by") != owner or not plan.get("run_id")
                        or plan.get("run_id") != tool.get("run_id") or plan.get("run_ref") != tool.get("run_ref")
                        or result.get("run_id") != plan.get("run_id") or not plan.get("run_ref")
                        or result.get("run_ref") != plan.get("run_ref")
                        or event.get("revision") != command.get("expected_revision", -2) + 1
                        or not _submission_result_revision_ok(t, event, result, scope[0])
                        or not event or not _refs_match(event.get("evidence_refs"), result.get("evidence_refs"),
                                                        scope[0], left_require_tenant=True, right_require_tenant=False)):
                    fails.append(f"cycle_submission_unbound:{aid}")
                else:
                    plan_note = plan.get("note")
                    if plan_note is not None and plan_note != {}:
                        note_status, missing_nid = _verify_plan_note(t, event, result.get("evidence_refs"), plan_note)
                        if note_status == "unavailable":
                            _append_unique(unavailable, f"Research:evidence_notes:{aid}:{missing_nid}")
                        elif note_status != "ok":
                            _append_unique(fails, f"cycle_submission_unbound:{aid}")
                    submitted.add(aid)
                    submission_packets.setdefault(aid, set()).add(pid)
    return observed, submitted, packets, submission_packets


def _result_use(packets, submission_packets, tickets, scope, m2, fails, unavailable):
    """An assignment decision and a chair review cannot prove subsequent result use.

    The safe case projection omits subject_fields/evidence_refs. Bind those via
    the packet's recorded verified_results, then resolve the result item within
    the specific case id AND digest actually cited by the decision.
    """
    outcomes = []
    decider = scope[2].split(":", 1)[-1]
    for t in tickets:
        aid = t["ticket_id"]
        outcome = {"ticket_id": aid, "status": "not_yet_observed", "observed_packets": [], "used_packets": []}
        for pid, p in packets.items():
            cycle = p.get("persona_cycle") or {}
            obs = cycle.get("observe_bundle") or {}
            rows = [r for r in _rows((obs.get("meeting_actions") or {}).get("verified_results"))
                    if r.get("ticket_id") == aid]
            if not rows:
                continue
            if len(rows) != 1:
                fails.append(f"result_duplicate_records:{aid}:{pid}")
                continue
            row = rows[0]
            eligible_series = (scope[2] == "pool:" + decider and scope[1] == "MT-1" or
                               scope[2] == "persona:" + decider and scope[1] in {"MT-1", "MT-2", "MT-4"}
                               and (t.get("owner") == decider or scope[1] == "MT-2"
                                    and t["meeting_action"].get("assignee_kind") == "human"))
            if (obs.get("persona_id") != decider or p.get("persona_ids") != [decider]
                    or not eligible_series
                    or (row.get("meeting_type"), row.get("subject_ref")) != scope[1:]
                    or row.get("meeting_id") != t["meeting_action"]["meeting_id"]
                    or row.get("action_id") != aid or row.get("owner") != t.get("owner")
                    or row.get("assignee") != t.get("owner")
                    or row.get("assignee_kind") != t["meeting_action"].get("assignee_kind")):
                fails.append(f"result_scope_mismatch:{aid}:{pid}")
                continue
            outcome["observed_packets"].append(pid)
            outcome["status"] = "observed_unreviewed"
            if row.get("state") != "accepted" or row.get("accepted") is not True:
                continue
            review = next((e for e in reversed(_rows(t.get("lifecycle_history")))
                           if e.get("action") == "accept" and m2
                           and (e.get("review_decision") or {}).get("review_source") == m2.get("meeting_id")), {})
            decision = review.get("review_decision") or {}
            snapshot = next((s for s in _rows((m2 or {}).get("prior_actions")) if s.get("action_id") == aid), {})
            submit = next((e for e in _rows(t.get("lifecycle_history")) if e.get("action") == "submit"
                           and e.get("revision") == decision.get("submission_revision")), {})
            if (not review or snapshot.get("state") not in EVIDENCE_STATES
                    or not snapshot.get("evidence_available")):
                # Missing/open/withheld frozen inputs keep their existing M2
                # pending/unavailable verdict; current acceptance cannot fill them.
                continue
            if (not submit or review.get("transitioned_by") in {t.get("owner"), submit.get("transitioned_by")}
                    or not review.get("transitioned_by")
                    or decision.get("reviewed_by") != review.get("transitioned_by")
                    or ("ticket_id" in snapshot and snapshot.get("ticket_id") != aid)
                    or decision.get("decision") != "accept" or not decision.get("reason")
                    or decision.get("submission_revision") != snapshot.get("revision")
                    or not _refs_match(submit.get("evidence_refs"), snapshot.get("evidence_refs"), scope[0])
                    or row.get("review_decision") != decision or row.get("revision") != review.get("revision")
                    or row.get("review_status") != "accepted"
                    or not _refs_match(submit.get("evidence_refs"), row.get("evidence_refs"), scope[0],
                                       left_require_tenant=True, right_require_tenant=False)
                    or not _refs_match(submit.get("evidence_refs"), review.get("evidence_refs"), scope[0])
                    or any(row.get(k) != t["meeting_action"].get(k) for k in ("deliverable", "acceptance_criterion"))):
                fails.append(f"result_review_or_evidence_unbound:{aid}:{pid}")
                continue
            reviewed_at, started_at, closed_at = (_time(review.get("transitioned_at")),
                                                  _time(p.get("created_at")), _time(m2.get("closed_at")))
            if not reviewed_at or not started_at or not closed_at:
                unavailable.append(f"Research/Persona/Consultation:result_event_order:{aid}:{pid}")
                continue
            if (pid in submission_packets.get(aid, set()) or started_at <= reviewed_at or started_at <= closed_at):
                fails.append(f"result_decision_not_subsequent:{aid}:{pid}")
                continue
            outcome["status"] = "observed_but_not_used"
            item_id = "facts:meeting_action_result:" + aid
            cases = _rows((p.get("case_file_view") or {}).get("case_files"))
            for d in _rows(cycle.get("decisions")):
                if item_id not in (d.get("cited_case_file_item_ids") or []):
                    continue
                if (cycle.get("phase") != "terminal" or cycle.get("failure_reason") or p.get("status") != "closed"
                        or (d.get("kind"), d.get("status")) not in {
                            ("no_action", "no_action"), ("demand", "requires_owner_gate"),
                            ("widen_universe", "requires_owner_gate"), ("admit", "requires_owner_gate"),
                            ("mutate_request", "requires_owner_gate"), ("consult_request", "requires_owner_gate"),
                            ("harness_patch", "requires_owner_gate"), ("reweight", "deterministic_risk_only"),
                            ("remove", "deterministic_risk_only")}):
                    continue
                case = next((c for c in cases if c.get("case_file_id") == d.get("case_file_id")
                             and c.get("digest") and c["digest"] == d.get("case_file_digest")
                             and c.get("persona_id") == decider), {})
                if not case:
                    unavailable.append(f"Persona:case_file_view.decision_case:{aid}:{pid}")
                    continue
                items = {i.get("item_id"): i for g in (case.get("groups") or {}).values()
                         for i in _rows(g.get("items")) if i.get("excerpt")}
                item = items.get(item_id) or {}
                if (item.get("kind") != "meeting_action_result" or item.get("source_id") != aid
                        or item.get("source_owner") != "research-svc"
                        or any(cid not in items for cid in d.get("cited_case_file_item_ids") or [])):
                    unavailable.append(f"Persona:case_file_view.decision_result_item:{aid}:{pid}")
                    continue
                outcome["used_packets"].append(pid)
            if outcome["used_packets"]:
                outcome["status"] = "used"
        if outcome["used_packets"]:
            outcome["status"] = "used"
        outcomes.append(outcome)
    return outcomes


def check_return_feedback(packets, submission_packets, tickets, scope, fails, unavailable, fetch=None):
    """Conditionally join each real return to Observe, its cited public case and receipt.

    Public cases intentionally omit subject_fields. Validate correction contents
    against recorded Observe and only claim the public anchor/case citation here;
    actual broker prompt contents are covered by the normal-cycle PG test.
    No return is required for tickets accepted on their first submission.
    """
    outcomes = []
    for t in tickets:
        if t["meeting_action"].get("assignee_kind") != "persona":
            continue
        aid, owner = t["ticket_id"], t.get("owner")
        events = _rows(t.get("lifecycle_history"))
        returns = [e for e in events if e.get("action") == "return"]
        if t.get("action_state") == "returned" and not returns:
            unavailable.append(f"Research:lifecycle_history.return:{aid}")
        if not returns:
            outcomes.append({"ticket_id": aid, "status": "pending" if t.get("action_state") == "returned"
                             else "not_applicable", "returns": []})
            continue
        outcome = {"ticket_id": aid, "status": "pending", "returns": []}
        for returned_idx, returned in enumerate(events):
            if returned.get("action") != "return":
                continue
            rev, review = returned.get("revision"), returned.get("review_decision") or {}
            item = {"returned_revision": rev, "status": "pending", "seen_packets": [], "resubmitted_packets": []}
            outcome["returns"].append(item)
            prior_idx, prior = next(
                ((i, e) for i, e in enumerate(events)
                 if e.get("action") == "submit" and e.get("revision") == review.get("submission_revision")),
                (None, {}),
            )
            if not review:
                unavailable.append(f"Research:lifecycle_history.return.review_decision:{aid}")
                continue
            if (type(rev) is not int or type(review.get("submission_revision")) is not int
                    or review["submission_revision"] != rev - 1 or not prior
                    or prior_idx is None or prior_idx >= returned_idx
                    or review.get("decision") != "return"
                    or any(not isinstance(review.get(k), str) or not review[k].strip() or len(review[k]) > cap
                           for k, cap in (("reason", 2000), ("review_source", 256),
                                          ("reviewed_by", 256), ("reviewed_at", 256)))
                    or review.get("reviewed_by") != returned.get("transitioned_by")
                    or review.get("reviewed_by") in {owner, prior.get("transitioned_by")}
                    or prior.get("accountable_owner") != owner
                    or not _refs_match(prior.get("evidence_refs"), returned.get("evidence_refs"), scope[0])):
                fails.append(f"return_review_unbound:{aid}:{rev}")
                continue
            prior_ts, ret_ts = _time(prior.get("transitioned_at")), _time(returned.get("transitioned_at"))
            if not prior_ts or not ret_ts:
                unavailable.append(f"Research:lifecycle_history.return_order:{aid}:{rev}")
                continue
            if ret_ts < prior_ts:
                fails.append(f"return_review_unbound:{aid}:{rev}")
                continue
            refs = prior.get("evidence_refs")
            if (not isinstance(refs, list) or not 1 <= len(refs) <= 8 or len(_rows(refs)) != len(refs)
                    or any(r.get("kind") not in {"research_note", "research_artifact"}
                           or not r.get("artifact_id") or not r.get("checksum")
                           or r.get("tenant_id") != scope[0] for r in _rows(refs))):
                fails.append(f"return_prior_evidence_unbound:{aid}:{rev}")
                continue
            _evidence(t, refs, prior.get("transitioned_by"), fails, unavailable, fetch,
                      expected_revision=prior.get("revision"), expected_action="submit")
            # The correction remains current across owner start and assigned
            # human input. Bind every intervening owner snapshot, stopping at
            # the first new submission/review; a later return is another loop.
            active = {rev: returned}
            corrected = {}
            for event in events[returned_idx + 1:]:
                if event.get("action") == "submit":
                    corrected = event
                    break
                if event.get("action") in {"return", "accept"}:
                    break
                previous_event = active[max(active)]
                action = event.get("action")
                recovery = event.get("recipient_recovery") or {}
                expected_state = "waiting_for_input" if (action == "request_input" or
                    (action == "recover_input_recipient" and recovery.get("resolution") == "operator_input")) else "in_progress"
                previous_state = previous_event.get("to_action_state", "returned")
                request = event.get("input_request") or {}
                human = event.get("human_input") or {}
                valid_actor = event.get("transitioned_by") in {owner, "persona-pool-cycle"}
                if action == "provide_input":
                    request = previous_event.get("input_request") or {}
                    human_refs = human.get("evidence_refs")
                    valid_actor = (previous_state == "waiting_for_input"
                        and bool(request.get("human_actor_id"))
                        and event.get("transitioned_by") == human.get("provided_by")
                        and (request["human_actor_id"] == "operator"
                             or event.get("transitioned_by") == request["human_actor_id"])
                        and event.get("transitioned_by") not in {owner, "persona-pool-cycle", "consultation-svc"}
                        and isinstance(human_refs, list) and 1 <= len(human_refs) <= 8
                        and len(_rows(human_refs)) == len(human_refs)
                        and all(r.get("tenant_id") == scope[0] and r.get("artifact_id") and r.get("checksum")
                                and r.get("kind") in {"research_note", "research_artifact"} for r in human_refs))
                if action == "recover_input_recipient":
                    former = (previous_event.get("input_request") or {}).get("human_actor_id")
                    valid_actor = (previous_state == "waiting_for_input"
                        and former in {owner, "persona-pool-cycle", "consultation-svc"}
                        and recovery.get("from_actor") == former and bool(recovery.get("reason"))
                        and recovery.get("resolution") in {"retry_persona", "operator_input"}
                        and event.get("transitioned_by") not in {None, "", owner, "persona-pool-cycle", "consultation-svc"}
                        and recovery.get("to_actor") == (owner if expected_state == "in_progress" else "operator")
                        and (expected_state == "in_progress" or
                             (request.get("human_actor_id") == "operator" and bool(request.get("reason")))))
                if (action not in {"start", "request_input", "provide_input", "recover_input_recipient"}
                        or type(event.get("revision")) is not int or event["revision"] != max(active) + 1
                        or event.get("accountable_owner") != owner or not valid_actor
                        or not _time(event.get("transitioned_at")) or not _time(previous_event.get("transitioned_at"))
                        or _time(event["transitioned_at"]) < _time(previous_event["transitioned_at"])
                        or event.get("review_decision") != review
                        or not _refs_match(refs, event.get("evidence_refs"), scope[0])
                        or event.get("from_action_state") != previous_state
                        or event.get("to_action_state") != expected_state
                        or (action == "start" and previous_state != "returned")
                        or (action == "request_input" and (previous_state not in {"returned", "in_progress"}
                            or not request.get("reason") or not request.get("human_actor_id")))):
                    fails.append(f"return_transition_unbound:{aid}:{rev}")
                    break
                active[event["revision"]] = event
            if corrected:
                corrected_ts = _time(corrected.get("transitioned_at"))
                latest_ts = _time(active[max(active)].get("transitioned_at"))
                if corrected_ts and latest_ts and corrected_ts < latest_ts:
                    fails.append(f"return_transition_unbound:{aid}:{rev}")
            for pid, p in packets.items():
                cycle = p.get("persona_cycle") or {}
                obs = cycle.get("observe_bundle") or {}
                rows = [r for r in _rows((obs.get("meeting_actions") or {}).get("runnable"))
                        if r.get("ticket_id") == aid and type(r.get("revision")) is int
                        and r["revision"] in active and (r.get("state") == "returned"
                            or r.get("review_decision") or r.get("prior_submission")
                            or r.get("return_feedback_unavailable"))]
                if not rows:
                    continue
                if len(rows) != 1:
                    fails.append(f"return_duplicate_records:{aid}:{pid}")
                    continue
                row = rows[0]
                snapshot = active[row["revision"]]
                previous = row.get("prior_submission") or {}
                previous_refs = previous.get("evidence_refs")
                if (p.get("packet_id") != pid or p.get("tenant_id") != scope[0]
                        or obs.get("tenant_id") != scope[0] or obs.get("persona_id") != owner
                        or p.get("persona_ids") != [owner]
                        or row.get("action_id") != aid or row.get("owner") != owner
                        or row.get("accountable_persona_id") != owner
                        or row.get("assignee") != owner or row.get("assignee_kind") != "persona"
                        or row.get("meeting_id") != t["meeting_action"].get("meeting_id")
                        or (row.get("meeting_type"), row.get("subject_ref")) != scope[1:]
                        or any(row.get(k) != t["meeting_action"].get(k)
                               for k in ("deliverable", "acceptance_criterion"))):
                    fails.append(f"return_scope_mismatch:{aid}:{pid}")
                    continue
                if (row.get("state") != snapshot.get("to_action_state", "returned")
                        or row.get("state") not in {"returned", "in_progress"}
                        or row.get("review_decision") != review or row.get("accepted") is not False
                        or previous.get("status") != "returned_prior_work"
                        or previous.get("revision") != review["submission_revision"]
                        or not isinstance(previous_refs, list) or not 1 <= len(previous_refs) <= 8
                        or len(_rows(previous_refs)) != len(previous_refs)
                        or any(r.get("tenant_id", scope[0]) != scope[0] for r in _rows(previous_refs))
                        or not _refs_match(prior.get("evidence_refs"), previous.get("evidence_refs"), scope[0],
                                           left_require_tenant=True, right_require_tenant=False)
                        or _refs(row.get("evidence_refs")) & _refs(previous.get("evidence_refs"))):
                    if row.get("return_feedback_unavailable") or row.get("source_unavailable"):
                        unavailable.append(f"Persona:observe_bundle.return_feedback:{aid}:{pid}")
                    else:
                        fails.append(f"return_feedback_unbound:{aid}:{pid}")
                    continue
                human_refs = (snapshot.get("human_input") or {}).get("evidence_refs")
                if not _projection_refs_ok(row.get("evidence_refs"), scope[0]):
                    fails.append(f"return_human_evidence_unbound:{aid}:{pid}" if human_refs
                                 else f"return_feedback_unbound:{aid}:{pid}")
                    continue
                if human_refs and (row.get("human_input") is not True
                        or not _refs(human_refs) <= _refs(row.get("evidence_refs"))
                        or any(r.get("tenant_id", scope[0]) != scope[0] for r in _rows(row.get("evidence_refs")))):
                    fails.append(f"return_human_evidence_unbound:{aid}:{pid}")
                    continue
                returned_at, started_at = _time(returned.get("transitioned_at")), _time(p.get("created_at"))
                if not returned_at or not started_at:
                    unavailable.append(f"Research/Persona:return_event_order:{aid}:{pid}")
                    continue
                snapshot_at = _time(snapshot.get("transitioned_at"))
                if started_at < returned_at or (snapshot_at and started_at < snapshot_at):
                    fails.append(f"return_packet_before_review:{aid}:{pid}")
                    continue
                next_event = next((e for e in events if type(e.get("revision")) is int
                                   and e["revision"] == row["revision"] + 1), {})
                advanced_at = _time(next_event.get("transitioned_at"))
                # Owner timestamps have second precision; equal stamps cannot
                # establish a stale read within the same normal cycle.
                if advanced_at and started_at > advanced_at:
                    fails.append(f"return_packet_stale:{aid}:{pid}")
                    continue
                anchor = "facts:meeting_action_ticket:" + aid
                cases = _rows((p.get("case_file_view") or {}).get("case_files"))
                cited = False
                cited_states = set()
                for decision in _rows(cycle.get("decisions")):
                    if decision.get("kind") != "meeting_action" or anchor not in (decision.get("cited_case_file_item_ids") or []):
                        continue
                    case = next((c for c in cases if c.get("case_file_id") == decision.get("case_file_id")
                                 and c.get("digest") and c["digest"] == decision.get("case_file_digest")
                                 and c.get("persona_id") == owner), {})
                    items = {i.get("item_id"): i for g in (case.get("groups") or {}).values()
                             for i in _rows(g.get("items")) if i.get("excerpt")}
                    fact = items.get(anchor) or {}
                    if (fact.get("kind") != "meeting_action_ticket" or fact.get("source_id") != aid
                            or fact.get("source_owner") != "research-svc"
                            or any(cid not in items for cid in decision.get("cited_case_file_item_ids") or [])):
                        unavailable.append(f"Persona:case_file_view.return_decision_anchor:{aid}:{pid}")
                        continue
                    cited = True
                    cited_states.add(decision.get("status"))
                if not cited:
                    if not cases:
                        unavailable.append(f"Persona:case_file_view.return_decision_case:{aid}:{pid}")
                    continue
                request_bound = True
                for plan in _rows(cycle.get("meeting_action_attempts")):
                    command, result = plan.get("command") or {}, plan.get("result") or {}
                    if (plan.get("ticket_id") != aid or command.get("action") != "request_input"
                            or result.get("status") != "waiting_for_input"):
                        continue
                    event = active.get(row["revision"] + 1, {})
                    request = event.get("input_request") or {}
                    tool = cycle.get("tool_use") or {}
                    if (event.get("action") != "request_input"
                            or "waiting_for_input" not in cited_states
                            or event.get("transitioned_by") != "persona-pool-cycle"
                            or event.get("idempotency_key") != command.get("idempotency_key")
                            or command.get("expected_revision") != row["revision"]
                            or command.get("reason") != request.get("reason")
                            or command.get("human_actor_id") != request.get("human_actor_id")
                            or plan.get("tenant_id") != scope[0] or plan.get("persona_id") != owner
                            or plan.get("packet_id") != pid or result.get("packet_id") != pid
                            or result.get("ticket_id") != aid or result.get("delivered_by") != owner
                            or result.get("revision") != event.get("revision")
                            or not plan.get("run_id") or not plan.get("run_ref")
                            or any(plan.get(k) != tool.get(k) or plan.get(k) != result.get(k)
                                   for k in ("run_id", "run_ref"))):
                        fails.append(f"return_request_receipt_unbound:{aid}:{pid}")
                        request_bound = False
                if not request_bound:
                    continue
                item["seen_packets"].append(pid)
                item["status"] = "seen"
            # A request and the eventual corrected receipt may be in different
            # normal cycles. _cycles already binds submit command/run/case/owner.
            for pid, p in packets.items():
                cycle = p.get("persona_cycle") or {}
                for plan in _rows(cycle.get("meeting_action_attempts")):
                    command, result = plan.get("command") or {}, plan.get("result") or {}
                    if plan.get("ticket_id") != aid or result.get("status") != "submitted":
                        continue
                    if not corrected or command.get("idempotency_key") != corrected.get("idempotency_key"):
                        continue
                    started_at = _time(p.get("created_at"))
                    latest_at = _time(active[max(active)].get("transitioned_at"))
                    submitted_at = _time(corrected.get("transitioned_at"))
                    assigned = [r for r in _rows(((cycle.get("observe_bundle") or {}).get("meeting_actions") or {}).get("runnable"))
                                if r.get("ticket_id") == aid]
                    if not assigned:
                        continue  # no owner observation/receipt proof supplied yet
                    if (pid not in submission_packets.get(aid, set())
                            or p.get("persona_ids") != [owner]
                            or len(assigned) != 1 or assigned[0].get("revision") != max(active)
                            or assigned[0].get("owner") != owner
                            or assigned[0].get("action_id") != aid
                            or assigned[0].get("accountable_persona_id") != owner
                            or assigned[0].get("assignee") != owner or assigned[0].get("assignee_kind") != "persona"
                            or assigned[0].get("accepted") is not False
                            or any(assigned[0].get(k) != t["meeting_action"].get(k)
                                   for k in ("meeting_id", "meeting_type", "subject_ref", "deliverable", "acceptance_criterion"))
                            or assigned[0].get("state") != active[max(active)].get("to_action_state", "returned")
                            or _refs(assigned[0].get("evidence_refs")) & _refs(refs)
                            or not _projection_refs_ok(assigned[0].get("evidence_refs"), scope[0])
                            or any(r.get("tenant_id", scope[0]) != scope[0] for r in _rows(assigned[0].get("evidence_refs")))
                            or not _refs((active[max(active)].get("human_input") or {}).get("evidence_refs"))
                                   <= _refs(assigned[0].get("evidence_refs"))
                            or command.get("expected_revision") != max(active)
                            or corrected.get("revision") != max(active) + 1
                            or not _submission_result_revision_ok(t, corrected, result, scope[0])
                            or corrected.get("accountable_owner") != owner
                            or not started_at or not latest_at or not submitted_at
                            or started_at < latest_at or started_at > submitted_at
                            or _ref_tuples(corrected.get("evidence_refs"), scope[0]) is None
                            or _refs(corrected.get("evidence_refs")) == _refs(prior.get("evidence_refs"))):
                        fails.append(f"return_corrected_receipt_unbound:{aid}:{pid}")
                        continue
                    item["resubmitted_packets"].append(pid)
            # Multiple packets can be supplied in either order.
            if item["resubmitted_packets"] and item["seen_packets"] and any(
                    _time(packets[seen].get("created_at")) <= _time(packets[receipt].get("created_at"))
                    for seen in item["seen_packets"] for receipt in item["resubmitted_packets"]):
                item["status"] = "resubmitted"
        statuses = {item["status"] for item in outcome["returns"]}
        outcome["status"] = "pending" if "pending" in statuses else "seen" if "seen" in statuses else "resubmitted"
        outcomes.append(outcome)
    return outcomes


def check_return_sources(packets, tickets, feedback, fails, unavailable=None):
    """Observe availability separately from an owner-verified natural resubmission.

    Historical packets lack reviewer_sources: unknown is neither inaccessible
    nor proof of a correction. Public meeting projections omit full case
    digests, so this reports the bound ordinary Observe, not a new owner read.
    """
    outcomes = []
    identity = lambda r: tuple(r.get(k) for k in ("kind", "artifact_id", "checksum", "meeting_id", "case_file_id"))
    by_ticket = {t["ticket_id"]: t for t in tickets}
    for correction in feedback:
        tid = correction["ticket_id"]
        t = by_ticket[tid]
        for returned in correction["returns"]:
            item = {"ticket_id": tid, "returned_revision": returned["returned_revision"],
                    "status": "legacy_unrecorded", "accessible_packets": [], "resubmitted_packets": []}
            for pid in returned["seen_packets"]:
                cycle = packets[pid].get("persona_cycle") or {}
                row = next((r for r in _rows(((cycle.get("observe_bundle") or {}).get("meeting_actions") or {}).get("runnable"))
                            if r.get("ticket_id") == tid), {})
                meta = row.get("reviewer_sources")
                if not isinstance(meta, dict):
                    continue
                review = row.get("review_decision") or {}
                if (meta.get("meeting_id") != review.get("review_source")
                        or meta.get("submission_revision") != review.get("submission_revision")):
                    fails.append(f"return_source_snapshot_unbound:{tid}:{pid}")
                    continue
                if meta.get("status") == "unavailable":
                    item["status"] = "unavailable_in_observe"
                    continue
                refs = [r for r in _rows(row.get("evidence_refs")) if r.get("kind") == "meeting_case_item"
                        and r.get("meeting_id") == meta.get("meeting_id")]
                if (meta.get("status") not in {"ok", "partial"} or not meta.get("checksum") or not refs
                        or any(r.get("checksum") != meta["checksum"]
                               or r.get("case_file_id") != meta.get("case_file_id") for r in refs)):
                    fails.append(f"return_source_snapshot_unbound:{tid}:{pid}")
                    continue
                item["accessible_packets"].append(pid)
                approved = {identity(r) for r in _rows(row.get("evidence_refs"))}
                reviewer = {identity(r) for r in refs}
                if pid not in returned["resubmitted_packets"]:
                    continue  # Accessible inputs alone never prove a model correction.
                for plan in _rows(cycle.get("meeting_action_attempts")):
                    if plan.get("ticket_id") != tid or (plan.get("result") or {}).get("status") != "submitted":
                        continue
                    note = plan.get("note")
                    if note is None or note == {}:
                        continue  # Historical packets did not expose a note/source selection.
                    command = plan.get("command") or {}
                    submit_event = next(
                        (e for e in _rows(t.get("lifecycle_history"))
                         if e.get("action") == "submit"
                         and e.get("idempotency_key") == command.get("idempotency_key")
                         and e.get("transitioned_by") == "persona-pool-cycle"),
                        {},
                    )
                    note_status, missing_nid = _verify_plan_note(
                        t, submit_event, (plan.get("result") or {}).get("evidence_refs"),
                        note, allow_historical_fallback=True,
                    )
                    selected = [
                        r for r in _rows(note.get("source_refs"))
                        if r.get("kind") == "meeting_case_item"
                    ] if isinstance(note, dict) else []
                    if note_status == "unavailable":
                        if unavailable is not None and missing_nid:
                            _append_unique(unavailable, f"Research:evidence_notes:{tid}:{missing_nid}")
                        if any(identity(r) not in approved for r in selected):
                            _append_unique(fails, f"return_source_note_unbound:{tid}:{pid}")
                        continue
                    if note_status != "ok" or any(identity(r) not in approved for r in selected):
                        _append_unique(fails, f"return_source_note_unbound:{tid}:{pid}")
                        continue
                    if reviewer & {identity(r) for r in selected}:
                        item["resubmitted_packets"].append(pid)
            if item["accessible_packets"]:
                item["status"] = "resubmitted_with_review_sources" if item["resubmitted_packets"] else "accessible_in_observe"
            outcomes.append(item)
    return outcomes


def check_chain(fetch: Fetch, m1_id: str | None, m2_id: str | None, *, expected_scope: tuple | None = None,
                packet_ids: list[str] | None = None, evidence_mode: str = "hosted_live") -> dict:
    if evidence_mode not in VALID_EVIDENCE_MODES:
        raise ValueError("invalid_evidence_mode")
    report = {"passed": False, "pending": False, "failed": [], "unavailable": [],
              "pending_observations": [], "tickets": [], "m1": m1_id, "m2": m2_id}
    fails, unavailable, pending = (report[k] for k in ("failed", "unavailable", "pending_observations"))

    def finish():
        report["denied"] = [s for s in unavailable if s.endswith((":http_401", ":http_403", ":denied"))]
        report["pending"] = bool(pending) and not fails and not unavailable
        report["passed"] = not (fails or unavailable or pending)
        report["verdict"] = ("violation" if fails else "denied" if report["denied"] else
                             "unavailable" if unavailable else "pending" if pending else "passed")
        report["verification_boundary"] = build_verification_boundary(
            report["verdict"],
            evidence_mode=evidence_mode,
            pending_observations=pending,
            not_applicable_reasons=_not_applicable_reasons(report),
        )
        return report

    if not m1_id:
        pending.append("m1_not_yet_observed")
        return finish()
    if m1_id == m2_id:
        fails.append("same_meeting_twice")
    if LEGACY_W47_MEETING_ID in (m1_id, m2_id):
        fails.append("legacy_w47_is_historical_context_not_proof")
    if fails:
        return finish()
    if not expected_scope or len(expected_scope) != 3 or not all(expected_scope):
        unavailable.append("Operator:expected_tenant_type_series_required")
        return finish()
    me, err = read(fetch, "/bff/me")
    if err:
        unavailable.append(f"BFF:authenticated_actor:{err}")
        return finish()
    actor = me.get("operator_id")
    if not actor or "operator" not in (me.get("roles") or []) or me.get("tenant_id") != expected_scope[0]:
        fails.append("authenticated_operator_or_tenant_mismatch")
        return finish()
    report["reader"] = {"actor_id": actor, "role": "operator", "tenant_id": me["tenant_id"]}
    m1, err = read(fetch, MEETING_PATH.format(quote(m1_id, safe="")))
    if err:
        unavailable.append(f"Consultation:M1:{err}")
        return finish()
    if (m1.get("meeting_id") != m1_id or _series(m1) != expected_scope[1:]
            or m1.get("tenant_id", expected_scope[0]) != expected_scope[0]):
        fails.append("m1_series_or_identity_mismatch")
    if m1.get("status") != "closed":
        pending.append("m1_not_closed")
    actions = _rows(m1.get("actions"))
    # Round-two work was issued before synthesis. Check the same Research
    # contract and subsequent opportunity without treating it as an adoption.
    in_round = m1.get("in_round_actions", [])
    if not isinstance(in_round, list) or len(in_round) > 1 or (in_round and not isinstance(in_round[0], dict)):
        fails.append("m1_invalid_in_round_actions")
        return finish()
    if in_round:
        row = in_round[0]
        tid = row.get("ticket_id")
        pointer = row.get("downstream")
        if (m1.get("status") != "closed" or not isinstance(tid, str) or not tid.strip()
                or row.get("action_id") != tid or row.get("dispatch_error")
                or not isinstance(row.get("state"), str) or row["state"] not in OPEN_STATES | EVIDENCE_STATES
                or row.get("tenant_id", expected_scope[0]) != expected_scope[0]
                or row.get("meeting_id", m1_id) != m1_id
                or not isinstance(pointer, Mapping) or pointer.get("id") != tid
                or pointer.get("target") != "research_tickets" or pointer.get("href") != TICKET_PATH.format(tid)):
            fails.append("m1_invalid_in_round_receipt")
            return finish()
        live = row.get("live_owner_status")
        if not isinstance(live, Mapping) or live.get("status") != "ok":
            denied = isinstance(live, Mapping) and live.get("status") == "denied"
            unavailable.append(f"Research:live_owner_status:{tid}:" + ("denied" if denied else "unavailable"))
        else:
            ticket = live.get("ticket")
            if (not isinstance(ticket, Mapping) or ticket.get("ticket_id") != tid or ticket.get("action_id") != tid
                    or ticket.get("meeting_id") != m1_id or ticket.get("tenant_id", expected_scope[0]) != expected_scope[0]):
                fails.append("m1_in_round_live_ticket_mismatch")
        actions.extend(in_round)
    if not actions:
        fails.append("m1_has_no_adopted_actions")
    if any(not isinstance(a.get("action_id"), str) or not a["action_id"].strip() for a in actions):
        fails.append("ticket_not_canonical")
        return finish()
    if len(actions) > MAX_ACTIONS or len({a["action_id"] for a in actions}) != len(actions):
        fails.append("m1_duplicate_or_excess_actions")
        return finish()
    tickets = []
    for action in actions:
        aid = str(action.get("action_id") or "")
        t, err = read(fetch, TICKET_PATH.format(quote(aid, safe="")))
        if err:
            unavailable.append(f"Research:ticket:{aid}:{err}")
            continue
        summary, errors = check_ticket(action, t, m1, expected_scope, fetch, unavailable)
        fails.extend(errors)
        if summary:
            report["tickets"].append(summary)
            tickets.append(t)
            if not summary["submitted"]:
                pending.append(f"owner_submission:{aid}")
            if not summary["accepted"]:
                pending.append(f"independent_acceptance:{aid}")
    report["m1_valid"] = not fails and not unavailable and m1.get("status") == "closed"
    human = [_human_observed(t, fails, unavailable, fetch) for t in tickets]
    recipient_proofs = [check_pending_recipient(t, fetch, fails, unavailable) for t in tickets]
    report["human_recipients"] = [p for p in recipient_proofs if p]
    if not any(human):
        pending.append("human_assignment_submission_or_request_input_resume_same_ticket")
    packet_ids = packet_ids or []
    if len(packet_ids) > MAX_PACKETS or len(set(packet_ids)) != len(packet_ids):
        fails.append("duplicate_or_excess_packets")
        return finish()
    report["cycles"], submitted, packets, submission_packets = _cycles(
        fetch, packet_ids, tickets, expected_scope, fails, unavailable)
    report["return_feedback"] = check_return_feedback(
        packets, submission_packets, tickets, expected_scope, fails, unavailable, fetch=fetch)
    report["return_sources"] = check_return_sources(packets, tickets, report["return_feedback"], fails, unavailable)
    for outcome in report["return_feedback"]:
        if outcome["status"] in {"pending", "seen"}:
            pending.append(f"persona_return_correction:{outcome['ticket_id']}:{outcome['status']}")
    persona = [t for t in tickets if t["meeting_action"].get("assignee_kind") == "persona"]
    if not persona:
        pending.append("persona_assignment_and_cycle_submission")
    for t in persona:
        if t["ticket_id"] not in submitted:
            pending.append(f"persona_cycle_submission_receipt_and_citations:{t['ticket_id']}")
    def results(m2):
        report["result_use"] = _result_use(packets, submission_packets, tickets, expected_scope, m2, fails, unavailable)
        for outcome in report["result_use"]:
            if outcome["status"] != "used":
                pending.append(f"subsequent_persona_decision_using_reviewed_result:{outcome['ticket_id']}")

    if not m2_id:
        results({})
        pending.append("m2_same_series_natural_review")
        return finish()
    m2, err = read(fetch, MEETING_PATH.format(quote(m2_id, safe="")))
    if err:
        unavailable.append(f"Consultation:M2:{err}")
        return finish()
    if (m2.get("meeting_id") != m2_id or _series(m2) != expected_scope[1:]
            or m2.get("tenant_id", expected_scope[0]) != expected_scope[0]):
        fails.append("m2_series_or_identity_mismatch")
    if m2.get("status") != "closed":
        pending.append("m2_not_closed")
        return finish()
    t1, t2 = _time(m1.get("closed_at")), _time(m2.get("created_at"))
    if not t1 or not t2 or t2 <= t1:
        fails.append("m2_not_after_m1")
    report["next_meeting"], errors = check_next_meeting(tickets, m1, m2, unavailable, fetch)
    fails.extend(errors)
    for t in tickets:
        if t["ticket_id"] not in report["next_meeting"]["decision_answered"]:
            pending.append(f"m2_submitted_evidence_and_decision:{t['ticket_id']}")
    results(m2)
    return finish()


def _replay_fetch(docs: Mapping[str, Any]) -> Fetch:
    def get(path: str) -> Any:
        if path not in docs:
            raise RuntimeError("replay_response_missing")
        body = docs[path]
        if not isinstance(body, dict):
            return copy.deepcopy(body)
        if "http_error" in body and body["http_error"] is not None:
            code = body["http_error"]
            if type(code) is int and code in (401, 403, 404, 429, 500, 502, 503, 504):
                raise RuntimeError(f"http_{code}")
            raise RuntimeError("replay_http_error_invalid")
        return copy.deepcopy(body)
    return get


def replay_chain(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Run deterministic offline L15 meeting-action replay with zero network calls."""
    def invalid(reason: str, *, source: str | None = None) -> dict[str, Any]:
        report = {
            "passed": False,
            "pending": False,
            "verdict": "unavailable",
            "failed": [],
            "unavailable": [f"Replay:{reason}"],
            "pending_observations": [],
            "tickets": [],
            "denied": [],
            "verification_boundary": build_verification_boundary(
                "unavailable", evidence_mode="deterministic_replay"
            ),
        }
        if source is not None:
            report["input_source"] = source
        return report

    if not isinstance(bundle, Mapping):
        return invalid("invalid_bundle_contract")
    input_source = bundle.get("input_source")
    operator_docs = bundle.get("operator_responses")
    if not isinstance(input_source, str) or not input_source.strip() or not isinstance(operator_docs, Mapping):
        return invalid("invalid_bundle_contract")
    source = input_source.strip()
    m1 = bundle.get("m1")
    m2 = bundle.get("m2")
    if (m1 is not None and not isinstance(m1, str)) or (m2 is not None and not isinstance(m2, str)):
        return invalid("invalid_bundle_contract", source=source)
    raw_scope = bundle.get("scope")
    if raw_scope is None:
        scope = None
    elif (isinstance(raw_scope, (list, tuple)) and len(raw_scope) == 3
          and all(isinstance(v, str) and v.strip() for v in raw_scope)):
        scope = tuple(v.strip() for v in raw_scope)
    else:
        return invalid("invalid_bundle_contract", source=source)
    raw_packets = bundle.get("packet_ids")
    if raw_packets is None:
        packet_ids = None
    elif isinstance(raw_packets, list) and all(isinstance(p, str) for p in raw_packets):
        packet_ids = list(raw_packets)
    else:
        return invalid("invalid_bundle_contract", source=source)
    viewer_docs = bundle.get("viewer_responses")
    if viewer_docs is not None and not isinstance(viewer_docs, Mapping):
        return invalid("invalid_bundle_contract", source=source)
    in_round_cfg = bundle.get("in_round")
    if in_round_cfg is not None:
        if not isinstance(in_round_cfg, Mapping):
            return invalid("invalid_bundle_contract", source=source)
        in_round_mid = in_round_cfg.get("meeting_id")
        in_round_ticket = in_round_cfg.get("expected_ticket")
        if ((in_round_mid is not None and not isinstance(in_round_mid, str))
                or (in_round_ticket is not None and not isinstance(in_round_ticket, Mapping))):
            return invalid("invalid_bundle_contract", source=source)
    wait_cfg = bundle.get("wait_evidence_readback")
    if wait_cfg is not None:
        if not isinstance(wait_cfg, Mapping):
            return invalid("invalid_bundle_contract", source=source)
        w_mid = wait_cfg.get("meeting_id")
        w_tid = wait_cfg.get("expected_ticket_id")
        w_list_path = wait_cfg.get("list_path")
        if (
            (w_mid is not None and not isinstance(w_mid, str))
            or (w_tid is not None and not isinstance(w_tid, str))
            or (w_list_path is not None and (not isinstance(w_list_path, str) or not w_list_path.strip()))
        ):
            return invalid("invalid_bundle_contract", source=source)

    try:
        operator_fetch = _replay_fetch(operator_docs)
        report = check_chain(
            operator_fetch,
            m1.strip() if isinstance(m1, str) and m1.strip() else None,
            m2.strip() if isinstance(m2, str) and m2.strip() else None,
            expected_scope=scope,
            packet_ids=packet_ids,
            evidence_mode="deterministic_replay",
        )
        if report.get("tickets"):
            if viewer_docs is None:
                report["unavailable"].append("Replay:viewer_responses_missing")
                report["passed"], report["pending"] = False, False
            elif scope is not None:
                report = check_viewer_negative(_replay_fetch(viewer_docs), report, scope)
        if in_round_cfg is not None:
            inround = check_in_round_evidence(
                operator_fetch,
                in_round_cfg.get("meeting_id"),
                expected_scope=scope,
                expected_ticket=in_round_cfg.get("expected_ticket"),
            )
            report["in_round_evidence"] = inround
            report["failed"] = list(report.get("failed") or []) + [
                f"in_round_evidence:{x}" for x in inround.get("failed") or []
            ]
            report["unavailable"] = list(report.get("unavailable") or []) + [
                f"in_round_evidence:{x}" for x in inround.get("unavailable") or []
            ]
            if inround.get("pending") and report.get("passed"):
                report["passed"], report["pending"] = False, True
            elif not inround.get("passed") and not inround.get("pending"):
                report["passed"], report["pending"] = False, False
        if wait_cfg is not None:
            wait_report = check_wait_evidence_readback(
                operator_fetch,
                wait_cfg.get("meeting_id"),
                expected_scope=scope,
                expected_ticket_id=wait_cfg.get("expected_ticket_id"),
                viewer_fetch=_replay_fetch(viewer_docs) if viewer_docs is not None else None,
                list_path=(
                    wait_cfg["list_path"].strip()
                    if isinstance(wait_cfg.get("list_path"), str) and wait_cfg["list_path"].strip()
                    else MEETINGS_WAIT_LIST_PATH
                ),
                evidence_mode="deterministic_replay",
            )
            report["wait_evidence_readback"] = wait_report
            report["failed"] = list(report.get("failed") or []) + [
                f"wait_evidence_readback:{x}" for x in wait_report.get("failed") or []
            ]
            report["unavailable"] = list(report.get("unavailable") or []) + [
                f"wait_evidence_readback:{x}" for x in wait_report.get("unavailable") or []
            ]
            if wait_report.get("pending"):
                if not report["failed"] and not report["unavailable"]:
                    report["passed"], report["pending"] = False, True
                else:
                    report["passed"], report["pending"] = False, False
            elif not wait_report.get("passed"):
                report["passed"], report["pending"] = False, False
        report["denied"] = [s for s in (report.get("unavailable") or []) if s.endswith((":http_401", ":http_403", ":denied"))]
        report["verdict"] = (
            "violation" if report["failed"]
            else "denied" if report["denied"]
            else "unavailable" if report["unavailable"]
            else "pending" if report["pending"]
            else "passed"
        )
        report["input_source"] = source
        report["verification_boundary"] = build_verification_boundary(
            report["verdict"],
            evidence_mode="deterministic_replay",
            pending_observations=report.get("pending_observations") or [],
            not_applicable_reasons=_not_applicable_reasons(report),
        )
    except Exception:
        return invalid("evaluation_error", source=source)
    return report


def _item_id(item):
    value = item.get("item_id")
    return value if isinstance(value, str) and value.strip() else None


def _alias_id(item):
    return str(item.get("item_id") or item.get("id") or "")


def _identity(item, chair):
    # Same defaults as services/consultation/meetings.py::_evidence_body, so arrival stamps
    # are ignored. Digest, not ==, so that revision 1, 1.0 and true remain different.
    item_id = _alias_id(item)
    return _digest({
        "kind": str(item.get("kind") or "chair_new_evidence"),
        "source_owner": str(item.get("source_owner") or chair),
        "excerpt": str(item.get("excerpt") or item.get("claim") or item_id),
        "source_id": str(item.get("source_id") or item_id),
        "subject_fields": item.get("subject_fields") or {},
        **{k: item[k] for k in EVIDENCE_PROVENANCE_KEYS if item.get(k) not in (None, "", {}, [])},
    })


def check_in_round_evidence(fetch: Fetch, meeting_id: str | None, *, expected_scope: tuple | None = None,
                            expected_ticket: Mapping[str, Any] | None = None) -> dict:
    """GET-only: did a chair return recorded DURING rounds 1-2 reach round 3 of the same meeting?

    Only an item with a non-blank string item_id, one consistent version under that id and an
    integer received_after_round of 1 or 2, listed in the owner-frozen
    evidence_cutoff, with a recorded round 3 and no not_used outcome counts as used.
    Preloaded (no stamp) items, a missing meeting field or an unreadable owner never pass.
    Bodies are never output; only item ids and counts.

    expected_ticket ({"ticket_id", optional "revision"/"checksum"}) additionally answers whether
    THAT Research ticket's return was used: the generic verdict stays independent and a
    different ticket's return or citation never satisfies it (report["named_ticket"]).
    """
    report = {"passed": False, "pending": False, "failed": [], "unavailable": [],
              "pending_observations": [], "meeting": meeting_id, "in_round_item_ids": [],
              "preloaded_item_ids": []}
    fails, unavailable, pending = (report[k] for k in ("failed", "unavailable", "pending_observations"))

    named = None
    if expected_ticket is not None:
        named = report["named_ticket"] = {"ticket_id": expected_ticket.get("ticket_id"),
                                          "status": "pending", "item_ids": [], "cited_item_ids": []}

    def finish():
        report["generic_verdict"] = ("violation" if fails else "unavailable" if unavailable else
                                     "pending" if pending else "passed")
        if named is not None and not named["item_ids"] and not (fails or unavailable or pending):
            pending.append("named_ticket_return_not_yet_observed")  # only other tickets arrived
        report["pending"] = bool(pending) and not fails and not unavailable
        report["passed"] = not (fails or unavailable or pending)
        report["verdict"] = ("violation" if fails else "unavailable" if unavailable else
                             "pending" if pending else "passed")
        if named is not None:
            if unavailable:
                named["status"] = "unavailable"
            elif named["status"] == "pending" and named["item_ids"] and not named["cited_item_ids"] \
                    and report["verdict"] == "passed":
                named["status"] = "not_used"  # present in-round, round 3 reviewed something else
            named["passed"] = named["status"] == "used"
            if named["status"] == "not_used":
                fails.append("named_ticket_return_not_used_by_round_three")
                report["verdict"], report["passed"] = "violation", False
        return report

    if named is not None and not str(named["ticket_id"] or "").strip():
        unavailable.append("Operator:expected_ticket_id_required")
        return finish()
    if not meeting_id:
        pending.append("in_round_return_not_yet_observed")
        return finish()
    if not expected_scope or len(expected_scope) != 3 or not all(expected_scope):
        unavailable.append("Operator:expected_tenant_type_series_required")
        return finish()
    m, err = read(fetch, MEETING_PATH.format(quote(meeting_id, safe="")))
    if err:
        unavailable.append(f"Consultation:meeting:{err}")
        return finish()
    if (m.get("meeting_id") != meeting_id or _series(m) != expected_scope[1:]
            or m.get("tenant_id", expected_scope[0]) != expected_scope[0]):
        fails.append("meeting_series_or_identity_mismatch")
        return finish()
    # The operator BFF projects case_file_items (stamped received_after_round) and rounds,
    # but not owner-only new_evidence/evidence_cutoff/evidence_outcome; read either shape.
    owner_items = _rows(m.get("new_evidence"))
    items = owner_items or [i for i in _rows(m.get("case_file_items")) if "received_after_round" in i]
    inround = [i for i in items if type(i.get("received_after_round")) is int
               and i["received_after_round"] in (1, 2)]
    report["in_round_item_ids"] = list(dict.fromkeys(filter(None, map(_item_id, inround))))
    report["preloaded_item_ids"] = list(dict.fromkeys(
        x for x in map(_item_id, items) if x and x not in report["in_round_item_ids"]))
    if any(_item_id(i) is None for i in inround):
        fails.append("in_round_item_identity_missing")
        return finish()
    versions = {}
    for i in _rows(m.get("new_evidence")) + _rows(m.get("case_file_items")):
        if _alias_id(i) in report["in_round_item_ids"]:  # preloaded items may carry only "id"
            versions.setdefault(_alias_id(i), set()).add(_identity(i, m.get("chair_persona_id") or ""))
    if any(len(v) > 1 for v in versions.values()):
        fails.append("in_round_item_identity_conflict")
        return finish()
    if named is not None:
        exp_rev = expected_ticket.get("revision")
        if exp_rev is not None and (type(exp_rev) is not int or exp_rev < 0):
            unavailable.append("Operator:invalid_expected_ticket_revision")
            return finish()
        exp_chk = expected_ticket.get("checksum")
        if exp_chk is not None and (not isinstance(exp_chk, str) or not exp_chk.strip()):
            unavailable.append("Operator:invalid_expected_ticket_checksum")
            return finish()

        def _same(i):
            if i.get("ticket_id") != named["ticket_id"]:
                return False
            if exp_rev is not None:
                got_rev = i.get("revision")
                if type(got_rev) is not int or got_rev != exp_rev:
                    return False
            if exp_chk is not None:
                got_chk = i.get("checksum")
                if not isinstance(got_chk, str) or got_chk != exp_chk:
                    return False
            return True

        mine = [i for i in inround if _same(i)]
        named["item_ids"] = list(dict.fromkeys(i["item_id"] for i in mine))
        if any(i.get("ticket_id") == named["ticket_id"] for i in inround) and not mine:
            fails.append("named_ticket_version_or_checksum_mismatch")
            return finish()
    if not inround:
        pending.append("in_round_return_not_yet_observed")  # a preloaded item never attests this
        return finish()
    if m.get("status") != "closed":
        pending.append("meeting_not_closed")
        return finish()
    round3 = [r for r in _rows(m.get("rounds")) if r.get("round") == 3]
    outcome = (m.get("evidence_outcome") or {}).get("status")
    if outcome == "not_used":
        fails.append("in_round_item_not_used_by_round_three")
    elif not any(_rows(r.get("positions")) for r in round3):
        fails.append("in_round_item_without_round_three")
    cutoff = m.get("evidence_cutoff")
    if cutoff is not None:  # owner-only view; absent in the operator projection
        frozen = set((cutoff or {}).get("item_ids") or [])
        if any(i not in frozen for i in report["in_round_item_ids"]):
            fails.append("in_round_item_missing_from_frozen_cutoff")
    if named is not None and named["item_ids"]:
        cited = {str(c) for r in round3 for p in _rows(r.get("positions"))
                 for c in (p.get("citations") or []) if isinstance(c, str)}
        named["cited_item_ids"] = list(dict.fromkeys(i for i in named["item_ids"] if i in cited))
        if named["cited_item_ids"] and not fails and outcome != "not_used":
            named["status"] = "used"
    return finish()


_READBACK_OWNER_UNAVAILABLE_PREFIXES = (
    "search_source_owner_",
    "search_source_read_budget_",
    "search_source_response_budget_",
)


def _safe_readback_reason(value: Any) -> str:
    raw = str(value or "").strip()
    if raw in {
        "test_source_forbidden",
        "private_source_forbidden",
        "search_source_bundle_mismatch",
        "search_source_not_accessible",
        "search_source_type_ineligible",
        "search_source_missing_citation",
        "search_source_identity_unavailable",
        "search_source_owner_unconfigured",
        "search_source_owner_unavailable",
        "search_source_owner_invalid_response",
        "search_source_read_budget_exceeded",
        "search_source_response_budget_exceeded",
    }:
        return raw
    if raw.startswith("search_source_owner_http_") and raw.removeprefix("search_source_owner_http_").isdigit():
        return raw
    return "search_source_owner_unavailable"


def check_archived_search_readback(
    evaluate: Callable[[str, str, str], dict[str, Any]],
    archived_cases: list[dict[str, Any]],
    *,
    readers: tuple[str, ...] = ("consultation_chair", "persona_ordinary"),
    ordinary_candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify frozen archived Search citations and optional ordinary source read-only.

    Outputs only fixed status/reason codes, counts and IDs — never raw source
    text, URLs or exception bodies. Distinguishes owner unavailability, missing
    ordinary public sources and actual eligibility violations.
    """
    report: dict[str, Any] = {
        "passed": False,
        "failed": [],
        "unavailable": [],
        "archived_negative_count": 0,
        "archived_cases": [],
        "ordinary_source": {"status": "none_available", "verified": False, "readers": {}},
    }
    fails = report["failed"]
    unavailable = report["unavailable"]

    def _call(reader: str, source_id: str, bundle_id: str) -> tuple[bool, str | None, str | None]:
        try:
            res = evaluate(reader, source_id, bundle_id)
        except ValueError as exc:
            return False, _safe_readback_reason(exc), None
        except Exception:
            return False, "search_source_owner_unavailable", None
        if not isinstance(res, dict) or not isinstance(res.get("eligible"), bool):
            return False, "search_source_owner_invalid_response", None
        if res["eligible"] is True:
            if res.get("knowledge_object_id", source_id) != source_id or res.get("evidence_bundle_id", bundle_id) != bundle_id:
                return False, "search_source_owner_invalid_response", None
            return True, None, str(res.get("source_type") or "") or None
        return False, _safe_readback_reason(res.get("reason")), None

    for case in archived_cases:
        mid = str(case.get("meeting_id") or "")
        case_out = {"meeting_id": mid, "citations": []}
        for cite in _rows(case.get("citations")):
            sid = str(cite.get("source_id") or "")
            bid = str(cite.get("evidence_bundle_id") or "")
            row: dict[str, Any] = {"source_id": sid, "evidence_bundle_id": bid, "readers": {}}
            for reader in readers:
                eligible, reason, _stype = _call(reader, sid, bid)
                if eligible:
                    row["readers"][reader] = {"status": "admitted"}
                    fails.append(f"archived_test_citation_admitted:{reader}:{mid}:{sid}")
                elif reason == "test_source_forbidden":
                    row["readers"][reader] = {"status": "rejected", "reason": reason}
                elif reason and reason.startswith(_READBACK_OWNER_UNAVAILABLE_PREFIXES):
                    row["readers"][reader] = {"status": "unavailable", "reason": reason}
                    unavailable.append(f"{reader}:{mid}:{sid}:{reason}")
                else:
                    row["readers"][reader] = {"status": "rejected", "reason": reason}
                    fails.append(f"archived_test_citation_unexpected_reason:{reader}:{mid}:{sid}:{reason}")
            case_out["citations"].append(row)
            report["archived_negative_count"] += 1
        report["archived_cases"].append(case_out)

    if ordinary_candidate is not None:
        sid = str(ordinary_candidate.get("source_id") or "")
        bid = str(ordinary_candidate.get("evidence_bundle_id") or "")
        ord_out: dict[str, Any] = {
            "source_id": sid,
            "evidence_bundle_id": bid,
            "status": "ineligible",
            "verified": False,
            "readers": {},
        }
        all_ok = True
        any_unavail = False
        for reader in readers:
            eligible, reason, stype = _call(reader, sid, bid)
            if eligible:
                ord_out["readers"][reader] = {"status": "eligible", "source_type": stype}
            elif reason and reason.startswith(_READBACK_OWNER_UNAVAILABLE_PREFIXES):
                ord_out["readers"][reader] = {"status": "unavailable", "reason": reason}
                unavailable.append(f"{reader}:ordinary:{sid}:{reason}")
                all_ok = False
                any_unavail = True
            else:
                ord_out["readers"][reader] = {"status": "ineligible", "reason": reason}
                fails.append(f"ordinary_source_rejected:{reader}:{sid}:{reason}")
                all_ok = False
        if all_ok and readers:
            ord_out["status"] = "eligible"
            ord_out["verified"] = True
        elif any_unavail:
            ord_out["status"] = "unavailable"
        report["ordinary_source"] = ord_out

    report["denied"] = [s for s in unavailable if s.endswith((":search_source_owner_http_401", ":search_source_owner_http_403"))]
    report["passed"] = not fails and not unavailable
    report["verdict"] = (
        "violation" if fails else "denied" if report["denied"] else "unavailable" if unavailable else "passed"
    )
    return report
