"""Read-only change probe controls; financial terms are local fixtures."""
import importlib.machinery
import importlib.util
import io
import json
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from acceptance.test_paper_risk_policy_binding import evidence, NOW

path = Path(__file__).parent / "probes/persona-risk-profile-change"
loader = importlib.machinery.SourceFileLoader("persona_risk_change_probe", str(path))
spec = importlib.util.spec_from_loader(loader.name, loader)
probe = importlib.util.module_from_spec(spec)
loader.exec_module(probe)


def fixture(pending=False):
    payload = evidence()
    persona = payload["/bff/personas/fixture-persona"]["data"]
    persona.update(legacyPaperCapitalPoolId="fixture-pool", risk="high" if pending else "low",
                   riskPolicyChange={"requestedRisk": "high" if pending else "low", "effectiveRisk": "low",
                                     "status": "pending_approval" if pending else "effective",
                                     "policyVersion": "fixture-v1", "approvalId": "fixture-owner-approval"})
    pool = payload["/bff/capital-pools/fixture-pool"]["data"]
    pool.update(single_runtime_enforced=True)
    pool["metadata"].update(execution_context="paper", requested_risk_profile=persona["risk"],
                            risk_profile_change={"requested_profile": persona["risk"], "request_id": "fixture-key",
                                                 "requested_by": "fixture-operator", "revision": 1})
    return payload


def check(payload, **kwargs):
    return probe.run(lambda path: payload[path], ("fixture-persona",), now=NOW,
                     owner_read=lambda *args: {"allow_new_or_increased_risk": False, "allow_risk_reducing_actions": True},
                     **kwargs)


def test_effective_and_pending_both_prove_truthful_requested_vs_effective():
    for pending in (False, True):
        result = check(fixture(pending))
        assert result["passed"], result


def test_pending_null_is_truthful_only_without_a_verified_mapping():
    payload = fixture(True)
    payload["/api/v1/approval-decisions"]["data"] = []
    payload["/bff/personas/fixture-persona"]["data"]["riskPolicyChange"].update(
        effectiveRisk=None, approvalId=None, policyVersion=None,
    )
    assert check(payload)["passed"]


def test_stale_persona_only_edit_and_unverified_effective_fail():
    payload = fixture()
    payload["/bff/capital-pools/fixture-pool"]["data"]["metadata"]["requested_risk_profile"] = "high"
    assert not check(payload)["passed"]
    payload = fixture()
    payload["/api/v1/approval-decisions"]["data"][0]["decision"] = "rejected"
    assert not check(payload)["passed"]


def test_refetch_must_agree_and_probe_requires_explicit_personas(monkeypatch):
    payload = fixture()
    called = 0
    def fetch(path):
        nonlocal called
        body = deepcopy(payload[path])
        if path == "/bff/personas/fixture-persona":
            called += 1
            if called == 2:
                body["data"]["riskPolicyChange"]["requestedRisk"] = "high"
        return body
    report = probe.run(fetch, ("fixture-persona",), now=NOW, owner_read=lambda *args: {})
    assert not report["passed"]
    monkeypatch.delenv("ACCEPTANCE_EXPECTED_PERSONA_IDS", raising=False)
    assert probe.main() == 77


def test_explicit_persona_without_viewer_credentials_skips(monkeypatch):
    monkeypatch.setenv("ACCEPTANCE_EXPECTED_PERSONA_IDS", "fixture-persona")
    for name in probe.transport.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    assert probe.main() == 77


@pytest.mark.parametrize("target,field,value,expected_error", [
    ("persona", "capitalMode", "live", "persona_scope_invalid"),
    ("persona", "persona_purpose", "advisory_assistant", "persona_scope_invalid"),
    ("pool_meta", "execution_context", "live", "persisted_pool_scope_invalid"),
])
def test_live_and_advisory_accounts_fail_scope_check(target, field, value, expected_error):
    payload = fixture()
    if target == "persona":
        payload["/bff/personas/fixture-persona"]["data"][field] = value
    else:
        payload["/bff/capital-pools/fixture-pool"]["data"]["metadata"][field] = value
    report = check(payload)
    assert not report["passed"]
    assert report["personas"]["fixture-persona"]["failed"] == [expected_error]


def test_unverified_intent_policy_ref_and_pending_guard_fail_closed():
    # Missing request_id fails intent persistence check.
    payload = fixture()
    payload["/bff/capital-pools/fixture-pool"]["data"]["metadata"]["risk_profile_change"]["request_id"] = ""
    assert check(payload)["personas"]["fixture-persona"]["failed"] == ["latest_intent_not_persisted"]

    # Referenced policy without owner readback fails closed.
    payload = fixture()
    payload["/bff/capital-pools/fixture-pool"]["data"]["risk_policy_ref"] = "ref-policy-1"
    assert check(payload)["personas"]["fixture-persona"]["failed"] == ["referenced_policy_owner_readback_unavailable"]

    # Referenced policy with mismatched policy id fails closed.
    assert check(
        payload,
        pool_policy_reader=lambda pool: {
            "data": {
                "capital_pool_id": pool["pool_id"],
                "tenant_id": pool["tenant_id"],
                "policy": {"risk_policy_id": "different-policy-id"},
            }
        },
    )["personas"]["fixture-persona"]["failed"] == ["referenced_policy_identity_invalid"]

    # Mismatched approvalId or policyVersion fails effective verification.
    for field, value in (("approvalId", "other-approval"), ("policyVersion", "other-v2")):
        payload = fixture()
        payload["/bff/personas/fixture-persona"]["data"]["riskPolicyChange"][field] = value
        assert check(payload)["personas"]["fixture-persona"]["failed"] == ["effective_tier_or_approval_not_verified"]

    # Pending request fails if owner guard allows new or increased risk.
    payload = fixture(pending=True)
    report = probe.run(
        lambda path: payload[path],
        ("fixture-persona",),
        now=NOW,
        owner_read=lambda *args: {"allow_new_or_increased_risk": True, "allow_risk_reducing_actions": True},
    )
    assert report["personas"]["fixture-persona"]["failed"] == ["pending_request_does_not_hold_risk_increase"]


def test_probe_main_is_read_only_and_skips_without_requests_when_unset(monkeypatch):
    calls = []
    payload = fixture()
    payload["/api/v1/approval-decisions"]["data"][0]["expires_at"] = "2099-12-31T00:00:00Z"

    def fake_urlopen(req, timeout=None):
        path = urlsplit(req.full_url).path
        calls.append((req.get_method(), path))
        if path == "/bff/auth/dev-login":
            return io.BytesIO(json.dumps({"access_token": "offline-token"}).encode())
        return io.BytesIO(json.dumps(payload[path]).encode())

    monkeypatch.setattr(probe.transport.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "https://bff.invalid")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")
    monkeypatch.setenv("ACCEPTANCE_FE_URL", "https://fe.invalid")

    monkeypatch.setenv("ACCEPTANCE_EXPECTED_PERSONA_IDS", "   ")
    assert probe.main() == 77
    assert calls == []

    monkeypatch.setenv("ACCEPTANCE_EXPECTED_PERSONA_IDS", "fixture-persona")
    assert probe.main() == 0
    assert calls
    for method, path in calls:
        assert method == "GET" or (method == "POST" and path == "/bff/auth/dev-login"), (method, path)
