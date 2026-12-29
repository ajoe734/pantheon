"""Tests for Management & Agora BFF meetings views and operator convene forward.

Covers AC1, AC2, AC3, AC5 of BFF-MEETINGS-VIEWS-R2-20261116 with the
consultation owner doubled at its HTTP edge (`urllib.request.urlopen`).
"""
from __future__ import annotations

import io
import copy
import json
import time
from typing import Any, Dict, List, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from services.control_plane.bff.auth.policy import (
    bff_error,
    extract_identity,
    require_operator_role,
    require_read_role,
)
from services.control_plane.bff.core.app_factory import (
    build_bff_app,
    compose_bff_app,
    get_canonical_bff_route_set,
)
from services.control_plane.bff.core import display_names
from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware, selected_tenant
from services.control_plane.bff.meetings.router import create_meetings_router
from services.control_plane.bff.models import utc_now
from services.control_plane.bff.personas.routes.common import _management_read_timeout_seconds
from services.control_plane.bff.tests.bff_compose_stand_ins import resolve_with_stand_ins
from services.runtime_auth_inbound import encode_jwt_hs256

SECRET = "meetings-views-r2-test-jwt-secret-only"
SERVICE_TOKEN = "test-only-consultation-service-token"


def make_headers(
    sub: str = "op-alice",
    *,
    tenant: str = "tenant-a",
    roles: List[str] | None = None,
    idempotency_key: str | None = None,
    extra_claims: Dict[str, Any] | None = None,
) -> Dict[str, str]:
    claims: Dict[str, Any] = {
        "sub": sub,
        "roles": roles if roles is not None else ["operator"],
        "tenant_id": tenant,
        "exp": 4102444800,
    }
    if extra_claims:
        claims.update(extra_claims)
    token = encode_jwt_hs256(claims, secret=SECRET)
    hdrs = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        hdrs["Idempotency-Key"] = idempotency_key
    return hdrs


def _sample_meeting_summary(
    idx: int = 1,
    *,
    status: str = "closed",
    meeting_type: str = "MT-1",
    outcome: str = "PROPOSALS_ISSUED",
    chair: str = "persona-alpha",
    trader_id: str = "trader-alice",
) -> Dict[str, Any]:
    meeting_id = f"mtg-{idx:03d}"
    return {
        "meeting_id": meeting_id,
        "meeting_type": meeting_type,
        "topic": f"Weekly pool evolution review #{idx}",
        "status": status,
        "outcome": outcome,
        "chair_persona_id": chair,
        "convened_by": {"kind": "agora_user", "id": trader_id, "agora_user_id": trader_id},
        "subject_ref": {"kind": "trader", "id": trader_id, "account_id": "acct-alice-01"},
        "participants": [
            {"persona_id": chair, "role": "chair", "origin": "institutional"},
            {"persona_id": "persona-risk-officer", "role": "risk", "origin": "institutional"},
            {"persona_id": "advisor-macro-1", "role": "participant", "origin": "agora_advisor"},
            {
                "persona_id": "servant-alice",
                "role": "participant",
                "origin": "private_servant",
                "agora_user_id": trader_id,
                "trader_id": trader_id,
                "account_id": "acct-alice-01",
                "broker_ids": ["brk-ib-01"],
            },
        ],
        "round": 2,
        "created_at": "2026-11-16T10:00:00Z",
        "closed_at": "2026-11-16T10:05:00Z" if status == "closed" else None,
    }


def _sample_meeting_detail(
    meeting_id: str = "mtg-001",
    *,
    trader_id: str = "trader-alice",
) -> Dict[str, Any]:
    base = _sample_meeting_summary(1, status="closed", trader_id=trader_id)
    base["meeting_id"] = meeting_id
    base["status"] = "closed"
    base["meeting_type"] = "MT-4"
    base["attribution_record_id"] = "attr-001"
    base["attribution_record"] = {
        "record_id": "attr-001",
        "subject_kind": "trader",
        "subject_id": trader_id,
        "agora_user_id": trader_id,
        "account_id": "acct-alice-01",
        "broker_ids": ["brk-ib-01"],
        "direction": "outstanding",
        "decomposition": {"selection": 0.04, "entry_timing": 0.02, "sizing": 0.01, "exit": 0.01, "costs": -0.002},
        "sample_size": 18,
        "luck_interval": [0.01, 0.06],
    }
    base["agenda"] = ["Review outlier attribution attr-001", "Formulate testable causal hypothesis"]
    base["case_file_items"] = [
        {
            "item_id": "cf-shared-1",
            "kind": "pool_health",
            "relevance_scope": "committee",
            "source_owner": "evaluation",
            "excerpt": "Shared pool Sharpe 1.62 over 20d window",
        },
        {
            "item_id": "cf-private-leak-1",
            "kind": "memory",
            "relevance_scope": "persona_private",
            "memory_layer": "persona_private",
            "source_owner": "memory",
            "excerpt": "NEVER_RETURN_PRIVATE_MEMORY_EXCERPT_001",
        },
        {
            "item_id": "cf-agora-lock-1",
            "kind": "agora_decision_lock",
            "relevance_scope": "committee",
            "source_owner": "agora",
            "agora_user_id": trader_id,
            "trader_id": trader_id,
            "account_id": "acct-alice-01",
            "broker_ids": ["brk-ib-01"],
            "raw_text": "Trader Alice entered early stop-loss on high VIX day",
            "excerpt": "Decision lock dl-99",
        },
    ]
    base["pre_read"] = {
        "interpretations": [
            {
                "persona_id": "persona-alpha",
                "relevance_scope": "committee",
                "text": "Committee-visible interpretation of drawdown control.",
                "private_memory": "NEVER_RETURN_PRIVATE_FIELD_002",
            },
            {
                "persona_id": "persona-secret",
                "relevance_scope": "persona_private",
                "text": "NEVER_RETURN_PRIVATE_INTERPRETATION_003",
            },
        ]
    }
    base["rounds"] = [
        {
            "round": 1,
            "positions": [
                {
                    "label": "participant:chair:momentum",
                    "persona_id": "persona-alpha",
                    "role": "chair",
                    "style": "momentum",
                    "stance": "support_hypothesis",
                    "confidence": 0.82,
                    "citations": ["cf-shared-1", "cf-agora-lock-1"],
                    "changed": False,
                    "private_memory": "NEVER_RETURN_PRIVATE_ROUND_004",
                },
                {
                    "label": "participant:red_team:contrarian",
                    "persona_id": "persona-red-team",
                    "role": "red_team",
                    "style": "contrarian",
                    "stance": "argue_small_sample",
                    "confidence": 0.65,
                    "citations": ["cf-shared-1"],
                    "changed": False,
                },
            ],
        },
        {
            "round": 2,
            "positions": [
                {
                    "label": "participant:chair:momentum",
                    "persona_id": "persona-alpha",
                    "role": "chair",
                    "style": "momentum",
                    "stance": "support_with_regime_control",
                    "confidence": 0.88,
                    "citations": ["cf-shared-1", "cf-agora-lock-1"],
                    "changed": True,
                },
                {
                    "label": "participant:red_team:contrarian",
                    "persona_id": "persona-red-team",
                    "role": "red_team",
                    "style": "contrarian",
                    "stance": "dissent_recorded",
                    "confidence": 0.60,
                    "citations": ["cf-shared-1"],
                    "changed": False,
                },
            ],
        },
    ]
    base["synthesis"] = {
        "proposals": [
            {
                "proposal_id": "prop-001",
                "meeting_id": meeting_id,
                "kind": "research_demand",
                "sponsor_persona_id": "persona-alpha",
                "downstream": {"target": "research_demand", "id": "rd-101", "status": "pending"},
            }
        ],
        "tally": {"support": 0.88, "dissent": 0.60, "binding": False},
        "dissent_memo_id": "memo-dissent-001",
        "outcome": "PROPOSALS_ISSUED",
    }
    base["writebacks"] = [
        {
            "persona_id": "persona-alpha",
            "entry_id": "pmem-wb-001",
            "content": "NEVER_RETURN_WRITEBACK_PRIVATE_TEXT_005",
            "private_memory": "NEVER_RETURN_WRITEBACK_PRIVATE_TEXT_006",
        },
        {
            "persona_id": "persona-red-team",
            "entry_id": "pmem-wb-002",
        },
    ]
    base["usage"] = {"participants": 4, "rounds": 2, "calls": 10}
    return base


