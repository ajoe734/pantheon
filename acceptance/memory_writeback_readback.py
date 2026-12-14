#!/usr/bin/env python3
"""Read-only AC1 check for MEMORY-WRITEBACK-WIRING-20261112.

Feed one trusted collector batch on stdin, with ACCEPTANCE_BACKEND_SHA set
independently from the deployed manifest. Do not replay the requests here:
GET /api/memory/retrieve calls mark_reused on each hit, persisting a counter.

The collector supplies natural_source_event_ids and three observations named
operator, committee and cross_persona. Each contains batch_id, backend_sha,
verified_caller (tenant_id, actor_id, actor_roles, session_id and for committee
session_persona_id from the established context), method, path, params, status
and body. Use decoded query fields and the original Memory response shape.
Omit headers, credentials and entry content. The collector owns authentication
and provenance. Query parameters alone are never evidence of identity.

Only the aggregate verdict may be retained. Exit 0 passed, 77 pending, 1 failed.
"""
from __future__ import annotations

import json
import os
import re
import sys

MAX_BYTES = 2 * 1024 * 1024
SHARED = "persona_and_committee"
PRIVATE = "persona_private"
POLICY = "governance-authz.v1"


class _Failed(Exception):
    """Only fixed reason codes may cross the reporting boundary."""


class _Pending(_Failed):
    pass


def _text(value):
    return isinstance(value, str) and value and value.strip() == value


def _request(observation, role, expected_sha):
    if not observation:
        raise _Pending("missing_observation")
    if not isinstance(observation, dict):
        raise _Failed("invalid_observation")
    if not observation.get("backend_sha"):
        raise _Pending("missing_version")
    if observation["backend_sha"] != expected_sha:
        raise _Failed("version_mismatch")
    if not _text(observation.get("batch_id")):
        raise _Pending("missing_batch")
    if observation.get("method") != "GET" or observation.get("path") != "/api/memory/retrieve":
        raise _Failed("wrong_endpoint")

    caller = observation.get("verified_caller")
    params = observation.get("params")
    if not isinstance(params, dict) or params.get("scope") != "persona" or not _text(params.get("persona_id")):
        raise _Failed("invalid_request")
    if not isinstance(caller, dict) or not _text(caller.get("tenant_id")):
        raise _Pending("missing_identity")
    fields = ["actor_id", "session_id"]
    if role == "consultation_session":
        fields.append("session_persona_id")
    for key in fields:
        if not _text(caller.get(key)) or not _text(params.get(key)):
            raise _Pending("missing_identity")
        if caller[key] != params[key]:
            raise _Failed("caller_mismatch")
    roles = caller.get("actor_roles")
    if not isinstance(roles, list) or role not in roles:
        raise _Pending("missing_role")
    # MemoryReviewClient may defer role selection to the verified token.
    requested = params.get("actor_roles")
    if requested not in (role, [role]) and not (requested in ("", [""]) and roles == [role]):
        raise _Failed("ambiguous_role")
    if observation.get("status") == 401:
        raise _Pending("missing_identity")
    return params, caller["tenant_id"]


def _hits(observation, tenant, persona, *, committee=False):
    if observation.get("status") != 200:
        raise _Failed("retrieve_failed")
    body = observation.get("body")
    if not isinstance(body, dict) or body.get("scope") != "persona":
        raise _Failed("invalid_response")
    authz = body.get("authz")
    if not isinstance(authz, dict) or authz.get("allowed") is not True:
        raise _Failed("authorization_unconfirmed")
    if authz.get("policy_version") != POLICY:
        raise _Failed("policy_version_mismatch")
    hits = body.get("hits")
    if (not isinstance(hits, list) or len(hits) > 100 or type(body.get("count")) is not int
            or body["count"] != len(hits)):
        raise _Failed("invalid_hit_count")
    entries = {}
    for hit in hits:
        if not isinstance(hit, dict) or hit.get("type") != "persona" or not isinstance(hit.get("entry"), dict):
            raise _Failed("invalid_hit")
        entry = hit["entry"]
        if entry.get("tenant_id") != tenant or entry.get("persona_id") != persona:
            raise _Failed("entry_scope_mismatch")
        visibility = entry.get("relevance_scope")
        if visibility not in (SHARED, PRIVATE):
            raise _Failed("unknown_visibility")
        if committee and visibility != SHARED:
            raise _Failed("private_hit")
        key, event = entry.get("memory_id"), entry.get("source_event_id")
        if not _text(key) or not _text(event) or key in entries:
            raise _Failed("invalid_entry_identity")
        entries[key] = (visibility, event)
    return entries


