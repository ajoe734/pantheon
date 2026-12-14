"""Isolated Memory retrieval observations. No service calls or token fixtures."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from acceptance import memory_writeback_readback as probe

SHA = "a1" * 20


def hit(key, scope):
    return {"type": "persona", "entry": {
        "memory_id": key, "source_event_id": "event-" + key,
        "tenant_id": "tenant-a", "persona_id": "owner-a",
        "relevance_scope": scope, "content": {"summary": "sensitive text"},
    }}


def observation(role, session, session_owner, hits):
    params = {"scope": "persona", "persona_id": "owner-a", "query": "",
              "actor_id": "reader-" + role, "actor_roles": role, "session_id": session}
    if session_owner:
        params["session_persona_id"] = session_owner
    caller = {"tenant_id": "tenant-a", "actor_id": params["actor_id"], "actor_roles": [role],
              "session_id": session, "session_persona_id": session_owner}
    return {
        "batch_id": "batch-x", "backend_sha": SHA, "verified_caller": caller,
        "method": "GET", "path": "/api/memory/retrieve", "params": params,
        "status": 200 if hits is not None else 403,
        "body": {
            "scope": "persona", "count": len(hits), "hits": hits,
            "authz": {"allowed": True, "reason": "authorized", "policy_version": "governance-authz.v1"},
        } if hits is not None else {
            "detail": {"error": "memory_retrieve_unauthorized", "reason": "persona_scope_mismatch"}
        },
    }


@pytest.fixture
def batch():
    shared = hit("shared", "persona_and_committee")
    private = hit("private", "persona_private")
    return {
        "natural_source_event_ids": ["event-shared", "event-private"],
        "operator": observation("operator", "op", None, [private, shared]),
        "committee": observation("consultation_session", "meeting-a", "owner-a", [copy.deepcopy(shared)]),
        "cross_persona": observation("consultation_session", "meeting-b", "owner-b", None),
    }


def cli(raw):
    return subprocess.run(
        [sys.executable, str(Path(probe.__file__))], input=raw, text=True,
        env={**os.environ, "ACCEPTANCE_BACKEND_SHA": SHA}, capture_output=True, timeout=10,
    )


def test_only_aggregate_verdict_for_verified_matrix(batch):
    # The BFF can leave role selection to Memory. No overrides from query claims.
    batch["operator"]["params"]["actor_roles"] = ""
    batch["committee"]["params"]["actor_roles"] = ["consultation_session"]
    result = cli(json.dumps(batch))
    assert result.returncode == 0 and result.stderr == ""
    assert json.loads(result.stdout) == {
        "status": "passed", "backend_sha": SHA, "policy_version": "governance-authz.v1",
        "operator_private": 1, "operator_shared": 1, "committee_hits": 1, "cross_persona_denied": 1,
    }


@pytest.mark.parametrize("status,body", [
    (200, {"hits": [], "count": 0}),
    (200, {"hits": [hit("private", "persona_private")]}),
    (403, {"detail": {"error": "memory_retrieve_unauthorized", "reason": "governance_authz_unavailable"}}),
    (403, {"detail": {"error": "unauthorized", "reason": "persona_scope_mismatch"}}),
    (403, {"detail": {"error": "memory_retrieve_unauthorized", "reason": "persona_scope_mismatch"},
           "hits": [hit("private", "persona_private")]}),
    (503, None),
])
def test_only_governance_scope_denial_counts(batch, status, body):
    batch["cross_persona"].update(status=status, body=body)
    assert probe.check_readback(batch, SHA) == {
        "status": "failed", "reason": "cross_persona_denial_unconfirmed"}


@pytest.mark.parametrize("change", [
    {"relevance_scope": "persona_private"},
    {"relevance_scope": "unknown"},
    {"memory_id": "private", "source_event_id": "event-private"},
    {"source_event_id": "event-private"},
    {"persona_id": "owner-b"},
    {"tenant_id": "tenant-b"},
])
def test_committee_private_relabelled_or_foreign_hit_fails(batch, change):
    batch["committee"]["body"]["hits"][0]["entry"].update(change)
    assert probe.check_readback(batch, SHA)["status"] == "failed"


@pytest.mark.parametrize("reader", ["operator", "committee", "cross_persona"])
def test_query_alone_or_unauthenticated_is_pending(batch, reader):
    obs = batch[reader]
    obs["status"] = 401
    assert probe.check_readback(batch, SHA)["status"] == "pending"
    obs["status"] = 403 if reader == "cross_persona" else 200
    del obs["verified_caller"]
    assert probe.check_readback(batch, SHA) == {"status": "pending", "reason": "missing_identity"}


@pytest.mark.parametrize("change", [
    lambda b: b["committee"]["params"].update(session_persona_id="owner-b"),
    lambda b: b["cross_persona"]["params"].update(persona_id="owner-b"),
    lambda b: b["cross_persona"]["verified_caller"].update(tenant_id="tenant-b"),
    lambda b: b["operator"]["params"].update(actor_id="another"),
    lambda b: b["committee"]["params"].update(actor_roles="consultation_session,operator"),
    lambda b: b["operator"].update(method="POST"),
    lambda b: b["operator"].update(path="/api/memory/persona-entries"),
    lambda b: b["committee"].update(batch_id="other"),
    lambda b: b["operator"]["body"]["authz"].update(allowed=False),
    lambda b: b["committee"]["body"]["authz"].update(policy_version="governance-authz.v2"),
    lambda b: b["committee"]["body"].update(count=0),
    lambda b: b["committee"]["body"].update(count=2, hits=b["committee"]["body"]["hits"] * 2),
    lambda b: b["operator"].update(body=None),
    lambda b: b["operator"].update(status=500),
    lambda b: b["committee"].update(status=403),
    lambda b: b["committee"]["body"].update(hits=[None]),
])
def test_invalid_binding_or_service_response_never_passes(batch, change):
    change(batch)
    assert probe.check_readback(batch, SHA)["status"] == "failed"


@pytest.mark.parametrize("change", [
    lambda b: b.pop("cross_persona"),
    lambda b: b["committee"]["verified_caller"].pop("session_persona_id"),
    lambda b: b["operator"]["verified_caller"].update(actor_roles=["viewer"]),
    lambda b: b["operator"]["body"].update(hits=[], count=0),
    lambda b: b["committee"]["body"].update(hits=[], count=0),
    lambda b: b["operator"]["body"].update(hits=b["operator"]["body"]["hits"][1:], count=1),
    lambda b: b["committee"]["params"].update(tags=["specific"]),
    lambda b: b["committee"]["body"]["hits"][0]["entry"].update(memory_id="off-page"),
    lambda b: b.update(natural_source_event_ids=[]),
    lambda b: b.update(natural_source_event_ids=["event-private"]),
    lambda b: b["operator"].pop("backend_sha"),
])
def test_incomplete_or_incomparable_evidence_stays_pending(batch, change):
    change(batch)
    assert probe.check_readback(batch, SHA)["status"] == "pending"


def test_version_must_be_exact_and_independent(batch):
    assert probe.check_readback(batch, None)["status"] == "pending"
    assert probe.check_readback(batch, SHA[:8])["status"] == "failed"
    assert probe.check_readback(batch, "b" * 40)["reason"] == "version_mismatch"
    batch["cross_persona"]["backend_sha"] = "b" * 40
    assert probe.check_readback(batch, SHA)["reason"] == "version_mismatch"


def test_cli_redacts_failures_and_reports_missing_input(batch):
    batch["operator"].update(status=502, body={"detail": "Bearer sensitive text"})
    for raw, code in [(json.dumps(batch), 1), ("sensitive text", 1), ("", 77),
                      ("x" * (probe.MAX_BYTES + 1), 1)]:
        result = cli(raw)
        assert result.returncode == code and result.stderr == ""
        verdict = json.loads(result.stdout)
        assert set(verdict) == {"status", "reason"}
        assert verdict["status"] == ("pending" if code == 77 else "failed")
        assert "sensitive" not in result.stdout and "Bearer" not in result.stdout