@pytest.fixture
def meetings_stack(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", "")
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", "")
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_CONSULTATION_API_URL", "http://consultation.test")

    state: Dict[str, Any] = {
        "offline": False,
        "status_override": {},
        "body_override": {},
        "meetings": [
            _sample_meeting_summary(1, status="open", meeting_type="MT-1", outcome="IN_PROGRESS", chair="persona-alpha"),
            _sample_meeting_summary(2, status="closed", meeting_type="MT-4", outcome="REVIEW", chair="persona-beta"),
        ],
        "details": {
            "mtg-001": _sample_meeting_detail("mtg-001", trader_id="trader-alice"),
            "mtg-002": _sample_meeting_detail("mtg-002", trader_id="trader-alice"),
        },
        "proposals": [
            {
                "proposal_id": "prop-001",
                "meeting_id": "mtg-001",
                "kind": "research_demand",
                "sponsor_persona_id": "persona-alpha",
                "downstream": {"target": "research_demand", "id": "rd-101", "status": "pending"},
            },
            {
                "proposal_id": "prop-002",
                "meeting_id": "mtg-002",
                "kind": "governance_approval",
                "sponsor_persona_id": "persona-beta",
                "downstream": {"target": "governance_approval", "id": "apv-202", "status": "pending_operator"},
            },
        ],
        "catalogue": {
            "types": [
                {
                    "meeting_type": "MT-1",
                    "enabled": True,
                    "cadence": "weekly",
                    "roster_rule": "owner_plus_peer_plus_risk",
                    "budget": {"max_participants": 5, "max_rounds": 2, "weekly_limit": 3},
                },
                {
                    "meeting_type": "MT-4",
                    "enabled": True,
                    "cadence": "event_attribution",
                    "roster_rule": "subject_plus_counterparty_plus_risk_plus_red_team",
                    "budget": {"max_participants": 5, "max_rounds": 2, "weekly_limit": 3},
                },
            ],
            "schedule": [
                {
                    "persona_id": "persona-alpha",
                    "meeting_type": "MT-1",
                    "last_run_at": "2026-11-09T10:00:00Z",
                    "next_due_at": "2026-11-16T10:00:00Z",
                }
            ],
            "refusals": [
                {
                    "persona_id": "persona-alpha",
                    "meeting_type": "MT-3",
                    "reason": "insufficient_participants",
                    "at": "2026-11-16T09:00:00Z",
                }
            ],
        },
        "convened_by_key": {},
        "panels": [],
        "panel_transcripts": {},
        "panel_memos": {},
    }
    calls: List[Tuple[str, str, Dict[str, List[str]], Dict[str, str], Any]] = []

    def transport(req, timeout=5):
        u = urlsplit(req.full_url)
        assert u.hostname == "consultation.test", f"Unexpected host: {req.full_url}"
        query = parse_qs(u.query)
        hdrs = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append((req.method, u.path, query, hdrs, body))

        if state["offline"]:
            raise URLError("simulated consultation owner outage")
        if u.path in state["status_override"]:
            code = state["status_override"][u.path]
            err_body = json.dumps(state["body_override"].get(u.path, {"detail": f"simulated {code}"})).encode("utf-8")
            raise HTTPError(req.full_url, code, "override", {}, io.BytesIO(err_body))
        if u.path in state["body_override"]:
            payload = state["body_override"][u.path]
            res = io.BytesIO(json.dumps(payload).encode("utf-8"))
            res.status = 200
            return res

        assert hdrs.get("authorization") == f"Bearer {SERVICE_TOKEN}"
        assert hdrs.get("x-pantheon-tenant-id") == "tenant-a"

        if req.method == "GET" and u.path == "/api/consult/meetings":
            items = list(state["meetings"])
            if "status" in query:
                items = [m for m in items if m.get("status") == query["status"][0]]
            if "type" in query:
                items = [m for m in items if m.get("meeting_type") == query["type"][0]]
            if "persona_id" in query:
                pid = query["persona_id"][0]
                items = [
                    m
                    for m in items
                    if m.get("chair_persona_id") == pid
                    or any(p.get("persona_id") == pid for p in m.get("participants", []))
                ]
            limit = int(query["limit"][0]) if "limit" in query else len(items)
            payload = {"items": items[:limit], "next_cursor": None}
            res = io.BytesIO(json.dumps(payload).encode("utf-8"))
            res.status = 200
            return res

        if req.method == "GET" and u.path == "/api/consult/meetings/proposals":
            items = list(state["proposals"])
            if "status" in query:
                items = [
                    p
                    for p in items
                    if (p.get("downstream") or {}).get("status") == query["status"][0]
                ]
            if "persona_id" in query:
                items = [p for p in items if p.get("sponsor_persona_id") == query["persona_id"][0]]
            if "meeting_id" in query:
                items = [p for p in items if p.get("meeting_id") == query["meeting_id"][0]]
            res = io.BytesIO(json.dumps({"items": items}).encode("utf-8"))
            res.status = 200
            return res

        if req.method == "GET" and u.path == "/api/consult/meetings/catalogue":
            res = io.BytesIO(json.dumps(state["catalogue"]).encode("utf-8"))
            res.status = 200
            return res

        if req.method == "GET" and u.path.startswith("/api/consult/meetings/"):
            meeting_id = u.path.rsplit("/", 1)[-1]
            if meeting_id not in state["details"]:
                raise HTTPError(
                    req.full_url,
                    404,
                    "Not Found",
                    {},
                    io.BytesIO(json.dumps({"detail": "meeting not found"}).encode("utf-8")),
                )
            res = io.BytesIO(json.dumps(state["details"][meeting_id]).encode("utf-8"))
            res.status = 200
            return res

        if req.method == "POST" and u.path == "/api/consult/meetings":
            idem = hdrs.get("idempotency-key")
            assert idem, "Idempotency-Key header must be forwarded to consultation owner"
            if idem in state["convened_by_key"]:
                created = state["convened_by_key"][idem]
            else:
                created = {
                    "meeting_id": f"mtg-conv-{len(state['convened_by_key']) + 1:03d}",
                    "status": "convened",
                }
                state["convened_by_key"][idem] = created
            res = io.BytesIO(json.dumps(created).encode("utf-8"))
            res.status = 202
            return res

        if req.method == "POST" and u.path.startswith("/api/consult/meetings/") and u.path.endswith("/review"):
            meeting_id = u.path[: -len("/review")].rsplit("/", 1)[-1]
            if meeting_id not in state["details"]:
                raise HTTPError(
                    req.full_url,
                    404,
                    "Not Found",
                    {},
                    io.BytesIO(json.dumps({"detail": "Persona meeting not found"}).encode("utf-8")),
                )
            detail = state["details"][meeting_id]
            synth = detail.get("synthesis") or {}
            outcome = str(detail.get("outcome") or synth.get("outcome") or "").upper()
            if str(detail.get("status") or "").lower() not in {"closed", "completed"} or outcome != "REVIEW":
                raise HTTPError(
                    req.full_url,
                    409,
                    "Conflict",
                    {},
                    io.BytesIO(
                        json.dumps({"detail": "meeting_not_in_review", "reason": "meeting_not_in_review"}).encode("utf-8")
                    ),
                )
            note = str((body or {}).get("note") or "").strip()
            reviewed_by = str((body or {}).get("reviewed_by") or "").strip()
            existing_rev = detail.get("operator_review")
            if isinstance(existing_rev, dict) and existing_rev.get("status") == "reviewed":
                if existing_rev.get("reviewed_by") == reviewed_by and existing_rev.get("note") == note:
                    replayed_detail = {**detail, "replayed": True}
                    res = io.BytesIO(json.dumps(replayed_detail).encode("utf-8"))
                    res.status = 200
                    return res
                raise HTTPError(
                    req.full_url,
                    409,
                    "Conflict",
                    {},
                    io.BytesIO(
                        json.dumps(
                            {"detail": "meeting_already_reviewed", "reason": "meeting_already_reviewed"}
                        ).encode("utf-8")
                    ),
                )
            cause = str(synth.get("unreadable_reason") or detail.get("synthesis_unreadable_reason") or "unknown")
            detail["operator_review"] = {
                "status": "reviewed",
                "disposition": "closed_no_proposal",
                "note": note,
                "reviewed_by": reviewed_by,
                "reviewed_at": "2026-11-21T12:15:00Z",
                "cause": cause,
                "unreadable_reason": cause,
            }
            out_detail = {**detail, "replayed": False}
            res = io.BytesIO(json.dumps(out_detail).encode("utf-8"))
            res.status = 200
            return res

        def _json(payload: Any, code: int = 200):
            if code >= 400:
                raise HTTPError(req.full_url, code, "owner", {}, io.BytesIO(json.dumps(payload).encode("utf-8")))
            res = io.BytesIO(json.dumps(payload).encode("utf-8"))
            res.status = code
            return res

        if req.method == "GET" and u.path == "/api/consult/requests":
            return _json(list(state["panels"]))
        if req.method == "GET" and u.path.startswith("/api/consult/requests/"):
            rest = u.path.removeprefix("/api/consult/requests/")
            if rest.endswith("/transcript"):
                rid = rest.removesuffix("/transcript")
                if rid in state["panel_transcripts"]:
                    return _json(state["panel_transcripts"][rid])
                return _json({"detail": "transcript not found"}, 404)
            for panel in state["panels"]:
                if panel["request_id"] == rest:
                    return _json(panel)
            return _json({"detail": "request not found"}, 404)
        if req.method == "GET" and u.path == "/api/consult/memos":
            rid = (query.get("request_id") or [""])[0]
            return _json(list(state["panel_memos"].get(rid, [])))

        raise AssertionError(f"Unhandled request {req.method} {u.path}")

    monkeypatch.setattr("urllib.request.urlopen", transport)

    app = build_bff_app()
    app.include_router(
        create_meetings_router(
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            require_operator_role=require_operator_role,
            bff_error=bff_error,
            utc_now=utc_now,
        )
    )
    return TestClient(app), calls, state


def test_meetings_center_lists_proposals_catalogue_and_detail_forward_to_owner(meetings_stack):
    client, calls, state = meetings_stack

    # 1. List with filters (status, type, persona_id) for meetings center & persona tab
    resp = client.get(
        "/bff/management/meetings?status=open&type=MT-1&persona_id=persona-alpha",
        headers=make_headers("op-alice", roles=["operator"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert len(body["data"]["items"]) == 1
    assert body["data"]["items"][0]["meeting_id"] == "mtg-001"
    assert calls[-1][1] == "/api/consult/meetings"
    assert calls[-1][2] == {
        "status": ["open"],
        "type": ["MT-1"],
        "persona_id": ["persona-alpha"],
        "limit": ["50"],
    }

    # Alias route /bff/meetings also forwards identically
    alias_resp = client.get("/bff/meetings", headers=make_headers("op-alice"))
    assert alias_resp.status_code == 200
    assert len(alias_resp.json()["data"]["items"]) == 2

    # 2. Proposals list with downstream status & href
    prop_resp = client.get(
        "/bff/management/meetings/proposals?persona_id=persona-alpha&meeting_id=mtg-001",
        headers=make_headers("op-alice"),
    )
    assert prop_resp.status_code == 200, prop_resp.text
    prop_items = prop_resp.json()["data"]["items"]
    assert len(prop_items) == 1
    assert prop_items[0]["proposal_id"] == "prop-001"
    assert prop_items[0]["downstream"]["target"] == "research_demand"
    assert prop_items[0]["downstream"]["status"] == "pending"
    assert prop_items[0]["downstream"]["href"] == "/management/experiments"
    assert prop_items[0]["meeting_href"] == "/management/meetings/mtg-001"

    # 3. Catalogue with types, last/next due runs, and refusals
    cat_resp = client.get("/bff/management/meetings/catalogue", headers=make_headers("op-alice"))
    assert cat_resp.status_code == 200, cat_resp.text
    cat_data = cat_resp.json()["data"]
    assert [t["meeting_type"] for t in cat_data["types"]] == ["MT-1", "MT-4"]
    assert cat_data["schedule"][0]["next_due_at"] == "2026-11-16T10:00:00Z"
    assert cat_data["refusals"][0]["reason"] == "insufficient_participants"

    # 4. Unknown meeting_id returns honest 404
    not_found = client.get("/bff/management/meetings/mtg-unknown-999", headers=make_headers("op-alice"))
    assert not_found.status_code == 404, not_found.text
    assert not_found.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_unavailable_owner_returns_explicit_unavailable_state(meetings_stack, monkeypatch):
    client, _calls, state = meetings_stack
    state["offline"] = True

    for path, surface_key in (
        ("/bff/management/meetings", "meetings"),
        ("/bff/management/meetings/proposals", "meeting_proposals"),
        ("/bff/management/meetings/catalogue", "meeting_catalogue"),
        ("/bff/management/meetings/mtg-001", "meeting_detail"),
    ):
        resp = client.get(path, headers=make_headers("op-alice"))
        assert resp.status_code == 200, (path, resp.text)
        payload = resp.json()
        assert payload["status"] == "unavailable"
        assert payload["data"]["status"] == "unavailable"
        assert payload["meta"]["status"] == "unavailable"
        assert payload["meta"]["surfaces"][surface_key]["status"] == "unavailable"
        assert payload["reason"] == "consultation_owner_unavailable"
        assert payload["fallback_used"] is False

    # Unconfigured URL also reports consultation_owner_unconfigured
    state["offline"] = False
    monkeypatch.delenv("PANTHEON_CONSULTATION_API_URL", raising=False)
    monkeypatch.delenv("PANTHEON_CONSULTATION_SERVICE_URL", raising=False)
    unconf = client.get("/bff/management/meetings", headers=make_headers("op-alice")).json()
    assert unconf["status"] == "unavailable"
    assert unconf["reason"] == "consultation_owner_unconfigured"


def test_private_memory_never_returned_and_trader_identity_and_label_visibility(meetings_stack):
    client, _calls, _state = meetings_stack

    # 1. Operator view:
    # - Private memory is NEVER returned
    # - Trader identity & Agora records ARE shown
    # - Anonymised round labels ARE revealed
    op_resp = client.get(
        "/bff/management/meetings/mtg-001",
        headers=make_headers("op-alice", roles=["operator"]),
    )
    assert op_resp.status_code == 200, op_resp.text
    op_text = op_resp.text
    for forbidden in (
        "NEVER_RETURN_PRIVATE_MEMORY_EXCERPT_001",
        "NEVER_RETURN_PRIVATE_FIELD_002",
        "NEVER_RETURN_PRIVATE_INTERPRETATION_003",
        "NEVER_RETURN_PRIVATE_ROUND_004",
        "NEVER_RETURN_WRITEBACK_PRIVATE_TEXT_005",
        "NEVER_RETURN_WRITEBACK_PRIVATE_TEXT_006",
    ):
        assert forbidden not in op_text

    op_data = op_resp.json()["data"]
    assert op_data["private_items_withheld"] >= 2
    assert [i["item_id"] for i in op_data["case_file_items"]] == ["cf-shared-1", "cf-agora-lock-1"]
    agora_item = next(i for i in op_data["case_file_items"] if i["item_id"] == "cf-agora-lock-1")
    assert agora_item["agora_user_id"] == "trader-alice"
    assert agora_item["account_id"] == "acct-alice-01"
    assert agora_item["raw_text"] == "Trader Alice entered early stop-loss on high VIX day"
    assert op_data["attribution_record"]["subject_id"] == "trader-alice"
    assert op_data["anonymised_labels_revealed"] is True
    assert op_data["label_reveal"] == {
        "participant:chair:momentum": "persona-alpha",
        "participant:red_team:contrarian": "persona-red-team",
    }
    assert op_data["rounds"][1]["positions"][0]["persona_id"] == "persona-alpha"
    assert op_data["writebacks"] == [
        {"persona_id": "persona-alpha", "entry_id": "pmem-wb-001"},
        {"persona_id": "persona-red-team", "entry_id": "pmem-wb-002"},
    ]

    # 2. Owning trader ("trader-alice") view:
    # - Private memory is NEVER returned
    # - Own trader identity & Agora records ARE shown
    # - Anonymised round labels are NOT revealed (only to operators)
    alice_resp = client.get(
        "/bff/meetings/mtg-001",
        headers=make_headers(
            "trader-alice",
            roles=["trader"],
            extra_claims={"agora_user_id": "trader-alice"},
        ),
    )
    assert alice_resp.status_code == 200, alice_resp.text
    alice_data = alice_resp.json()["data"]
    assert "NEVER_RETURN_PRIVATE" not in alice_resp.text
    assert [i["item_id"] for i in alice_data["case_file_items"]] == ["cf-shared-1", "cf-agora-lock-1"]
    assert alice_data["attribution_record"]["agora_user_id"] == "trader-alice"
    servant_p = next(p for p in alice_data["participants"] if p["persona_id"] == "servant-alice")
    assert servant_p["agora_user_id"] == "trader-alice"
    # Anonymised labels must NOT be revealed to trader
    assert alice_data["anonymised_labels_revealed"] is False
    assert alice_data["label_reveal"] is None
    for rnd in alice_data["rounds"]:
        for pos in rnd["positions"]:
            assert "persona_id" not in pos
            assert "revealed_persona_id" not in pos

    # 3. Another trader ("trader-bob") or non-operator viewer:
    # - Cannot see trader-alice's identity or Agora records
    # - Cannot see anonymised label reveal
    bob_resp = client.get(
        "/bff/meetings/mtg-001",
        headers=make_headers(
            "trader-bob",
            roles=["trader"],
            extra_claims={"agora_user_id": "trader-bob"},
        ),
    )
    assert bob_resp.status_code == 200, bob_resp.text
    bob_data = bob_resp.json()["data"]
    assert "trader-alice" not in bob_resp.text
    assert "acct-alice-01" not in bob_resp.text
    assert [i["item_id"] for i in bob_data["case_file_items"]] == ["cf-shared-1"]
    assert bob_data["attribution_record"] is None
    assert bob_data["anonymised_labels_revealed"] is False
    assert bob_data["label_reveal"] is None
    assert "cf-private-leak-1" not in op_data["evidence_refs"]
    assert "cf-private-leak-1" not in alice_data["evidence_refs"]
    assert "cf-private-leak-1" not in bob_data["evidence_refs"]
    assert "cf-agora-lock-1" in op_data["evidence_refs"]
    assert "cf-agora-lock-1" in alice_data["evidence_refs"]
    assert "cf-agora-lock-1" not in bob_data["evidence_refs"]


def test_operator_convene_route_write_gated_and_forwards_idempotency_key(meetings_stack):
    client, calls, _state = meetings_stack

    payload = {
        "meeting_type": "MT-3",
        "topic": "Evaluate cross-persona volatility breakout candidates",
        "participants": ["persona-alpha", "persona-beta", "persona-red-team"],
        "evidence_refs": ["hyp-card-01"],
    }

    # 1. Unauthenticated -> 401
    assert client.post("/bff/management/meetings", json=payload).status_code == 401

    # 2. Viewer or trader (non-operator) -> 403
    for non_op_role in (["viewer"], ["trader"]):
        denied = client.post(
            "/bff/management/meetings",
            headers=make_headers("user-1", roles=non_op_role, idempotency_key="idem-deny"),
            json=payload,
        )
        assert denied.status_code == 403, denied.text

    # 3. Missing Idempotency-Key -> 400
    no_idem = client.post(
        "/bff/management/meetings",
        headers=make_headers("op-alice", roles=["operator"]),
        json=payload,
    )
    assert no_idem.status_code == 400, no_idem.text

    # 4. Spoofed convened_by operator id -> 403
    spoofed = client.post(
        "/bff/management/meetings",
        headers=make_headers("op-alice", roles=["operator"], idempotency_key="idem-spoof"),
        json={**payload, "convened_by": {"kind": "operator", "id": "op-other"}},
    )
    assert spoofed.status_code == 403, spoofed.text

    # 5. Valid operator convene forwards to consultation owner with Idempotency-Key
    calls.clear()
    ok = client.post(
        "/bff/management/meetings",
        headers=make_headers("op-alice", roles=["operator"], idempotency_key="idem-convene-001"),
        json=payload,
    )
    assert ok.status_code == 202, ok.text
    ok_body = ok.json()
    assert ok_body["meeting_id"] == "mtg-conv-001"
    assert ok_body["data"]["status"] == "convened"
    assert ok_body["data"]["convened_by"] == {"kind": "operator", "id": "op-alice"}
    assert len(calls) == 1
    method, path, _query, sent_hdrs, sent_body = calls[0]
    assert method == "POST"
    assert path == "/api/consult/meetings"
    assert sent_hdrs["idempotency-key"] == "idem-convene-001"
    assert sent_body["convened_by"] == {"kind": "operator", "id": "op-alice"}
    assert sent_body["meeting_type"] == "MT-3"

    # Replay with same Idempotency-Key returns same meeting_id
    replay = client.post(
        "/bff/meetings/convene",
        headers=make_headers("op-alice", roles=["operator"], idempotency_key="idem-convene-001"),
        json=payload,
    )
    assert replay.status_code == 202
    assert replay.json()["meeting_id"] == "mtg-conv-001"


def test_200_meetings_reads_complete_within_management_gate_budget(meetings_stack):
    client, calls, state = meetings_stack
    state["meetings"] = [
        _sample_meeting_summary(i, status="closed" if i % 2 == 0 else "open")
        for i in range(1, 201)
    ]
    state["proposals"] = [
        {
            "proposal_id": f"prop-{i:03d}",
            "meeting_id": f"mtg-{i:03d}",
            "kind": "research_demand",
            "sponsor_persona_id": "persona-alpha",
            "downstream": {"target": "research_demand", "id": f"rd-{i:03d}", "status": "pending"},
        }
        for i in range(1, 201)
    ]

    assert _management_read_timeout_seconds() > 0
    hdrs = make_headers("op-alice", roles=["operator"])

    for route in (
        "/bff/management/meetings?limit=200",
        "/bff/management/meetings/proposals",
        "/bff/management/meetings/catalogue",
        "/bff/management/meetings/mtg-001",
    ):
        calls.clear()
        resp = client.get(route, headers=hdrs)
        assert resp.status_code == 200, (route, resp.text)
        body = resp.json()
        assert body.get("status") != "degraded", (route, body)
        # The list also reads the persona gate panels (one list read, no panels here).
        expected = 2 if route.startswith("/bff/management/meetings?") else 1
        assert len(calls) == expected, f"{route} must make exactly {expected} owner HTTP calls, made {len(calls)}"


def test_operator_review_route_enforces_role_tenant_validation_idempotency_and_failure_distinction(
    meetings_stack,
):
    client, calls, state = meetings_stack

    # Configure mtg-002 as a closed REVIEW meeting with legacy null unreadable_reason
    state["details"]["mtg-002"]["status"] = "closed"
    state["details"]["mtg-002"]["outcome"] = "REVIEW"
    state["details"]["mtg-002"]["synthesis"] = {
        "proposals": [],
        "tally": {"voting": False, "binding": False, "by_stance": {"request_more_research": 2}},
        "dissent_memo_id": "memo-dissent-002",
        "outcome": "REVIEW",
        "unreadable_reason": None,
        "summary": "Synthesis empty or unreadable; recorded as REVIEW with no proposal.",
    }

    # 1. Unauthenticated -> 401
    assert (
        client.post(
            "/bff/management/meetings/mtg-002/review",
            json={"note": "Unauthenticated attempt"},
        ).status_code
        == 401
    )

    # 2. Disallowed roles (viewer, trader) -> 403
    for non_op_role in (["viewer"], ["trader"]):
        denied = client.post(
            "/bff/management/meetings/mtg-002/review",
            headers=make_headers("user-1", roles=non_op_role),
            json={"note": "Role denied attempt"},
        )
        assert denied.status_code == 403, denied.text

    # 3. Cross-tenant header mismatch -> 403
    cross_tenant_hdrs = {
        **make_headers("op-alice", tenant="tenant-a", roles=["operator"]),
        "X-Tenant-Id": "tenant-b",
    }
    assert (
        client.post(
            "/bff/management/meetings/mtg-002/review",
            headers=cross_tenant_hdrs,
            json={"note": "Cross-tenant attempt"},
        ).status_code
        == 403
    )

    # 4. Empty note or oversize note (>2000 chars) -> 422
    assert (
        client.post(
            "/bff/management/meetings/mtg-002/review",
            headers=make_headers("op-alice", roles=["operator"]),
            json={"note": "   "},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/bff/management/meetings/mtg-002/review",
            headers=make_headers("op-alice", roles=["operator"]),
            json={"note": "n" * 2001},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/bff/management/meetings/mtg-002/review",
            headers=make_headers("op-alice", roles=["operator"]),
            json={"note": "澄" * 2001},
        ).status_code
        == 422
    )

    # 5. Non-REVIEW meeting (mtg-001 has PROPOSALS_ISSUED) -> 409
    non_review = client.post(
        "/bff/management/meetings/mtg-001/review",
        headers=make_headers("op-alice", roles=["operator"]),
        json={"note": "Trying to review a non-REVIEW meeting"},
    )
    assert non_review.status_code == 409, non_review.text
    assert non_review.json()["error"]["code"] == "RESOURCE_CONFLICT"

    # 6. Unknown meeting_id -> 404
    not_found = client.post(
        "/bff/management/meetings/mtg-unknown-404/review",
        headers=make_headers("op-alice", roles=["operator"]),
        json={"note": "Missing meeting"},
    )
    assert not_found.status_code == 404, not_found.text

    # 7. Failed write when consultation owner is offline -> 503 (distinguishes failed writes from success)
    state["offline"] = True
    failed_write = client.post(
        "/bff/management/meetings/mtg-002/review",
        headers=make_headers("op-alice", roles=["operator"]),
        json={"note": "Attempt during outage"},
    )
    assert failed_write.status_code == 503
    state["offline"] = False

    # 8. Valid operator review succeeds, persists operator_review, and preserves original synthesis & 0 proposals
    calls.clear()
    note = "Two participants requested more research twice; closed review with zero proposals."
    ok = client.post(
        "/bff/management/meetings/mtg-002/review",
        headers=make_headers("op-alice", roles=["operator"], idempotency_key="idem-rev-002"),
        json={"note": note},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["replayed"] is False
    assert body["operator_review"] == {
        "status": "reviewed",
        "disposition": "closed_no_proposal",
        "note": note,
        "reviewed_by": "op-alice",
        "reviewed_at": "2026-11-21T12:15:00Z",
        "cause": "unknown",
        "unreadable_reason": "unknown",
    }
    assert body["data"]["operator_review"] == body["operator_review"]
    assert body["data"]["outcome"] == "REVIEW"
    assert body["data"]["synthesis"]["outcome"] == "REVIEW"
    assert body["data"]["synthesis"]["proposals"] == []
    assert body["data"]["synthesis"]["unreadable_reason"] == "unknown"
    assert "cf-shared-1" in body["data"]["evidence_refs"]

    # 9. Fresh GET detail returns the persisted operator_review
    detail_get = client.get(
        "/bff/management/meetings/mtg-002",
        headers=make_headers("op-alice", roles=["operator"]),
    )
    assert detail_get.status_code == 200
    assert detail_get.json()["data"]["operator_review"] == body["operator_review"]

    # 10. Repeated identical submission returns the same disposition (replayed=True)
    replay = client.post(
        "/bff/management/meetings/mtg-002/review",
        headers=make_headers("op-alice", roles=["operator"]),
        json={"note": note},
    )
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["operator_review"] == body["operator_review"]

    # 11. Concurrent/conflicting submission by another operator returns 409 without overwriting op-alice
    conflict = client.post(
        "/bff/management/meetings/mtg-002/review",
        headers=make_headers("op-bob", roles=["operator"]),
        json={"note": "Other operator trying to overwrite"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "RESOURCE_CONFLICT"


def test_app_factory_mounts_meetings_routes():
    app = compose_bff_app(dependency_resolver=resolve_with_stand_ins)
    route_set = get_canonical_bff_route_set(app)
    for expected in (
        ("GET", "/bff/management/meetings"),
        ("GET", "/bff/management/meetings/proposals"),
        ("GET", "/bff/management/meetings/catalogue"),
        ("GET", "/bff/management/meetings/{meeting_id}"),
        ("POST", "/bff/management/meetings"),
        ("POST", "/bff/management/meetings/{meeting_id}/review"),
        ("GET", "/bff/meetings"),
        ("POST", "/bff/meetings"),
        ("POST", "/bff/meetings/{meeting_id}/review"),
    ):
        assert expected in route_set, f"Missing mounted route {expected}"


def _gate_panel(idx: int, *, created_at: str, completed_at: str | None, version: int) -> Dict[str, Any]:
    rid = f"consult-envelope-publication-{idx:032x}"
    return {
        "request_id": rid,
        "tenant_id": "tenant-a",
        "request_type": "persona_policy",
        "consultation_type": "persona_panel",
        "from_persona_id": "persona-alpha",
        "target_type": "envelope_publication",
        "target_id": f"envelope-publication-{idx:032x}",
        "task": f"Risk review of paper envelope publication of pool v{version} (live membership changed)",
        "status": "published" if completed_at else "submitted",
        "created_at": created_at,
        "completed_at": completed_at,
        "evidence_refs": ["ooda://packet-1"],
        "metadata": {
            "panel": {
                "policy_id": "consult-policy-v1",
                "gated_decision": {"type": "envelope_publication", "id": f"envelope-publication-{idx:032x}",
                                   "target_version": str(version)},
                "initiator_persona_id": "persona-alpha",
                "participants": [
                    {"persona_id": "persona-alpha", "role": "initiator"},
                    {"persona_id": "persona-risk-officer", "role": "risk"},
                ],
            }
        },
    }


def _gate_transcript(rid: str) -> Dict[str, Any]:
    return {
        "request_id": rid,
        "events": [
            {"event_id": f"{rid}-1", "event_type": "persona_contribution",
             "actor": {"actor_type": "persona", "actor_id": "persona-alpha"},
             "content": {"role": "initiator", "recommendation": "approve", "claims": []}},
            {"event_id": f"{rid}-2", "event_type": "persona_contribution",
             "actor": {"actor_type": "persona", "actor_id": "persona-risk-officer"},
             "content": {"role": "risk", "recommendation": "escalate", "claims": []}},
            {"event_id": f"{rid}-3", "event_type": "panel_synthesis",
             "actor": {"actor_type": "committee", "actor_id": f"consult-panel:{rid}"},
             "content": {"voting": False, "gate": {"outcome": "operator_decision",
                                                   "operator_decision_required": True,
                                                   "vetoed_by": None, "reasons": ["risk escalated"]}}},
        ],
    }


def test_meetings_center_lists_gate_panels_beside_deliberative_meetings_newest_first(meetings_stack):
    client, calls, state = meetings_stack
    older = _gate_panel(1, created_at="2026-11-15T08:00:00Z", completed_at="2026-11-15T08:04:00Z", version=3)
    newer = _gate_panel(2, created_at="2026-11-17T08:00:00Z", completed_at=None, version=4)
    state["panels"] = [older, newer, {**older, "request_id": "ordinary-1", "consultation_type": None}]
    state["panel_transcripts"] = {older["request_id"]: _gate_transcript(older["request_id"])}
    state["panel_memos"] = {older["request_id"]: [{
        "memo_id": "memo-gate-1", "request_id": older["request_id"], "memo_type": "committee_summary",
        "author_type": "committee", "author_ref": f"consult-panel:{older['request_id']}",
        "summary": "Risk escalated; operator decision required.", "recommendation": "escalate",
        "status": "published",
    }]}
    hdrs = make_headers("op-alice", roles=["operator"])

    resp = client.get("/bff/management/meetings", headers=hdrs)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    rows = body["data"]["items"]
    # Newest first by created_at (ties by id, descending).
    assert [r["meeting_id"] for r in rows] == [newer["request_id"], "mtg-002", "mtg-001", older["request_id"]]
    panels = {r["meeting_id"]: r for r in rows if r.get("session_class") == "gate_panel"}
    assert set(panels) == {older["request_id"], newer["request_id"]}
    assert "ordinary-1" not in resp.text
    done = panels[older["request_id"]]
    assert done["created_at"] == "2026-11-15T08:00:00Z"
    assert done["completed_at"] == "2026-11-15T08:04:00Z"
    assert done["conclusion"]["gate_decision"] == "operator_decision"
    assert {(r["persona_id"], r["recommendation"]) for r in done["conclusion"]["reviewers"]} == {
        ("persona-alpha", "approve"), ("persona-risk-officer", "escalate"),
    }
    assert "pool v3" in done["title"] and "operator_decision" in done["title"]
    assert "approve" in done["title"] and "escalate" in done["title"]
    assert done["subject_persona_display_name"]
    pending = panels[newer["request_id"]]
    assert pending["conclusion"]["gate_decision"] is None
    assert pending["conclusion"]["reason"] == "no_panel_transcript"
    assert "pool v4" in pending["title"] and pending["title"].endswith("pending")
    assert body["data"]["summary"]["gate_panel_count"] == 2
    assert body["meta"]["surfaces"]["gate_panels"]["status"] == "ok"

    # Filters: a deliberative type excludes panels without reading them; gate_panel lists only panels.
    calls.clear()
    typed = client.get("/bff/management/meetings?type=MT-1", headers=hdrs)
    assert all(r.get("session_class") != "gate_panel" for r in typed.json()["data"]["items"])
    assert not any(c[1].startswith("/api/consult/requests") for c in calls)
    only = client.get("/bff/management/meetings?type=gate_panel", headers=hdrs)
    assert {r["meeting_id"] for r in only.json()["data"]["items"]} == set(panels)
    closed = client.get("/bff/management/meetings?status=closed&type=gate_panel", headers=hdrs)
    assert [r["meeting_id"] for r in closed.json()["data"]["items"]] == [older["request_id"]]

    # Detail: positions, memo and the existing case-file view of one gate panel.
    detail = client.get(f"/bff/management/meetings/{older['request_id']}", headers=hdrs)
    assert detail.status_code == 200, detail.text
    data = detail.json()["data"]
    assert data["session_class"] == "gate_panel"
    assert {p["persona_id"]: p["stance"] for p in data["positions"]} == {
        "persona-alpha": "approve", "persona-risk-officer": "escalate",
    }
    assert data["memo"]["memo_id"] == "memo-gate-1"
    assert data["case_file_view"] == {"status": "unavailable", "reason": "no_case_file_recorded", "case_file": None}
    assert data["conclusion"]["gate_decision"] == "operator_decision"

    # Panel read failure leaves deliberative meetings visible and names the surface.
    state["status_override"]["/api/consult/requests"] = 503
    degraded = client.get("/bff/management/meetings", headers=hdrs)
    assert degraded.status_code == 200
    assert {r["meeting_id"] for r in degraded.json()["data"]["items"]} == {"mtg-001", "mtg-002"}
    assert degraded.json()["meta"]["surfaces"]["gate_panels"]["status"] == "unavailable"
    assert client.get("/bff/management/meetings/consult-unknown", headers=hdrs).status_code == 404


def test_historical_chair_reason_passes_through_bff_with_review_cause(meetings_stack):
    client, calls, state = meetings_stack
    raw = state['details']['mtg-002']
    placeholder = 'Synthesis empty or unreadable (model_output_missing); recorded as REVIEW with no proposal.'
    reason = 'Original diagnostic is open and unsubmitted; baseline evidence remains unavailable.'
    projected = placeholder + ' Recorded no-action reason (historical REVIEW unchanged): ' + reason
    raw.update(status='closed', outcome='REVIEW', synthesis_unreadable_reason='model_output_missing')
    raw['synthesis'] = {'outcome': 'REVIEW', 'summary': projected, 'no_action_reason': reason,
        'unreadable_reason': 'model_output_missing', 'proposals': [], 'actions': [], 'action_reviews': []}
    for path in ('/bff/management/meetings/mtg-002', '/bff/meetings/mtg-002'):
        response = client.get(path, headers=make_headers())
        assert response.status_code == 200, response.text
        body = response.json()['data']
        assert body['synthesis']['summary'] == projected
        assert body['synthesis']['no_action_reason'] == reason
        assert body['synthesis']['outcome'] == body['outcome'] == 'REVIEW'
        assert body['synthesis_unreadable_reason'] == 'model_output_missing'
        assert not body['synthesis']['proposals'] and not body['actions']
    assert all(call[0] == 'GET' for call in calls)


@pytest.mark.parametrize("outcome", ["hit", "empty", "unavailable"])
def test_operator_detail_keeps_actual_search_query_and_request_ref(meetings_stack, outcome):
    client, calls, state = meetings_stack
    raw = state['details']['mtg-002']
    item = {"item_id": "ev-1", "source_type": "research_finding", "excerpt": "public finding"}
    group = {"status": "ok" if outcome == "hit" else outcome, "items": [item] if outcome == "hit" else [],
             "truncated": False, "unavailable": [],
             "search_query": "momentum breakout after earnings", "search_request_id": "case-file-sess-1"}
    if outcome == "unavailable":
        group["unavailable"] = [{"owner": "search_gateway", "reason": "timeout"}]
    raw["case_file"] = {"groups": {"evidence": group}, "private_note": "RAW-CASE-MUST-NOT-LEAK"}
    for path in ('/bff/management/meetings/mtg-002', '/bff/meetings/mtg-002'):
        response = client.get(path, headers=make_headers("op-alice", roles=["operator"]))
        assert response.status_code == 200, response.text
        data = response.json()['data']
        search = data['evidence_search']
        assert search['query'] == "momentum breakout after earnings"
        assert search['request_ref'] == "case-file-sess-1"
        assert search['status'] == group['status']
        assert search['result_count'] == (1 if outcome == "hit" else 0)
        assert bool(search['unavailable']) == (outcome == "unavailable")
        assert "case_file" not in data and "RAW-CASE-MUST-NOT-LEAK" not in response.text
        assert all(row.get("item_id") != "ev-1" for row in data['case_file_items']) or outcome == "hit"
    assert all(call[0] == 'GET' for call in calls)


W48_PERSONA = "persona-6507750312870d03a241"
W48_NAME = "澄川｜2317 台股 Paper 學習 R2"


@pytest.fixture
def meeting_directory(meetings_stack, monkeypatch):
    client, _, _ = meetings_stack
    # Production composition mounts this middleware; the focused router fixture
    # uses the same tenant/request cache without loading unrelated app services.
    client.app.add_middleware(OwnerReadContextMiddleware)

    class Directory:
        calls = 0
        mode = "named"

        def list_personas(self):
            self.calls += 1
            assert selected_tenant.get() == "tenant-a"
            if self.mode == "unavailable":
                raise RuntimeError("directory unavailable")
            if self.mode == "missing":
                return []
            return [
                {"persona_id": W48_PERSONA, "display_name": W48_NAME},
                {"persona_id": "persona-alpha", "display_name": W48_NAME},
                {"persona_id": "servant-alice", "display_name": "PRIVATE_SERVANT_NAME"},
            ]

    directory = Directory()
    monkeypatch.setattr(display_names, "_source", directory)
    return directory


@pytest.mark.parametrize("path", ["/bff/management/meetings", "/bff/meetings"])
@pytest.mark.parametrize("status", ["open", "closed"])
@pytest.mark.parametrize("role", ["operator", "viewer", "trader"])
def test_normal_detail_names_preserve_lifecycle_and_anonymous_actors(
    meetings_stack, meeting_directory, path, status, role,
):
    client, calls, state = meetings_stack
    meeting_id = "mtg-9857b34f04dac356"
    raw = json.loads(json.dumps(_sample_meeting_detail()).replace("persona-alpha", W48_PERSONA))
    raw.update(meeting_id=meeting_id, status=status)
    action = {"action_id": "rt-action-2062525f1f69efb40a3dee02571203bc",
              "owner": W48_PERSONA, "owner_kind": "persona", "required_actor": W48_PERSONA,
              "action_state": "open", "revision": 4,
              "metadata": {"persona_id": W48_PERSONA, "persona_display_name": "STALE_ACTION_NAME"},
              "live_owner_status": {"action_state": "submitted", "required_actor": W48_PERSONA,
                                    "required_actor_display_name": "STALE_NEXT_NAME"}}
    raw["synthesis"]["actions"] = [copy.deepcopy(action)]
    raw["prior_actions"] = [copy.deepcopy(action)]
    raw["participant_action_capabilities"] = [{"persona_id": W48_PERSONA,
        "persona_display_name": "STALE_CAPABILITY_NAME", "can_receive_persona_action": True,
        "allowed_deliverables": ["research"]}]
    position = raw["rounds"][0]["positions"][0]
    position.update(persona_display_name="STALE_POSITION_NAME",
                    metadata={"persona_id": W48_PERSONA, "display_name": "STALE_NESTED_NAME",
                              "trader_id": "trader-alice"})
    servant = raw["participants"][-1]
    servant.update(persona_display_name="PRIVATE_SERVANT_NAME",
                   metadata={"display_name": "PRIVATE_SERVANT_NESTED_NAME", "agora_user_id": "trader-alice"})
    raw["subject_ref"].update(display_name="PRIVATE_TRADER_NAME",
                              metadata={"trader_id": "trader-alice", "name": "PRIVATE_TRADER_NESTED_NAME"})
    original = copy.deepcopy(raw)
    state["details"][meeting_id] = raw
    caller = {"operator": "op-alice", "viewer": "trader-bob", "trader": "trader-alice"}[role]
    response = client.get(f"{path}/{meeting_id}", headers={**make_headers(caller, roles=[role]),
                                                              "X-Tenant-Id": "tenant-a"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["status"] == "ok"
    for row in (body, body["data"]):
        assert row["status"] == status
        assert row["chair_persona_display_name"] == W48_NAME
        assert row["participants"][0]["persona_display_name"] == W48_NAME
        assert row["actions"][0]["action_state"] == "open"
        assert row["actions"][0]["revision"] == 4
        assert row["actions"][0]["live_owner_status"]["action_state"] == "submitted"
        assert row["synthesis"]["tally"] == raw["synthesis"]["tally"]
        assert row["rounds"][0]["positions"][0]["stance"] == position["stance"]
        assert row["participant_capabilities"][0]["can_receive_persona_action"] is True
        if role == "operator":
            assert row["anonymised_labels_revealed"] is True
            assert row["label_reveal"][position["label"]] == W48_PERSONA
            assert row["actions"][0]["owner"] == row["actions"][0]["required_actor"] == W48_PERSONA
            assert row["participant_capabilities"][0]["persona_id"] == W48_PERSONA
            # Source names/history are additive, never rewritten in place.
            assert row["rounds"][0]["positions"][0]["persona_display_name"] == "STALE_POSITION_NAME"
        else:
            assert row["anonymised_labels_revealed"] is False and row["label_reveal"] is None
            for subtree in (row["rounds"], row["actions"], row["prior_actions"],
                            row["participant_capabilities"], row["synthesis"]["actions"]):
                serialized = json.dumps(subtree)
                assert W48_PERSONA not in serialized and "STALE_" not in serialized
            if role == "viewer":
                assert "PRIVATE_" not in response.text and "trader-alice" not in response.text
                assert "persona_display_name" not in row["participants"][-1]
            else:
                assert row["participants"][-1]["persona_display_name"] == "PRIVATE_SERVANT_NAME"
    assert meeting_directory.calls == 1
    assert raw == original
    assert all(call[0] == "GET" for call in calls)


@pytest.mark.parametrize("mode", ["missing", "unavailable"])
@pytest.mark.parametrize("path", ["/bff/management/meetings", "/bff/meetings"])
def test_normal_detail_directory_failure_keeps_historical_fallback_and_work_state(
    meetings_stack, meeting_directory, mode, path,
):
    client, _, state = meetings_stack
    meeting_directory.mode = mode
    response = client.get(f"{path}/mtg-001", headers={**make_headers(), "X-Tenant-Id": "tenant-a"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == state["details"]["mtg-001"]["status"]
    assert body["meta"]["status"] == "ok"
    assert body["chair_persona_display_name"] == "persona-alpha"
    assert body["chair_persona_name_missing"] is True
    assert body["participants"][0]["persona_name_missing"] is True
    assert meeting_directory.calls == 1


def test_gate_panel_detail_and_list_share_names_once_per_request(meetings_stack, meeting_directory):
    client, _, state = meetings_stack
    panel = _gate_panel(1, created_at="2026-11-15T08:00:00Z", completed_at="2026-11-15T08:04:00Z", version=3)
    state["panels"] = [panel]
    state["panel_transcripts"] = {panel["request_id"]: _gate_transcript(panel["request_id"])}
    for path in ("/bff/management/meetings", "/bff/meetings"):
        before = meeting_directory.calls
        listing = client.get(path, headers={**make_headers(), "X-Tenant-Id": "tenant-a"}).json()
        item = next(row for row in listing["items"] if row["meeting_id"] == panel["request_id"])
        assert item["subject_persona_display_name"] == W48_NAME
        assert item["participants"][0]["persona_display_name"] == W48_NAME
        assert meeting_directory.calls == before + 1
        detail = client.get(f"{path}/{panel['request_id']}", headers={**make_headers(), "X-Tenant-Id": "tenant-a"}).json()
        assert detail["status"] == detail["data"]["status"] == "published"
        assert detail["meta"]["status"] == "ok"
        assert detail["data"]["subject_persona_display_name"] == W48_NAME
        assert detail["data"]["participants"][0]["persona_display_name"] == W48_NAME
        assert meeting_directory.calls == before + 2


def test_private_servant_chair_is_not_named_for_unrelated_viewer(meetings_stack, meeting_directory):
    client, _, state = meetings_stack
    state["details"]["mtg-001"]["chair_persona_id"] = "servant-alice"
    state["meetings"] = [_sample_meeting_summary(chair="servant-alice")]
    state["meetings"][0]["chair_persona_display_name"] = "PRIVATE_STALE_CHAIR_NAME"
    headers = {**make_headers("trader-bob", roles=["viewer"]), "X-Tenant-Id": "tenant-a"}
    response = client.get("/bff/meetings/mtg-001", headers=headers)
    assert response.status_code == 200, response.text
    assert "PRIVATE_SERVANT_NAME" not in response.text
    assert "chair_persona_display_name" not in response.json()
    response = client.get("/bff/meetings", headers=headers)
    assert response.status_code == 200, response.text
    assert "PRIVATE_" not in response.text
    assert "chair_persona_display_name" not in response.json()["items"][0]


@pytest.mark.parametrize('path', ['/bff/management/meetings', '/bff/meetings'])
@pytest.mark.parametrize('placement', ['original', 'synthesis', 'null_fallback'])
@pytest.mark.parametrize('role', ['operator', 'viewer'])
def test_normal_detail_structured_review_and_actor_qualified_references(meetings_stack, path, placement, role):
    from services.control_plane.bff.meetings.test_client_execution_state import anonymous_reference_meeting

    client, calls, state = meetings_stack
    raw = anonymous_reference_meeting()
    action = raw['synthesis']['actions'][0]
    raw['prior_actions'] = [copy.deepcopy(action)]
    if placement == 'original':
        raw['actions'] = [copy.deepcopy(action)]
        raw['synthesis'].pop('actions')
    elif placement == 'null_fallback':
        raw['actions'] = None
    original = copy.deepcopy(raw)
    state['details'][raw['meeting_id']] = raw
    response = client.get(f"{path}/{raw['meeting_id']}", headers=make_headers('reader', roles=[role]))
    assert response.status_code == 200, response.text
    for row in (response.json(), response.json()['data']):
        # Public roster and actual capability limits do not reveal the anonymous discussion mapping.
        assert [{k: p[k] for k in ('persona_id', 'role', 'style')} for p in row['participants']] == raw['participants']
        assert row['participant_capabilities'][0]['can_receive_persona_action'] is True
        assert row['participant_capabilities'][1]['can_receive_persona_action'] is False
        assert row['participant_capabilities'][1]['restrictions'] == ['advisory_only']
        for key in ('actions', 'prior_actions'):
            shaped = row[key][0]
            assert shaped['ticket_id'] == shaped['action_id'] == 'rt-action-synthetic'
            assert shaped['state'] == 'open' and shaped['revision'] == 0
            assert shaped['acceptance_criterion'] == action['acceptance_criterion']
            assert shaped['live_owner_status']['ticket']['downstream'] == action['live_owner_status']['ticket']['downstream']
            assert 'foreign' not in json.dumps(shaped) and 'private' not in json.dumps(shaped)
            if role == 'operator':
                assert shaped['next_review'] == action['next_review']
                assert shaped['source_refs'] == action['source_refs']
                assert shaped['live_owner_status']['ticket'] == action['live_owner_status']['ticket']
            else:
                assert shaped['next_review'] == 'Next MT-1 pool evolution review for #?.'
                assert shaped['live_owner_status']['ticket']['next_review'] == shaped['next_review']
                assert shaped['source_refs'] == ['artifact-paper-synthetic', 'pool:persona-unrelated:v3',
                                                 'pool:persona-synthetic-chair-extended:v2']
                assert shaped['evidence_refs'] == [
                    action['evidence_refs'][0],
                    {'id': 'evidence-safe-2', 'technical_details': {'summary': 'Checked by #?', 'digest': 'digest-synthetic'}},
                ]
                assert row['rounds'][0]['positions'][0]['label'] == 'A'
                assert 'persona_id' not in row['rounds'][0]['positions'][0]
                assert row['label_reveal'] is None
        if 'actions' in row['synthesis']:
            assert row['synthesis']['actions'] == row['actions']
    assert raw == original
    assert all(call[0] == 'GET' for call in calls)


def test_human_owned_action_references_keep_the_ordinary_contract(meetings_stack):
    from services.control_plane.bff.meetings.test_client_execution_state import anonymous_reference_meeting

    client, _, state = meetings_stack
    raw = anonymous_reference_meeting()
    action = raw['synthesis']['actions'][0]
    action.update(assignee='human-synthetic', assignee_kind='human', next_review='After human-synthetic supplies data')
    action['source_refs'] = ['human:human-synthetic', 'pool:persona-synthetic-chair:v7']
    action['live_owner_status']['ticket'].update(assignee='human-synthetic', assignee_kind='human',
        required_actor='human-synthetic', next_review=action['next_review'])
    state['details'][raw['meeting_id']] = raw
    response = client.get(f"/bff/management/meetings/{raw['meeting_id']}", headers=make_headers('reader', roles=['viewer']))
    assert response.status_code == 200
    shaped = response.json()['actions'][0]
    assert shaped['assignee'] == action['assignee']
    assert shaped['source_refs'] == action['source_refs']
    assert shaped['next_review'] == action['next_review']
    assert shaped['live_owner_status']['ticket'] == action['live_owner_status']['ticket']


@pytest.fixture
def consultation_meetings_stack(tmp_path, monkeypatch):
    from services.consultation import main as consultation_main
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", "")
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", "")
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_CONSULTATION_API_URL", "http://consultation.real")

    consult_store = ConsultationStore(str(tmp_path / "real_consult"))
    wf_store = WorkflowStateStore(tmp_path / "real_wf.sqlite3")
    monkeypatch.setattr(consultation_main, "store", consult_store)
    monkeypatch.setattr(consultation_main, "workflow_state", wf_store)
    monkeypatch.setattr(consultation_main, "meeting_provider", None)
    monkeypatch.setattr(consultation_main, "auto_run_meetings", False)
    consult_client = TestClient(consultation_main.app)

    upstream_calls: List[Tuple[str, str]] = []

    def bridge_transport(req, timeout=5):
        u = urlsplit(req.full_url)
        assert u.hostname == "consultation.real", req.full_url
        upstream_calls.append((req.method, u.path))
        hdrs = {k.lower(): v for k, v in req.header_items()}
        path_qs = f"{u.path}?{u.query}" if u.query else u.path
        resp = consult_client.request(req.method, path_qs, headers=hdrs)
        if resp.status_code >= 400:
            raise HTTPError(req.full_url, resp.status_code, "upstream", {}, io.BytesIO(resp.content))
        res = io.BytesIO(resp.content)
        res.status = resp.status_code
        return res

    monkeypatch.setattr("urllib.request.urlopen", bridge_transport)
    app = build_bff_app()
    app.include_router(
        create_meetings_router(
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            require_operator_role=require_operator_role,
            bff_error=bff_error,
            utc_now=utc_now,
        )
    )
    bff = TestClient(app)
    return bff, consult_store, wf_store, upstream_calls


def test_real_consultation_to_bff_wait_state_readback_and_visibility(consultation_meetings_stack):
    from acceptance import meeting_action_followthrough as maf

    bff, consult_store, wf_store, upstream_calls = consultation_meetings_stack
    live_wait = {
        "meeting_id": "mtg-e2e-wait-live",
        "meeting_type": "MT-1",
        "tenant_id": "tenant-a",
        "topic": "Pool evolution review for persona-alpha (2026-W52)",
        "status": "waiting_for_evidence",
        "chair_persona_id": "persona-alpha",
        "convened_by": {"kind": "persona", "id": "persona-alpha"},
        "participants": [
            {"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"},
            {"persona_id": "persona-beta", "role": "trading_peer", "origin": "institutional"},
        ],
        "round": 2,
        "rounds": [
            {"round": 1, "positions": [{"persona_id": "persona-alpha", "label": "A", "summary": "r1"}]},
            {"round": 2, "positions": [{"persona_id": "persona-beta", "label": "B", "summary": "r2"}]},
        ],
        "created_at": "2026-12-29T01:00:00Z",
        "wait_state": {
            "status": "waiting",
            "meeting_id": "mtg-e2e-wait-live",
            "ticket_id": "rt-action-e2e-wait-1",
            "assignee": "persona-beta",
            "question": "Provide turnover breakdown for sensitive check",
            "deadline_at": "2026-12-30T09:00:00Z",
            "completed_rounds": [1, 2],
            "resumed_once": False,
            "calls_made": 4,
            "budget_used": {"calls_made": 4, "max_calls": 12},
            "reason": "INTERNAL_CHAIR_REASON_E2E",
        },
    }
    dead_wait = copy.deepcopy(live_wait)
    dead_wait["meeting_id"] = "mtg-e2e-wait-dead"
    dead_wait["created_at"] = "2026-12-29T02:00:00Z"
    dead_wait["wait_state"]["meeting_id"] = "mtg-e2e-wait-dead"
    dead_wait["wait_state"]["ticket_id"] = "rt-action-e2e-wait-dead"
    consult_store.put_meeting(copy.deepcopy(live_wait))
    consult_store.put_meeting(copy.deepcopy(dead_wait))
    stored_before = copy.deepcopy(consult_store.get_meeting("mtg-e2e-wait-live"))

    wf_store.ensure_request(tenant_id="tenant-a", request_id="mtg-e2e-wait-dead")
    for _ in range(3):
        claim = wf_store.claim_next(tenant_id="tenant-a", lease_owner="w1", lease_seconds=60)
        assert claim is not None
        wf_store.block(claim, reason="boom", max_blocked_attempts=3, retry_after_seconds=0)

    expected_ws = {
        "ticket_id": "rt-action-e2e-wait-1",
        "assignee": "persona-beta",
        "question": "Provide turnover breakdown for sensitive check",
        "deadline_at": "2026-12-30T09:00:00Z",
    }
    op_headers = make_headers("op-alice", roles=["operator"], tenant="tenant-a")
    for base_path in ("/bff/management/meetings", "/bff/meetings"):
        upstream_calls.clear()
        rl = bff.get(f"{base_path}?status=waiting_for_evidence&limit=50", headers=op_headers)
        assert rl.status_code == 200, rl.text
        lb = rl.json()
        assert lb["data"]["summary"]["dead_letter_count"] == 1
        assert [it["meeting_id"] for it in lb["items"]] == ["mtg-e2e-wait-live"]
        assert lb["items"][0]["wait_state"] == expected_ws
        assert lb["data"]["items"][0]["wait_state"] == expected_ws
        # Exactly one meetings list GET + one gate panels GET (no per-row reads).
        assert [p for m, p in upstream_calls if p == "/api/consult/meetings"] == ["/api/consult/meetings"]
        assert not any(p.startswith("/api/consult/meetings/mtg-") for _, p in upstream_calls)

        upstream_calls.clear()
        rd = bff.get(f"{base_path}/mtg-e2e-wait-live", headers=op_headers)
        assert rd.status_code == 200, rd.text
        db = rd.json()
        assert db["wait_state"] == expected_ws
        assert db["data"]["wait_state"] == expected_ws
        assert upstream_calls == [("GET", "/api/consult/meetings/mtg-e2e-wait-live")]

        # Dead-lettered meeting hides wait_state and reports execution_failed.
        rdead = bff.get(f"{base_path}/mtg-e2e-wait-dead", headers=op_headers)
        assert rdead.status_code == 200
        assert rdead.json()["effective_status"] == "execution_failed"
        assert "wait_state" not in rdead.json() and "wait_state" not in rdead.json()["data"]

    # Viewer and trader see no wait_state and no sensitive ticket/question/internal keys.
    for role, sub, extra in (
        ("viewer", "viewer-1", None),
        ("trader", "trader-bob", {"agora_user_id": "trader-bob"}),
    ):
        hdrs = make_headers(sub, roles=[role], tenant="tenant-a", extra_claims=extra)
        vl = bff.get("/bff/meetings?status=waiting_for_evidence&limit=50", headers=hdrs)
        vd = bff.get("/bff/meetings/mtg-e2e-wait-live", headers=hdrs)
        assert vl.status_code == 200 and vd.status_code == 200
        assert "wait_state" not in vl.json()["items"][0]
        assert "wait_state" not in vd.json() and "wait_state" not in vd.json()["data"]
        for leaked in ("rt-action-e2e-wait-1", "Provide turnover breakdown", "INTERNAL_CHAIR_REASON_E2E", "budget_used"):
            assert leaked not in vl.text and leaked not in vd.text

    # Read-only acceptance verifier passes end-to-end against real Consultation->BFF.
    def _make_fetch(hdrs):
        def _get(path):
            if path == "/bff/me":
                is_op = hdrs is op_headers
                return {"data": {"operator_id": "op-alice" if is_op else "viewer-1",
                                 "tenant_id": "tenant-a",
                                 "roles": ["operator"] if is_op else ["viewer"]}}
            r = bff.get(path, headers=hdrs)
            if r.status_code >= 400:
                raise RuntimeError(f"http_{r.status_code}")
            return r.json()
        return _get

    viewer_headers = make_headers("viewer-1", roles=["viewer"], tenant="tenant-a")
    report = maf.check_wait_evidence_readback(
        _make_fetch(op_headers),
        "mtg-e2e-wait-live",
        expected_scope=("tenant-a", "MT-1", "pool:persona-alpha"),
        expected_ticket_id="rt-action-e2e-wait-1",
        viewer_fetch=_make_fetch(viewer_headers),
        evidence_mode="deterministic_replay",
    )
    assert report["passed"] is True and report["verdict"] == "passed", report
    assert report["viewer_negative"]["wait_state_withheld"] is True
    assert "Provide turnover breakdown" not in json.dumps(report)
    assert consult_store.get_meeting("mtg-e2e-wait-live") == stored_before


@pytest.fixture
def round_meeting():
    import hashlib
    from services.consultation import meeting_outputs

    mid, source = "mtg-original", "chair-question"
    identity = json.dumps(["tenant-a", mid, source], separators=(",", ":"))
    tid = "rt-action-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    assignment = dict(assignee="persona-beta", assignee_kind="persona", acceptance_criterion="Compare both options")
    receipt = dict(**assignment, source_action_id=source, action_id=tid, ticket_id=tid, state="open",
                   deliverable="Options by persona-beta", source_refs=["facts:visible"], dispatch_error=None,
                   downstream=meeting_outputs._action_ticket_downstream(tid), due_at="2026-12-29T03:00:00Z")
    return dict(meeting_id=mid, tenant_id="tenant-a", meeting_type="MT-1", status="closed",
                meeting_series={"meeting_type": "MT-1", "subject_ref": "pool:alpha"},
                created_at="2026-12-29T01:00:00Z", closed_at="2026-12-29T04:00:00Z",
                wait_state=dict(**assignment, meeting_id=mid, ticket_id=tid, status="timed_out",
                                resumed_once=True, completed_rounds=[1, 2], question="internal question"),
                actions=[], prior_actions=[], synthesis={"actions": [], "no_action_reason": f"Waiting on {tid}"},
                in_round_actions=[receipt], action_decision_frozen=True,
                case_file_items=[{"item_id": "facts:visible", "excerpt": "Two options"},
                                 {"item_id": "facts:private", "scope": "persona_private"}])


@pytest.mark.parametrize("resumed", [False, True])
def test_closed_round_readback(consultation_meetings_stack, round_meeting, monkeypatch, resumed):
    from services.consultation import meeting_outputs, workflow_executor

    bff, store, _, upstream = consultation_meetings_stack
    m = round_meeting
    mid = m["meeting_id"]
    row, = m["in_round_actions"]
    tid = row["ticket_id"]
    if resumed:
        m["wait_state"]["status"] = "resumed"
        m["prior_actions"] = [dict(row, meeting_id=mid, state="submitted", revision=1)]
    ticket = dict(row, meeting_id=mid, owner=row["assignee"], state="submitted" if resumed else "open",
                  revision=int(resumed), evidence_refs=[{"item_id": "facts:private", "excerpt": "hidden"},
                                                       {"tenant_id": "other", "excerpt": "foreign"}])
    ref = dict(action_id=tid, origin_meeting_id=mid, reviewing_meeting_id="mtg-next", submitted_revision=1,
               reason="invalid_review_criterion_or_evidence", detail="criterion_changed")
    calls = []

    def read(tenant, action_id):
        calls.append((tenant, action_id))
        return {"status": "ok", "ticket": ticket}

    monkeypatch.setattr(meeting_outputs, "read_action_status", read)
    monkeypatch.setattr(store, "get_latest_failed_chair_review", lambda **kw: ref)
    store.put_meeting(copy.deepcopy(m))
    before = copy.deepcopy(store.get_meeting(mid))
    base = "/bff/management/meetings"
    path = f"{base}/{mid}"
    listed = bff.get(base, headers=make_headers())
    assert listed.status_code == 200 and "in_round_actions" not in listed.text and not calls
    assert bff.get(path, headers=make_headers(tenant="other")).status_code == 404 and not calls
    upstream.clear()
    detail = bff.get(path, headers=make_headers()).json()
    assert upstream == [("GET", f"/api/consult/meetings/{mid}")]
    assert calls == [("tenant-a", tid)]
    assert detail["in_round_actions"] == detail["data"]["in_round_actions"]
    projected, = detail["in_round_actions"]
    assert {k: projected[k] for k in row} == row
    live = projected["live_owner_status"]["ticket"]
    assert live["revision"] == int(resumed) and live["state"] == ticket["state"]
    assert live["evidence_refs"] == []
    assert projected.get("last_failed_chair_review", {}).get("submitted_revision") == (1 if resumed else None)
    assert not detail["actions"] and not detail["synthesis"]["actions"]
    assert "in_round_actions" not in detail["synthesis"] and not detail["prior_actions"]
    assert "wait_state" not in detail and "wait_state" not in detail["data"]
    assert "internal question" not in json.dumps(detail)
    viewer = bff.get(path, headers=make_headers("reader", roles=["viewer"])).json()
    anon, = viewer["in_round_actions"]
    assert "persona-beta" not in json.dumps(anon) and "assignee" not in anon
    assert "owner" not in anon["live_owner_status"]["ticket"]
    monkeypatch.setattr(workflow_executor, "_api_get", lambda *_: detail)
    proxy = workflow_executor._HttpMeetingStoreProxy(object(), mid, "trace")
    assert proxy.get_meeting(mid)["in_round_actions"] == [row]
    assert store.get_meeting(mid) == before


def test_resumed_wait_on_existing_ticket_stays_prior_work(consultation_meetings_stack, round_meeting, monkeypatch):
    from services.consultation import meeting_outputs

    bff, store, _, _ = consultation_meetings_stack
    m = round_meeting
    m.pop("in_round_actions")
    tid = "rt-action-older"
    m["wait_state"].update(status="resumed", ticket_id=tid)
    prior = dict(action_id=tid, ticket_id=tid, meeting_id="mtg-earlier", state="submitted", revision=1)
    m["prior_actions"] = [prior]
    store.put_meeting(m)
    calls = []

    def read(tenant, ticket_id):
        calls.append((tenant, ticket_id))
        return {"status": "ok", "ticket": prior}

    monkeypatch.setattr(meeting_outputs, "read_action_status", read)
    detail = bff.get("/bff/management/meetings/" + m["meeting_id"], headers=make_headers()).json()
    assert calls == [("tenant-a", tid)]
    assert not detail.get("in_round_actions") and not detail.get("wait_state")
    action, = detail["prior_actions"]
    assert (action["meeting_id"], action["ticket_id"]) == ("mtg-earlier", tid)


@pytest.mark.parametrize("change", [
    lambda m: m.pop("in_round_actions"),
    lambda m: m.pop("wait_state"),
    lambda m: m["wait_state"].update(tenant_id="other"),
    lambda m: m["wait_state"].update(meeting_id="other"),
    lambda m: m["wait_state"].update(ticket_id="older"),
    lambda m: m["wait_state"].update(resumed_once=False),
    lambda m: m["wait_state"].update(private=True),
    lambda m: m["in_round_actions"][0].update(source_action_id="swapped"),
    lambda m: m["in_round_actions"][0].update(tenant_id="other"),
    lambda m: m["in_round_actions"][0].update(meeting_id="other"),
    lambda m: m["in_round_actions"][0].update(dispatch_error="failed"),
    lambda m: m["in_round_actions"][0].update(action_id="different"),
    lambda m: m["in_round_actions"][0].pop("deliverable"),
    lambda m: m["in_round_actions"][0]["downstream"].update(id="older"),
    lambda m: m["in_round_actions"].append({"ticket_id": "another"}),
    lambda m: m.update(status="waiting_for_evidence"),
])
def test_no_lookup_for_unbound_or_active_wait(round_meeting, change, monkeypatch):
    from types import SimpleNamespace
    from services.consultation import meetings, meeting_outputs
    from services.control_plane.bff.meetings.client import shape_meeting_detail

    m = round_meeting
    change(m)
    m["prior_actions_source"] = {"status": "ok"}
    monkeypatch.setattr(meeting_outputs, "read_action_status", lambda *_: pytest.fail("unbound lookup"))
    view = meetings.get_meeting_detail_view(SimpleNamespace(get_meeting=lambda _: m),
                                            meeting_id=m["meeting_id"], tenant_id=m["tenant_id"])
    if m["status"] != "closed":
        assert view["in_round_actions"] == m["in_round_actions"]
    result = shape_meeting_detail(view, is_operator=True, caller_user_id="op", snapshot_at="now", tenant_id="tenant-a")
    assert not result.get("in_round_actions") and not result["data"].get("in_round_actions")


@pytest.mark.parametrize("duplicate", ["receipt", "actions", "prior_actions"])
@pytest.mark.parametrize("outage", ["denied", "unavailable", "wrong_origin"])
def test_closed_round_reads_once_without_stale_owner_state(
        consultation_meetings_stack, round_meeting, monkeypatch, duplicate, outage):
    from services.consultation import meeting_outputs

    bff, store, _, _ = consultation_meetings_stack
    m = round_meeting
    row, = m["in_round_actions"]
    row.update(live_owner_status={"status": "ok", "ticket": {"state": "accepted"}},
               last_failed_chair_review={"reason": "stale"})
    if duplicate == "receipt":
        m["in_round_actions"].append(copy.deepcopy(row))
    elif duplicate == "actions":
        m["synthesis"]["actions"] = [row]
    else:
        m["prior_actions"] = [row]
    calls = []

    def read(tenant, tid):
        calls.append((tenant, tid))
        if outage == "wrong_origin":
            return {"status": "ok", "ticket": dict(row, meeting_id="other")}
        return {"status": outage, "reason": "owner_read_failed"}

    monkeypatch.setattr(meeting_outputs, "read_action_status", read)
    store.put_meeting(m)
    detail = bff.get("/bff/management/meetings/" + m["meeting_id"], headers=make_headers()).json()
    assert calls == [("tenant-a", row["ticket_id"])]
    assert bool(detail.get("in_round_actions")) == (duplicate == "receipt")
    if duplicate == "receipt":
        projected, = detail["in_round_actions"]
        live = projected["live_owner_status"]
        assert live["status"] == ("unavailable" if outage == "wrong_origin" else outage)
        assert "ticket" not in live and "last_failed_chair_review" not in projected
        assert detail["meta"]["surfaces"]["chair_review_readback"]["status"] == "unavailable"
