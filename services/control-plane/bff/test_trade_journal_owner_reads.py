"""Local integration: mounted BFF, signed JWTs, real owner routes/stores.

Only HTTP transport is in-process; fixtures are synthetic, not hosted evidence.

GENUINE BLOCKER: the audited defect was on the default mounted journal routes,
including browser-session middleware. A router-only app cannot prove that the
production composition forwards caller authority to the real tenant owners or
ignores configured legacy file projections. This narrow owner/composition suite
is explicitly allowlisted; the non-whitelisted-main-importer ceiling stays zero.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from services.control_plane.bff import trade_journal
from services.persona.write_owner import CreatePersonaRequest, PersistentPersonaOwner, create_app
from services.runtime_auth_inbound import encode_jwt_hs256
from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore

SECRET = "journal-read-regression-only-not-a-live-secret"
PATH = "/bff/personas/p1"


def headers(tenant="alpha", **claims):
    payload = {"sub": "test-operator", "roles": ["operator"], "exp": int(time.time()) + 300, **claims}
    if tenant is not None:
        payload["tenant_id"] = tenant
    return {"Authorization": "Bearer " + encode_jwt_hs256(payload, secret=SECRET)}


def _lesson_test_stack(persona_path):
    """Real mounted owner routes; replace only HTTP transport, including after OS restart."""
    from services.memory.main import app as memory_app

    persona = TestClient(create_app(PersistentPersonaOwner.from_json_path(persona_path)))
    memory = TestClient(memory_app)
    calls = []

    def transport(req, timeout=5):
        calls.append((req.get_method(), req.full_url, dict(req.header_items())))
        prefix, client = ("http://test-memory", memory) if req.full_url.startswith("http://test-memory") else ("http://test-persona", persona)
        assert req.full_url.startswith(prefix), req.full_url
        response = client.request(req.get_method(), req.full_url.removeprefix(prefix),
                                  content=req.data, headers=dict(req.header_items()))
        if response.status_code >= 400:
            raise HTTPError(req.full_url, response.status_code, "owner rejection", {}, io.BytesIO(response.content))
        result = io.BytesIO(response.content)
        result.status = response.status_code
        return result

    # Composition constructs its read ports at import time. Bind the same owner
    # transport before importing, as in the original mounted-owner fixture.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(trade_journal.urllib_request, "urlopen", transport)
        from services.control_plane.bff import main
    return TestClient(main.app), memory, calls, transport


@pytest.fixture
def lesson_owners(owners, monkeypatch, tmp_path):
    monkeypatch.delenv("PANTHEON_TRADE_JOURNAL_COMMAND_OWNER_URL", raising=False)
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://test-memory")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_DATA_DIR", str(tmp_path / "governance"))
    candidate_path = tmp_path / "trade_lesson_candidates.json"
    monkeypatch.setenv("PANTHEON_TRADE_LESSON_CANDIDATE_STORE", str(candidate_path))
    persona_path = tmp_path / "lesson-personas.json"
    persona = PersistentPersonaOwner.from_json_path(persona_path)
    snapshots = [{"lesson_candidate_id": f"lesson-{i}", "id": "stale-alias",
                  "scope": "execution", "proposed_change": "Inspect order timing", "confidence": .8,
                  "review_state": "proposed"} for i in range(1, 5)]
    # Older reflection data used only id and may have stale receipt/state fields.
    snapshots.append({"id": "legacy-id", "review_state": "endorsed", "receipt": {"reason": "stale"}})
    snapshots.append({"id": "not-registered", "review_state": "endorsed"})
    reflection = {"reflection_id": "r1", "persona_id": "p1", "trigger": "scheduled_pattern",
                  "environment": "paper", "review_state": "proposed", "mistakes": [],
                  "counterfactuals": [], "lesson_candidates": snapshots}
    persona.create(CreatePersonaRequest(actor_id="fixture", persona_id="p1", name="Fixture", mandate="Test only",
                                       tenant_id="alpha", metadata={"trade_reflections": [reflection]}))
    client, memory, calls, transport = _lesson_test_stack(persona_path)
    monkeypatch.setattr(trade_journal.urllib_request, "urlopen", transport)
    for candidate_id, persona_id, tenant in [(f"lesson-{i}", "p1", "alpha") for i in range(1, 5)] + [
        ("legacy-id", "p1", "alpha"), ("other-persona", "p2", "alpha"), ("other-tenant", "p1", "beta")
    ]:
        candidate = {"lesson_candidate_id": candidate_id, "reflection_id": "r1", "persona_id": persona_id,
                     "tenant_id": tenant, "trade_episode_ids": ["e0"], "scope": "execution",
                     "proposed_change": "Increase capital allocation" if candidate_id == "lesson-4" else "Inspect order timing",
                     "confidence": .8, "review_state": "proposed", "created_at": "2026-12-01T00:00:00Z",
                     "updated_at": "2026-12-01T00:00:00Z", "expiry": "2027-12-01T00:00:00Z", "reflection_version": "v1"}
        response = memory.post("/api/memory/trade-lessons", json=candidate, headers=headers(tenant))
        assert response.status_code == 201, response.text
    return client, calls, candidate_path, persona_path


def _decide(client, candidate_id, decision, *, key=None, **extra):
    return client.post(PATH + f"/trade-lessons/{candidate_id}:decide",
                       headers={**headers(), "Idempotency-Key": key or f"browser-{candidate_id}"},
                       json={"reason": "Operator reviewed the evidence", "decision": decision, **extra})


def _candidates(client):
    response = client.get(PATH + "/trade-reflections", headers=headers())
    assert response.status_code == 200, response.text
    return {c["id"]: c for c in response.json()["data"][0]["lesson_candidates"]}


def test_shipped_browser_decisions_actual_memory_and_restart(lesson_owners, monkeypatch):
    client, calls, candidate_path, persona_path = lesson_owners
    receipts = {}
    for i, decision in enumerate(("endorsed", "rejected", "quarantined"), 1):
        candidate_id = f"lesson-{i}"
        response = _decide(client, candidate_id, decision)
        assert response.status_code == 202, response.text
        data = response.json()["data"]
        assert data["review_state"] == decision
        assert data["resource_id"] == candidate_id
        assert data["commandId"] == data["receipt_id"] == f"lesson-{candidate_id}"
        assert data["receipt"]["action"] == {"endorsed": "endorse", "rejected": "reject", "quarantined": "quarantine"}[decision]
        assert data["receipt"]["operator_id"] == "test-operator"
        receipts[candidate_id] = data
        replay = _decide(client, candidate_id, decision)
        assert replay.status_code == 202 and replay.json()["meta"]["idempotent_replay"] is True
        assert replay.json()["data"] == data
    # Change one candidate later; the old idempotency response must stay the original endorsement.
    updated = _decide(client, "lesson-1", "endorse", key="later-endorsement", target_env="paper")
    assert updated.status_code == 202, updated.text
    assert updated.json()["data"]["receipt"]["decided_at"] != receipts["lesson-1"]["receipt"]["decided_at"]
    calls.clear()
    candidates = _candidates(client)
    assert [candidates[f"lesson-{i}"]["review_state"] for i in range(1, 5)] == ["endorsed", "rejected", "quarantined", "proposed"]
    assert candidates["lesson-1"]["receipt"] == updated.json()["data"]["receipt"]
    assert candidates["not-registered"]["review_state"] == "unknown"
    assert candidates["legacy-id"]["receipt"] is None
    assert candidates["legacy-id"]["review_state"] == "proposed"
    memory_reads = [c for c in calls if c[1].startswith("http://test-memory")]
    assert len(memory_reads) == 1 and memory_reads[0][0] == "GET"
    assert memory_reads[0][1].endswith("?persona_id=p1")
    assert memory_reads[0][2]["X-tenant-id"] == "alpha"
    saved = json.loads(candidate_path.read_text())
    assert len(saved["idempotency"]) == 4  # one per new command, no duplicate decision on retry
    assert len(saved["candidates"]) == 7
    # A genuinely separate interpreter rebuilds Memory, Persona and the mounted BFF from disk.
    code = '''
import json, os, runpy, sys
from pathlib import Path
m = runpy.run_path(sys.argv[1])
client, memory, calls, transport = m["_lesson_test_stack"](Path(sys.argv[2]))
m["trade_journal"].urllib_request.urlopen = transport
data = m["_candidates"](client)
assert [data[f"lesson-{i}"]["review_state"] for i in range(1, 5)] == ["endorsed", "rejected", "quarantined", "proposed"]
replay = m["_decide"](client, "lesson-1", "endorsed")
assert replay.status_code == 202 and replay.json()["meta"]["idempotent_replay"]
print(json.dumps(replay.json()["data"]))
'''
    process = subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve()), str(persona_path)],
                             capture_output=True, text=True, timeout=45)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout.strip().splitlines()[-1]) == receipts["lesson-1"]


@pytest.mark.parametrize("decision,state", [("endorse", "endorsed"), ("reject", "rejected"),
                                            ("quarantine", "quarantined"), ("expire", "expired")])
def test_valid_owner_verbs_remain_valid(lesson_owners, decision, state):
    client, _, _, _ = lesson_owners
    response = _decide(client, "lesson-1", decision)
    assert response.status_code == 202, response.text
    assert response.json()["data"]["review_state"] == state
    assert _candidates(client)["lesson-1"]["receipt"] == response.json()["data"]["receipt"]


@pytest.mark.parametrize("row_count", [0, 1, 100])
def test_reflection_owner_read_count_is_independent_of_rows(lesson_owners, monkeypatch, row_count):
    _, _, _, persona_path = lesson_owners
    owner = PersistentPersonaOwner.from_json_path(persona_path)
    owner.try_metadata_cas("p1", guard=lambda _: True, metadata_updates=lambda cur: {
        "trade_reflections": [{**cur.metadata["trade_reflections"][0], "reflection_id": f"r-{i}"}
                              for i in range(row_count)],
    }, actor_id="fixture")
    client, _, calls, transport = _lesson_test_stack(persona_path)
    monkeypatch.setattr(trade_journal.urllib_request, "urlopen", transport)
    response = client.get(PATH + "/trade-reflections?limit=100", headers=headers())
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]) == row_count
    assert sum(url.startswith("http://test-memory") for _, url, _ in calls) == (1 if row_count else 0)
    calls.clear()
    response = client.get(PATH + "/trade-reflections?cursor=100&limit=100", headers=headers())
    assert response.status_code == 200 and response.json()["data"] == []
    assert not any(url.startswith("http://test-memory") for _, url, _ in calls)


def test_existing_owner_receipt_in_legacy_id_snapshot_is_preserved(lesson_owners):
    client, _, candidate_path, _ = lesson_owners
    from services.persona.lesson_governance import TradeLessonCandidateStore
    store = TradeLessonCandidateStore(candidate_path)
    old = store.get("legacy-id")
    receipt = {"operator_id": "previous-operator", "decided_at": "2026-11-01T00:00:00Z",
               "action": "reject", "reason": "Recorded historic decision"}
    store.update({**old, "review_state": "rejected", "receipt": receipt})
    candidate = _candidates(client)["legacy-id"]
    assert candidate["id"] == "legacy-id" and candidate["review_state"] == "rejected"
    assert candidate["receipt"] == receipt  # Older owner receipts have no audit_receipt_id.


def test_sensitive_evidence_errors_and_access_checks(lesson_owners):
    client, calls, candidate_path, _ = lesson_owners
    before = candidate_path.read_bytes()
    denied = _decide(client, "lesson-4", "endorsed")
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "governance_approval_missing"
    assert "gov-approval-default" not in denied.json()["error"]["message"]
    assert "Submit the candidate for Governance review first" in denied.json()["error"]["message"]
    assert candidate_path.read_bytes() == before
    # Explicit placeholder gov-approval-default is rejected as invalid authority.
    placeholder = _decide(client, "lesson-4", "endorsed", key="placeholder-key", facts_snapshot_ref="gov-approval-default")
    assert placeholder.status_code == 403 and placeholder.json()["error"]["code"] == "governance_approval_invalid"
    assert candidate_path.read_bytes() == before
    for candidate_id in ("other-persona", "other-tenant", "missing"):
        assert _decide(client, candidate_id, "rejected").status_code == 404
        assert candidate_path.read_bytes() == before
    for auth, status in [({}, 401), (headers(roles=["viewer"]), 403), (headers(persona_ids=["p2"]), 403),
                         ({**headers(), "X-Tenant-Id": "beta"}, 403)]:
        calls.clear()
        response = client.post(PATH + "/trade-lessons/lesson-1:decide",
                               headers={**auth, "Idempotency-Key": "denied"},
                               json={"reason": "Operator reviewed the evidence", "decision": "rejected"})
        assert response.status_code == status
        assert calls == []
    assert _decide(client, "lesson-1", "unsupported").status_code == 422
    accepted = _decide(client, "lesson-1", "reject")
    assert accepted.status_code == 202
    conflict = _decide(client, "lesson-1", "quarantine")
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    client.cookies.set("pantheon_session", headers()["Authorization"].removeprefix("Bearer "))
    response = client.post(PATH + "/trade-lessons/lesson-2:decide", headers={"Idempotency-Key": "cookie"},
                           json={"reason": "Operator reviewed the evidence", "decision": "quarantined"})
    assert response.status_code == 202, response.text


@pytest.mark.parametrize("bad", [{}, {"persona_id": "p2"}, {"tenant_id": "beta"},
                                  {"review_state": []}, {"receipt": None}])
def test_direct_success_requires_actual_scoped_receipt(lesson_owners, monkeypatch, bad):
    client, _, _, _ = lesson_owners
    original = trade_journal._http_call

    def call(url, data, *args, **kwargs):
        status, body = original(url, data, *args, **kwargs)
        if data is not None and url.endswith("/decide") and status == 200:
            return status, ({**body, **bad} if bad else {})
        return status, body

    monkeypatch.setattr(trade_journal, "_http_call", call)
    response = _decide(client, "lesson-1", "rejected")
    assert response.status_code == 503
    # The real mutation is durable; retry confirms it via the original idempotency response.
    monkeypatch.setattr(trade_journal, "_http_call", original)
    retry = _decide(client, "lesson-1", "rejected")
    assert retry.status_code == 202 and retry.json()["meta"]["idempotent_replay"] is True


@pytest.mark.parametrize("failure", ["unconfigured", "unreachable", "denied", "malformed", "wrong-tenant", "wrong-persona", "duplicate"])
def test_memory_read_failure_never_reuses_snapshot_state(lesson_owners, monkeypatch, failure):
    client, _, _, _ = lesson_owners
    original = trade_journal._http_call

    def read(url, *args, **kwargs):
        if not url.startswith("http://test-memory"):
            return original(url, *args, **kwargs)
        if failure == "unreachable":
            raise RuntimeError("owner down")
        if failure == "denied":
            return 403, {"detail": "denied"}
        if failure == "malformed":
            return 200, {"candidates": {}}
        status, body = original(url, *args, **kwargs)
        if failure == "wrong-tenant":
            body["candidates"][0]["tenant_id"] = "beta"
        elif failure == "wrong-persona":
            body["candidates"][0]["persona_id"] = "p2"
        elif failure == "duplicate":
            body["candidates"].append(body["candidates"][0])
        return status, body

    monkeypatch.setattr(trade_journal, "_http_call", read)
    if failure == "unconfigured":
        for key in ("PANTHEON_MEMORY_API_URL", "PANTHEON_MEMORY_SERVICE_URL", "MEMORY_URL"):
            monkeypatch.delenv(key, raising=False)
    candidates = _candidates(client)
    assert all(c["review_state"] == "unknown" and c["receipt"] is None
               and c["memory_review"]["status"] == "unavailable"
               and c["governance_review"]["status"] == "unknown" for c in candidates.values())


def test_sensitive_lesson_governance_submit_review_decide_and_bounded_readback(lesson_owners, monkeypatch, tmp_path):
    """Mounted BFF + Memory + Persona + real HTTP Governance server: submit, decide, zh-TW endorse, bounded reads."""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from services.governance import main as gov_main
    from services.governance.pg_store import JsonlGovernanceAuditStore

    client, calls, candidate_path, _ = lesson_owners
    issuer, audience = "bff-lesson-gov-test", "bff-lesson-gov-aud"
    for prefix in ("PANTHEON_BFF", "PANTHEON_RUNTIME", "PANTHEON_MEMORY", "PANTHEON_GOVERNANCE", "PERSONA"):
        monkeypatch.setenv(prefix + "_JWT_SECRET", SECRET)
        monkeypatch.setenv(prefix + "_JWT_ISSUER", issuer)
        monkeypatch.setenv(prefix + "_JWT_AUDIENCE", audience)
        monkeypatch.setenv(prefix + "_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "remote")
    monkeypatch.setattr(gov_main, "store", gov_main.ApprovalDecisionStore(str(tmp_path / "gov_decisions.json")))
    monkeypatch.setattr(gov_main, "audit_store", JsonlGovernanceAuditStore(str(tmp_path / "gov_audit.jsonl")))
    gov_client = TestClient(gov_main.app)
    gov_calls: list[tuple[str, str]] = []

    class GovBridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def _handle(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length else None
            gov_calls.append((self.command, self.path))
            resp = gov_client.request(self.command, self.path, content=body, headers=dict(self.headers.items()))
            self.send_response(resp.status_code)
            self.send_header("Content-Type", resp.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(resp.content)))
            self.end_headers()
            self.wfile.write(resp.content)

        do_GET = _handle
        do_POST = _handle

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    httpd = ThreadingHTTPServer(("127.0.0.1", port), GovBridgeHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    gov_url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", gov_url)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", gov_url)
    monkeypatch.delenv("PANTHEON_GOVERNANCE_API_URL", raising=False)
    monkeypatch.delenv("PANTHEON_GOVERNANCE_SERVICE_URL", raising=False)
    # Allow real HTTP to the local Governance server (e.g. /api/governance/authz/check) alongside in-process Memory/Persona.
    prev_urlopen = trade_journal.urllib_request.urlopen
    real_opener = trade_journal.urllib_request.build_opener()
    monkeypatch.setattr(
        trade_journal.urllib_request,
        "urlopen",
        lambda req, timeout=5: real_opener.open(req, timeout=timeout)
        if str(getattr(req, "full_url", req)).startswith(gov_url)
        else prev_urlopen(req, timeout=timeout),
    )

    def auth(sub="test-operator", roles=("operator",), tenant="alpha", key=None):
        h = headers(tenant=tenant, sub=sub, roles=list(roles), iss=issuer, aud=audience)
        if key:
            h["Idempotency-Key"] = key
        return h

    try:
        # 1. Submit sensitive lesson-4 creates 1 pending Governance decision.
        sub = client.post(
            PATH + "/trade-lessons/lesson-4:submit-review",
            headers=auth(key="sub-4"),
            json={"reason": "請審核部位配置調整。"},
        )
        assert sub.status_code == 202, sub.text
        dec_id = sub.json()["data"]["governance_decision_id"]
        assert dec_id and sub.json()["data"]["review_state"] == "pending_review"
        assert sub.json()["data"]["governance_decision"]["status"] == "pending"

        # 2. Bounded reflections readback: exactly 1 Memory read + 1 exact-target Governance read for the page.
        calls.clear()
        gov_calls.clear()
        page_rows = {
            c["id"]: c
            for c in client.get(PATH + "/trade-reflections", headers=auth()).json()["data"][0]["lesson_candidates"]
        }
        assert sum(url.startswith("http://test-memory") for _, url, _ in calls) == 1
        gov_gets = [p for m, p in gov_calls if m == "GET" and p.startswith("/api/governance/approvals")]
        assert len(gov_gets) == 1
        from urllib.parse import parse_qs, urlsplit
        q = parse_qs(urlsplit(gov_gets[0]).query)
        assert q["target_type"] == ["trade_lesson_candidate"]
        assert q["persona_id"] == ["p1"]
        assert q["target_id"] == ["lesson-4"]
        assert q["target_version"] == ["v1"]
        assert q["target_ref"] == ["lesson-4@v1"]
        assert q["limit"] == [str(trade_journal._GOVERNANCE_APPROVALS_MAX_ROWS)]
        assert page_rows["lesson-4"]["governance_review"]["status"] == "pending"
        assert page_rows["lesson-4"]["governance_review"]["decision_id"] == dec_id
        assert page_rows["lesson-1"]["governance_review"]["status"] == "not_required"

        # 3. Reviewer approves in Governance; operator endorses in zh-TW without English magic words.
        decided = gov_client.post(
            f"/api/governance/approvals/{dec_id}/decide",
            headers=auth(sub="reviewer-1", roles=("governance_reviewer",), key="gov-decide-4"),
            json={
                "expected_version": 1,
                "actor_role": "governance_reviewer",
                "actor_id": "reviewer-1",
                "outcome": "approved",
                "rationale": "同意紙上測試。",
            },
        )
        assert decided.status_code == 200, decided.text

        endorsed = client.post(
            PATH + "/trade-lessons/lesson-4:decide",
            headers=auth(key="endorse-4"),
            json={"reason": "已確認核准紀錄，同意於模擬盤採納。", "decision": "endorsed"},
        )
        assert endorsed.status_code == 202, endorsed.text
        assert endorsed.json()["data"]["review_state"] == "endorsed"
        assert endorsed.json()["data"]["receipt"]["audit_receipt_id"] == dec_id
        assert endorsed.json()["data"]["governance_decision"]["status"] == "approved"
        # Clean paper sibling remains untouched and unaffected.
        after = {
            c["id"]: c
            for c in client.get(PATH + "/trade-reflections", headers=auth()).json()["data"][0]["lesson_candidates"]
        }
        assert after["lesson-4"]["review_state"] == "endorsed"
        assert after["lesson-4"]["governance_review"]["status"] == "approved"
        assert after["lesson-1"]["review_state"] == "proposed"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_governance_approvals_readback_bounded_scale_overflow_and_unrelated_malformed(lesson_owners, monkeypatch, tmp_path):
    """P2 + DEC03_PR8389 counterexample regression: exact owner scoping, byte/row overflow without false not_requested, malformed unrelated row isolation."""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit
    from services.governance import main as gov_main
    from services.governance.pg_store import JsonlGovernanceAuditStore

    client, _calls, _candidate_path, _ = lesson_owners
    issuer, audience = "bff-bound-test", "bff-bound-aud"
    for prefix in ("PANTHEON_BFF", "PANTHEON_RUNTIME", "PANTHEON_MEMORY", "PANTHEON_GOVERNANCE", "PERSONA"):
        monkeypatch.setenv(prefix + "_JWT_SECRET", SECRET)
        monkeypatch.setenv(prefix + "_JWT_ISSUER", issuer)
        monkeypatch.setenv(prefix + "_JWT_AUDIENCE", audience)
        monkeypatch.setenv(prefix + "_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")

    # Populate Governance store with 600 unrelated same-tenant trade_lesson_candidate history rows + 1 exact page candidate decision.
    gov_store = gov_main.ApprovalDecisionStore(str(tmp_path / "gov_scale.json"))
    for idx in range(600):
        d = gov_main.ApprovalDecision.create_proposed(
            decision_id=f"apv-unrelated-{idx:04d}",
            target_type="trade_lesson_candidate",
            target_id=f"unrelated-cand-{idx:04d}",
            target_version="v1",
            risk_level="medium",
            persona_id="p1",
            tenant_id="alpha",
            owner_user_id="test-operator",
            expires_at="2099-01-01T00:00:00Z",
        )
        d.version = 1
        d.event_id = f"evt-unrelated-{idx:04d}"
        gov_store.put(d)
    exact = gov_main.ApprovalDecision.create_proposed(
        decision_id="apv-exact-lesson-4",
        target_type="trade_lesson_candidate",
        target_id="lesson-4",
        target_version="v1",
        risk_level="medium",
        persona_id="p1",
        tenant_id="alpha",
        owner_user_id="test-operator",
        expires_at="2099-01-01T00:00:00Z",
    )
    exact.version = 1
    exact.event_id = "evt-exact-lesson-4"
    gov_store.put(exact)
    monkeypatch.setattr(gov_main, "store", gov_store)
    monkeypatch.setattr(gov_main, "audit_store", JsonlGovernanceAuditStore(str(tmp_path / "gov_scale_audit.jsonl")))
    gov_client = TestClient(gov_main.app)

    mode = {"kind": "real_gov", "bytes_sent": 0, "last_query": {}}

    class ScaleGovHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_GET(self):
            mode["last_query"] = parse_qs(urlsplit(self.path).query)
            if mode["kind"] == "real_gov":
                resp = gov_client.get(self.path, headers=dict(self.headers.items()))
                mode["bytes_sent"] = len(resp.content)
                self.send_response(resp.status_code)
                self.send_header("Content-Type", resp.headers.get("content-type", "application/json"))
                for h in ("X-Pantheon-Approvals-Truncated", "X-Pantheon-Approvals-Limit"):
                    if h in resp.headers:
                        self.send_header(h, resp.headers[h])
                self.send_header("Content-Length", str(len(resp.content)))
                self.end_headers()
                self.wfile.write(resp.content)
                return
            exact_dict = exact.to_dict()
            if mode["kind"] == "malformed_unrelated":
                bad_unrelated = {
                    "decision_id": "",  # malformed ApprovalEvidence
                    "tenant_id": "alpha",
                    "target_type": "trade_lesson_candidate",
                    "target_id": "other-unrelated-cand",
                    "target_version": "v1",
                    "version": "not-an-int",
                }
                payload = json.dumps([exact_dict, bad_unrelated]).encode("utf-8")
                extra_headers = {}
            elif mode["kind"] == "byte_overflow":
                # 5,000 unrelated rows (~4+ MB) like the reviewer reproduction.
                big = [{**exact_dict, "decision_id": f"apv-big-{i}", "target_id": f"other-{i}", "rationale": "x" * 600} for i in range(5000)]
                payload = json.dumps(big).encode("utf-8")
                extra_headers = {}
            elif mode["kind"] == "truncated_header":
                payload = json.dumps([]).encode("utf-8")
                extra_headers = {"X-Pantheon-Approvals-Truncated": "true", "X-Pantheon-Approvals-Limit": "256"}
            elif mode["kind"] == "row_overflow":
                many = [
                    {
                        "tenant_id": "alpha",
                        "target_type": "trade_lesson_candidate",
                        "target_id": f"other-{i}",
                        "target_version": "v1",
                    }
                    for i in range(270)
                ]
                payload = json.dumps(many).encode("utf-8")
                extra_headers = {}
            elif mode["kind"] == "cross_tenant":
                payload = json.dumps([{**exact_dict, "tenant_id": "beta"}]).encode("utf-8")
                extra_headers = {}
            else:
                payload = b"[]"
                extra_headers = {}
            mode["bytes_sent"] = len(payload)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    httpd = ThreadingHTTPServer(("127.0.0.1", port), ScaleGovHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    gov_url = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", gov_url)
    auth = headers(tenant="alpha", sub="test-operator", roles=["operator"], iss=issuer, aud=audience)

    try:
        # 1. Real Governance with 600 unrelated same-tenant rows: owner returns ONLY 1 row (~<2KB), not 601 rows.
        mode["kind"] = "real_gov"
        rows = {c["id"]: c for c in client.get(PATH + "/trade-reflections", headers=auth).json()["data"][0]["lesson_candidates"]}
        assert rows["lesson-4"]["governance_review"]["status"] == "pending"
        assert rows["lesson-4"]["governance_review"]["decision_id"] == "apv-exact-lesson-4"
        assert mode["bytes_sent"] < 4096
        assert mode["last_query"]["target_id"] == ["lesson-4"]
        assert mode["last_query"]["target_ref"] == ["lesson-4@v1"]

        # 2. Counterexample case 4: single malformed unrelated same-tenant row must NOT poison valid page candidate.
        mode["kind"] = "malformed_unrelated"
        rows = {c["id"]: c for c in client.get(PATH + "/trade-reflections", headers=auth).json()["data"][0]["lesson_candidates"]}
        assert rows["lesson-4"]["governance_review"]["status"] == "pending"
        assert rows["lesson-4"]["governance_review"]["decision_id"] == "apv-exact-lesson-4"

        # 3. Byte overflow (5000 rows / >4MB): fails closed as unavailable, NEVER false not_requested.
        mode["kind"] = "byte_overflow"
        rows = {c["id"]: c for c in client.get(PATH + "/trade-reflections", headers=auth).json()["data"][0]["lesson_candidates"]}
        assert rows["lesson-4"]["governance_review"]["status"] == "unavailable"
        assert rows["lesson-4"]["governance_review"]["reason"] == "governance_approvals_response_too_large"

        # 4. Owner truncation header: fails closed as unavailable, NEVER false not_requested.
        mode["kind"] = "truncated_header"
        rows = {c["id"]: c for c in client.get(PATH + "/trade-reflections", headers=auth).json()["data"][0]["lesson_candidates"]}
        assert rows["lesson-4"]["governance_review"]["status"] == "unavailable"
        assert rows["lesson-4"]["governance_review"]["reason"] == "governance_approvals_row_limit_exceeded"

        # 5. Unfiltered row overflow (>256 rows under byte cap): fails closed as unavailable, NEVER false not_requested.
        mode["kind"] = "row_overflow"
        rows = {c["id"]: c for c in client.get(PATH + "/trade-reflections", headers=auth).json()["data"][0]["lesson_candidates"]}
        assert rows["lesson-4"]["governance_review"]["status"] == "unavailable"
        assert rows["lesson-4"]["governance_review"]["reason"] == "governance_approvals_row_limit_exceeded"

        # 6. Cross-tenant row still fails closed with invalid_governance_approval_scope.
        mode["kind"] = "cross_tenant"
        rows = {c["id"]: c for c in client.get(PATH + "/trade-reflections", headers=auth).json()["data"][0]["lesson_candidates"]}
        assert rows["lesson-4"]["governance_review"]["status"] == "unavailable"
        assert rows["lesson-4"]["governance_review"]["reason"] == "invalid_governance_approval_scope"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def owners(monkeypatch, tmp_path):
    for prefix in ("PANTHEON_BFF", "PANTHEON_RUNTIME", "PANTHEON_TELEMETRY", "PERSONA"):
        monkeypatch.setenv(prefix + "_JWT_SECRET", SECRET)
        monkeypatch.setenv(prefix + "_JWT_ISSUER", "")
        monkeypatch.setenv(prefix + "_JWT_AUDIENCE", "")
        monkeypatch.setenv(prefix + "_AUTH_MODE", "strict")
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.setenv("PANTHEON_BFF_DATA_DIR", str(tmp_path / "bff"))
    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", "http://test-telemetry")
    monkeypatch.setenv("PERSONA_URL", "http://test-persona")
    # Poison retired paths: no read may consult them, even if configured.
    poison = tmp_path / "unscoped.json"
    poison.write_text(json.dumps([{"persona_id": "p1", "account_id": "do-not-read"}]))
    for kind in ("EPISODES", "REFLECTIONS", "PATTERNS"):
        monkeypatch.setenv(f"PANTHEON_BFF_TRADE_{kind}_STORE", str(poison))
    store = TradeEpisodeProjectionStore(projections_path=tmp_path / "episodes.json", events_path=tmp_path / "events.json")
    for i, tenant in enumerate(("alpha", "alpha", "beta")):
        store.project_event({
            "event_id": f"event-{i}", "event_type": "trade_episode.opened", "schema_version": "1.0",
            "trade_episode_id": f"e{i}", "persona_id": "p1", "tenant_id": tenant,
            "environment": "paper", "occurred_at": f"2026-10-05T00:00:0{i}Z", "sequence_number": 1,
            "payload": {"instrument_id": "SPY", "requested_quantity": 4, "invalidation_conditions": ["halt"], "fees": 0},
        })
    reflection = {
        "reflection_id": "r1", "persona_id": "p1", "trade_episode_id": "e0", "trigger": "manual_retry",
        "environment": "paper", "review_state": "proposed", "version": "1.0.0", "mistakes": [],
        "counterfactuals": [{"alternative_action": "wait", "estimated_impact": "unknown", "assumptions": "same facts"}],
        "lesson_candidates": [{"lesson_candidate_id": "lesson-1", "proposed_change": "review sizing"}],
    }
    persona = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    persona.create(CreatePersonaRequest(actor_id="fixture", persona_id="p1", name="Fixture", mandate="Test only", tenant_id="alpha", metadata={
        "trade_reflections": [reflection, {**reflection, "reflection_id": "pattern-1", "trigger": "scheduled_pattern"}],
    }))
    persona_client = TestClient(create_app(persona))
    from services.telemetry import main as telemetry
    monkeypatch.setattr(telemetry, "_get_service", lambda: SimpleNamespace(
        list_trade_episode_projections=store.list, get_trade_episode_projection=store.get,
    ))
    telemetry_client = telemetry.app.test_client()
    calls = []

    def transport(req, timeout=5):
        calls.append((req.full_url, dict(req.header_items())))
        assert req.get_method() == "GET", "reads must never trigger commands or provider work"
        if req.full_url.startswith("http://test-telemetry"):
            response = telemetry_client.get(req.full_url.removeprefix("http://test-telemetry"), headers=dict(req.header_items()))
            status, content = response.status_code, response.data
        else:
            assert req.full_url.startswith("http://test-persona")
            response = persona_client.get(req.full_url.removeprefix("http://test-persona"), headers=dict(req.header_items()))
            status, content = response.status_code, response.content
        if status >= 400:
            raise HTTPError(req.full_url, status, "test owner rejection", {}, io.BytesIO(content))
        result = io.BytesIO(content)
        result.status = status
        return result

    monkeypatch.setattr(trade_journal.urllib_request, "urlopen", transport)
    from services.control_plane.bff import main
    return TestClient(main.app), calls


def test_context_reader_uses_same_real_tenant_owner(owners):
    _, calls = owners
    auth = headers()["Authorization"]
    assert trade_journal.read_context_episode("e0", auth, "alpha")["tenant_id"] == "alpha"
    assert trade_journal.read_context_episode("e0", headers("beta")["Authorization"], "beta") is None
    calls.clear()
    with pytest.raises(trade_journal.ActionUnavailableError):
        trade_journal.read_context_episode("e0", auth, "beta")
    assert calls == []


def test_context_reader_missing_owner_distinguishes_optional_governance_and_focused_trade(owners, monkeypatch):
    monkeypatch.delenv("PANTHEON_TELEMETRY_API_URL")
    auth = headers()["Authorization"]
    assert trade_journal.read_context_episode("governance-id", auth, "alpha") is None
    with pytest.raises(RuntimeError, match="not configured"):
        trade_journal.read_context_episode("e0", auth, "alpha", required=True)


@pytest.mark.parametrize("status,body", [(200, {"tenant_id": "beta", "trade_episode_id": "e0"}),
                                        (200, {"tenant_id": "alpha", "trade_episode_id": "other"}),
                                        (403, {}), (503, {})])
def test_context_reader_never_falls_back_on_wrong_scope_or_owner_failure(owners, monkeypatch, status, body):
    monkeypatch.setattr(trade_journal, "_http_call", lambda *a, **kw: (status, body))
    with pytest.raises((RuntimeError, trade_journal.ActionUnavailableError)):
        trade_journal.read_context_episode("e0", headers()["Authorization"], "alpha")


def test_actual_telemetry_scope_pagination_and_dto(owners):
    client, calls = owners
    response = client.get(PATH + "/trade-journal?limit=1&environment=paper", headers=headers())
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["meta"]["count"] == 2
    assert first["data"][0]["trade_episode_id"] == "e1"
    assert first["data"][0]["requested_qty"] == 4
    assert first["data"][0]["invalidation_conditions"] == "halt"
    assert first["data"][0]["rejects"] == 0
    assert first["data"][0]["coverage"]["telemetry"]["state"] == "complete"
    cursor = first["page_info"]["next_cursor"]
    assert isinstance(cursor, str)
    second = client.get(PATH + "/trade-journal", params={"cursor": cursor, "limit": 1}, headers=headers()).json()
    assert second["data"][0]["trade_episode_id"] == "e0"
    assert second["page_info"]["next_cursor"] is None
    beta = client.get(PATH + "/trade-journal", headers=headers("beta")).json()
    assert [row["trade_episode_id"] for row in beta["data"]] == ["e2"]
    assert client.get(PATH + "/trade-journal/e0", headers=headers("beta")).status_code == 404
    assert client.get(PATH + "/trade-journal/e0?environment=live", headers=headers()).status_code == 404
    detail = client.get(PATH + "/trade-journal/e0", headers=headers())
    assert detail.status_code == 200
    assert detail.json()["data"]["filled_qty"] == 0
    assert all("Authorization" in sent and sent.get("X-tenant-id") in ("alpha", "beta") for _, sent in calls)


@pytest.mark.parametrize("route", ["trade-journal", "trade-journal/e0", "trade-reflections", "trade-patterns"])
def test_auth_tenant_and_persona_guards_run_before_read(owners, route):
    client, calls = owners
    for auth, expected in [({}, 401), (headers(None), 403), (headers(persona_ids=["other"]), 403),
                           (headers(persona_ids=[]), 403), (headers(persona_ids="p1"), 403),
                           ({**headers("beta"), "X-Tenant-Id": "alpha"}, 403)]:
        calls.clear()
        response = client.get(PATH + "/" + route, headers=auth)
        assert response.status_code == expected, response.text
        assert calls == []


def test_saved_reflections_and_patterns_use_existing_tenant_owner(owners):
    client, _ = owners
    for route in ("trade-reflections", "trade-patterns"):
        assert client.get(PATH + "/" + route, headers=headers("beta")).status_code == 403
    refs = client.get(PATH + "/trade-reflections?limit=1", headers=headers()).json()
    assert refs["data"][0]["lesson_candidates"][0]["id"] == "lesson-1"
    assert refs["data"][0]["counterfactuals"][0]["action"] == "wait"
    assert refs["data"][0]["prompt_version"] == "1.0.0"
    assert refs["page_info"]["next_cursor"] == 1
    patterns = client.get(PATH + "/trade-patterns", headers=headers()).json()
    assert [row["reflection_id"] for row in patterns["data"]] == ["pattern-1"]
    empty = client.get(PATH + "/trade-patterns?environment=live", headers=headers()).json()
    assert empty["data"] == [] and empty["meta"]["coverage_state"] == "empty"
    client.cookies.set("pantheon_session", headers()["Authorization"].removeprefix("Bearer "))
    assert client.get(PATH + "/trade-journal").status_code == 200


def test_no_fallback_on_missing_or_malformed_owner(owners, monkeypatch):
    client, _ = owners
    monkeypatch.delenv("PANTHEON_TELEMETRY_API_URL")
    assert client.get(PATH + "/trade-journal", headers=headers()).status_code == 503
    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", "http://test-telemetry")
    for body in ([], {}, {"projections": [{"persona_id": "p1", "tenant_id": "beta", "account_id": "secret"}], "count": 1},
                 {"projections": [], "count": 0, "next_cursor": 7}):
        monkeypatch.setattr(trade_journal, "_http_call", lambda *a, **kw: (200, body))
        response = client.get(PATH + "/trade-journal", headers=headers())
        assert response.status_code == 503
        assert "secret" not in response.text
    monkeypatch.setattr(trade_journal, "_http_call", lambda *a, **kw: (200, {"data": [], "meta": {"tenant_id": "beta"}}))
    assert client.get(PATH + "/trade-reflections", headers=headers()).status_code == 503


@pytest.mark.parametrize("bad", [{"mistakes": None}, {"mistakes": {}}, {"counterfactuals": None},
                                  {"counterfactuals": ["bad"]}, {"lesson_candidates": [None]}])
def test_malformed_nested_reflection_is_dependency_error(owners, monkeypatch, bad):
    client, _ = owners
    artifact = {"persona_id": "p1", "reflection_id": "r1", "trigger": "scheduled_pattern",
                "mistakes": [], "counterfactuals": [], "lesson_candidates": [], **bad}
    monkeypatch.setattr(trade_journal, "_http_call", lambda *a, **kw: (200, {
        "data": [artifact], "meta": {"tenant_id": "alpha"},
    }))
    for route in ("trade-reflections", "trade-patterns"):
        assert client.get(PATH + "/" + route, headers=headers()).status_code == 503


@pytest.mark.parametrize("bad", [{"coverage": "bad"}, {"invalidation_conditions": [1]}])
def test_malformed_nested_episode_is_dependency_error(owners, monkeypatch, bad):
    client, _ = owners
    row = {"persona_id": "p1", "tenant_id": "alpha", "trade_episode_id": "e0", **bad}
    monkeypatch.setattr(trade_journal, "_http_call", lambda *a, **kw: (200, {
        "projections": [row], "count": 1,
    }))
    assert client.get(PATH + "/trade-journal", headers=headers()).status_code == 503
    monkeypatch.setattr(trade_journal, "_http_call", lambda *a, **kw: (200, row))
    assert client.get(PATH + "/trade-journal/e0", headers=headers()).status_code == 503


def test_pattern_review_producer_end_to_end_reads_through_mounted_bff(monkeypatch, tmp_path):
    """Real producer entry -> mounted Persona owner -> real telemetry projection -> default BFF route."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "persona-evaluator-agent"))
    import persona_evaluator_agent as agent
    from services.persona.trade_pattern_review import telemetry_episode_lister
    from services.telemetry import main as telemetry

    for prefix in ("PANTHEON_BFF", "PANTHEON_RUNTIME", "PANTHEON_TELEMETRY", "PERSONA"):
        monkeypatch.setenv(prefix + "_JWT_SECRET", SECRET)
        monkeypatch.setenv(prefix + "_JWT_ISSUER", "")
        monkeypatch.setenv(prefix + "_JWT_AUDIENCE", "")
        monkeypatch.setenv(prefix + "_AUTH_MODE", "strict")
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.setenv("PANTHEON_BFF_DATA_DIR", str(tmp_path / "bff"))
    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", "http://test-telemetry")
    monkeypatch.setenv("PERSONA_URL", "http://test-persona")
    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "persona-svc-token")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "telemetry-svc-token")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TENANTS", "alpha")

    store = TradeEpisodeProjectionStore(projections_path=tmp_path / "episodes.json", events_path=tmp_path / "events.json")
    sequence = 0
    for episode, persona_id, tenant in (("e0", "p1", "alpha"), ("e1", "p1", "alpha"), ("e2", "p1", "beta"), ("e3", "p2", "alpha")):
        for event_type in ("opened", "closed"):
            sequence += 1
            store.project_event({
                "event_id": f"event-{sequence}", "event_type": f"trade_episode.{event_type}", "schema_version": "1.0",
                "trade_episode_id": episode, "persona_id": persona_id, "tenant_id": tenant, "environment": "paper",
                "occurred_at": f"2026-10-05T00:00:{sequence:02d}Z", "sequence_number": sequence,
                "payload": {"instrument_id": "SPY", "requested_quantity": 4} if event_type == "opened" else {"realized_pnl": 5.0},
            })
    monkeypatch.setattr(telemetry, "_get_service", lambda: SimpleNamespace(
        list_trade_episode_projections=store.list, get_trade_episode_projection=store.get,
    ))
    telemetry_client = telemetry.app.test_client()

    class Provider:
        name, model, calls = "stand-in", "stand-in-v1", 0

        def reflect(self, *, facts, trigger):
            Provider.calls += 1
            assert trigger == "scheduled_pattern" and [e["trade_episode_id"] for e in facts["episodes"]] == ["e0", "e1"]
            return {"expected_vs_actual": {}, "attribution": "process", "mistakes": ["late exits"], "counterfactuals": [], "lesson_candidates": []}

    def telemetry_transport(req, timeout=10):
        response = telemetry_client.get(req.full_url.removeprefix("http://test-telemetry"), headers=dict(req.header_items()))
        assert response.status_code == 200, response.data
        return io.BytesIO(response.data)

    persona = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    for persona_id in ("p1", "p2"):
        persona.create(CreatePersonaRequest(actor_id="fixture", persona_id=persona_id, name=persona_id, mandate="Test only", tenant_id="alpha"))
    persona_client = TestClient(create_app(
        persona, reflection_provider=Provider(),
        pattern_episode_lister=telemetry_episode_lister("http://test-telemetry", "telemetry-svc-token", telemetry_transport),
    ))

    def producer_fetch(url, data=None, headers=None, timeout=20):
        path = url.removeprefix("http://test-persona")
        response = persona_client.post(path, json=data, headers=headers) if data is not None else persona_client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    def run():
        return agent.pattern_review_once(persona_url="http://test-persona", token="persona-svc-token", tenant="alpha", fetch=producer_fetch)

    def bff_transport(req, timeout=5):
        response = persona_client.get(req.full_url.removeprefix("http://test-persona"), headers=dict(req.header_items()))
        if response.status_code >= 400:
            raise HTTPError(req.full_url, response.status_code, "test owner rejection", {}, io.BytesIO(response.content))
        result = io.BytesIO(response.content)
        result.status = response.status_code
        return result

    monkeypatch.setattr(trade_journal.urllib_request, "urlopen", bff_transport)
    from services.control_plane.bff import main
    bff = TestClient(main.app)
    assert bff.get(PATH + "/trade-patterns", headers=headers()).json()["meta"]["coverage_state"] == "empty"

    first = run()
    assert first == {"status": "ok", "reviewed": 1, "unchanged": 0, "no_op": 1, "failed": 0}  # p2 has one closed episode only
    second = run()
    assert second == {"status": "ok", "reviewed": 0, "unchanged": 1, "no_op": 1, "failed": 0}
    assert Provider.calls == 1

    patterns = bff.get(PATH + "/trade-patterns", headers=headers())
    assert patterns.status_code == 200, patterns.text
    body = patterns.json()
    assert body["meta"]["coverage_state"] == "complete"
    assert [row["trigger"] for row in body["data"]] == ["scheduled_pattern"]
    assert body["data"][0]["mistakes"] == ["late exits"]
    assert bff.get(PATH + "/trade-patterns", headers=headers("beta")).status_code == 403