def _check(batch, sha):
    operator, committee, cross = (batch.get(name) for name in ("operator", "committee", "cross_persona"))
    op, tenant = _request(operator, "operator", sha)
    same, same_tenant = _request(committee, "consultation_session", sha)
    other, other_tenant = _request(cross, "consultation_session", sha)
    if not operator["batch_id"] == committee["batch_id"] == cross["batch_id"]:
        raise _Failed("mixed_batches")
    persona = op["persona_id"]
    if not tenant == same_tenant == other_tenant or not persona == same["persona_id"] == other["persona_id"]:
        raise _Failed("target_mismatch")
    if same["session_persona_id"] != persona or other["session_persona_id"] == persona:
        raise _Failed("wrong_session_scope")
    if same["session_id"] == other["session_id"]:
        raise _Failed("conflicting_session_binding")

    # A generic 403 can also mean Governance was unavailable or credentials
    # were invalid. Only the actual owner refusal proves the negative case.
    if cross.get("status") != 403 or cross.get("body") != {
        "detail": {"error": "memory_retrieve_unauthorized", "reason": "persona_scope_mismatch"}
    }:
        raise _Failed("cross_persona_denial_unconfirmed")

    baseline = _hits(operator, tenant, persona)
    visible = _hits(committee, tenant, persona, committee=True)
    for key, item in visible.items():
        if key in baseline and item != baseline[key]:
            raise _Failed("entry_identity_or_visibility_changed")

    # Different filters or disjoint top-k pages cannot prove isolation.
    filters = ("query", "tags", "subject_anchors", "memory_type", "review_required", "limit")
    for field in filters:
        default = {"query": "", "review_required": False, "limit": 10}.get(field)
        if not op.get(field, default) == same.get(field, default) == other.get(field, default):
            raise _Pending("different_queries")
    natural = batch.get("natural_source_event_ids")
    if not isinstance(natural, list) or not natural or not all(map(_text, natural)):
        raise _Pending("missing_natural_samples")
    events = set(natural)
    private = sum(vis == PRIVATE and event in events for vis, event in baseline.values())
    shared = sum(vis == SHARED and event in events for vis, event in baseline.values())
    if not private or not shared or not visible:
        raise _Pending("insufficient_samples")
    if not visible.keys() <= baseline.keys():
        raise _Pending("unmatched_page")
    if not any(event in events for _, event in visible.values()):
        raise _Pending("missing_shared_sample")
    return {"status": "passed", "backend_sha": sha, "policy_version": POLICY,
            "operator_private": private, "operator_shared": shared,
            "committee_hits": len(visible), "cross_persona_denied": 1}


def check_readback(batch, expected_sha):
    try:
        if not isinstance(batch, dict) or not batch:
            raise _Pending("missing_observations")
        if not expected_sha:
            raise _Pending("missing_version")
        if not isinstance(expected_sha, str) or not re.fullmatch("[0-9a-f]{40}", expected_sha):
            raise _Failed("invalid_version")
        return _check(batch, expected_sha)
    except _Pending as exc:
        return {"status": "pending", "reason": str(exc)}
    except _Failed as exc:
        return {"status": "failed", "reason": str(exc)}


def main():
    try:
        raw = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        batch = json.loads(raw) if raw.strip() else None
        result = check_readback(batch, os.environ.get("ACCEPTANCE_BACKEND_SHA"))
    except (ValueError, OSError, RecursionError):
        result = {"status": "failed", "reason": "invalid_input"}
    print(json.dumps(result, sort_keys=True))
    return {"passed": 0, "pending": 77, "failed": 1}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
