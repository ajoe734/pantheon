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


def test_profile_verification_boundary_and_replay_cli_controls(tmp_path):
    import subprocess
    import sys

    # Hosted run carries hosted_live boundary without leaking persona/pool/approval IDs
    hosted_ok = check(fixture(False))
    assert hosted_ok["passed"] is True
    vb_ok = hosted_ok["verification_boundary"]
    assert vb_ok["evidence_mode"] == "hosted_live"
    assert vb_ok["hosted_acceptance_claim"] is True
    assert vb_ok["operational_monitoring"]["operator_isolated_input_required"] is True
    assert "fixture-persona" not in json.dumps(vb_ok)
    assert "fixture-pool" not in json.dumps(vb_ok)
    assert "fixture-owner-approval" not in json.dumps(vb_ok)

    hosted_bad = fixture(False)
    hosted_bad["/api/v1/approval-decisions"]["data"][0]["decision"] = "rejected"
    bad_report = check(hosted_bad)
    assert bad_report["passed"] is False
    assert bad_report["verification_boundary"]["hosted_acceptance_claim"] is False
    assert bad_report["verification_boundary"]["blocking"] is True

    def cli(bundle_path):
        return subprocess.run(
            [sys.executable, "-I", str(path), "--replay", str(bundle_path)],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=15,
        )

    # Missing file -> exit 1
    res_missing = cli(tmp_path / "missing.json")
    out_missing = json.loads(res_missing.stdout)
    assert res_missing.returncode == 1 and out_missing["passed"] is False
    assert out_missing["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_missing["verification_boundary"]["hosted_acceptance_claim"] is False

    # Missing/blank expected_persona_ids -> exit 77, zero fetches, skipped
    for raw_ids in (None, "", "   ", []):
        p = tmp_path / "skip_ids.json"
        p.write_text(json.dumps({
            "input_source": "isolated_empty_ids_replay",
            "now": NOW.isoformat(),
            "expected_persona_ids": raw_ids,
            "responses": {},
        }), encoding="utf-8")
        res_skip = cli(p)
        out_skip = json.loads(res_skip.stdout)
        assert res_skip.returncode == 77
        assert out_skip["skipped"] is True and out_skip["passed"] is False
        assert out_skip["reason"] == "explicit_isolated_personas_required"
        assert out_skip["verification_boundary"]["evidence_mode"] == "deterministic_replay"
        assert out_skip["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out_skip["verification_boundary"]["blocking"] is False
        assert out_skip["verification_boundary"]["not_applicable_reasons"] == ["explicit_isolated_personas_required"]

    # CSV with empty items and list with empty item must fail closed (align with #9096 _state_inputs)
    for raw_ids in ("fixture-persona,", "fixture-persona,, ,", ",fixture-persona", ",", ["fixture-persona", ""]):
        p = tmp_path / "empty_item_ids.json"
        p.write_text(json.dumps({
            "input_source": "isolated_empty_item_ids_replay",
            "now": NOW.isoformat(),
            "expected_persona_ids": raw_ids,
            "responses": fixture(False),
        }), encoding="utf-8")
        res_empty_item = cli(p)
        out_empty_item = json.loads(res_empty_item.stdout)
        assert res_empty_item.returncode == 1, (raw_ids, out_empty_item)
        assert out_empty_item["passed"] is False
        assert out_empty_item["failed"] == ["explicit_isolated_personas_required_max_three"]
        assert out_empty_item["input_source"] == "isolated_empty_item_ids_replay"
        assert out_empty_item["verification_boundary"]["blocking"] is True
        assert out_empty_item["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid single-item CSV string passes with hosted_acceptance_claim False
    csv_ok_path = tmp_path / "valid_csv.json"
    csv_ok_path.write_text(json.dumps({
        "input_source": "isolated_paper_replay_csv",
        "now": NOW.isoformat(),
        "expected_persona_ids": "fixture-persona",
        "responses": fixture(False),
    }), encoding="utf-8")
    res_csv_ok = cli(csv_ok_path)
    out_csv_ok = json.loads(res_csv_ok.stdout)
    assert res_csv_ok.returncode == 0 and out_csv_ok["passed"] is True, out_csv_ok
    assert out_csv_ok["verification_boundary"]["hosted_acceptance_claim"] is False

    # Invalid cases: >3 personas, duplicate, live account, rejected approval
    for label, expected_ids, mutate in (
        ("too_many", ["p1", "p2", "p3", "p4"], None),
        ("duplicate", ["p1", "p1"], None),
        ("live_mode", ["fixture-persona"], lambda d: d["/bff/personas/fixture-persona"]["data"].update(capitalMode="live")),
        ("rejected_approval", ["fixture-persona"], lambda d: d["/api/v1/approval-decisions"]["data"][0].update(decision="rejected")),
    ):
        payload = fixture(False)
        if mutate:
            mutate(payload)
        p = tmp_path / f"bad_{label}.json"
        p.write_text(json.dumps({
            "input_source": f"isolated_bad_{label}",
            "now": NOW.isoformat(),
            "expected_persona_ids": expected_ids,
            "responses": payload,
        }), encoding="utf-8")
        res_bad = cli(p)
        out_bad = json.loads(res_bad.stdout)
        assert res_bad.returncode == 1 and out_bad["passed"] is False, label
        assert out_bad["verification_boundary"]["blocking"] is True
        assert out_bad["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid effective and pending_approval isolated paper replays -> exit 0, hosted_acceptance_claim False
    for pending_mode in (False, True):
        payload = fixture(pending_mode)
        p = tmp_path / f"valid_{pending_mode}.json"
        p.write_text(json.dumps({
            "input_source": f"isolated_paper_replay_{'pending' if pending_mode else 'effective'}",
            "now": NOW.isoformat(),
            "expected_persona_ids": ["fixture-persona"],
            "responses": payload,
            "owner_reads": {
                "capital:fixture-pool:fixture-tenant": {
                    "allow_new_or_increased_risk": False,
                    "allow_risk_reducing_actions": True,
                }
            },
        }), encoding="utf-8")
        res_ok = cli(p)
        out_ok = json.loads(res_ok.stdout)
        assert res_ok.returncode == 0 and out_ok["passed"] is True, out_ok
        assert out_ok["verification_boundary"]["evidence_mode"] == "deterministic_replay"
        assert out_ok["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out_ok["verification_boundary"]["blocking"] is False
        assert "fixture-persona" not in json.dumps(out_ok["verification_boundary"])

    # Valid contract + single fixture ID with empty responses returns structured failed JSON (no RuntimeError crash)
    empty_resp = tmp_path / "empty_responses.json"
    empty_resp.write_text(json.dumps({
        "input_source": "isolated_empty_responses_replay",
        "now": NOW.isoformat(),
        "expected_persona_ids": ["fixture-persona"],
        "responses": {},
    }), encoding="utf-8")
    res_empty_resp = cli(empty_resp)
    out_empty_resp = json.loads(res_empty_resp.stdout)
    assert res_empty_resp.returncode == 1
    assert out_empty_resp["passed"] is False
    assert out_empty_resp["failed"] == ["replay_bundle_invalid:evaluation_error"]
    assert out_empty_resp["input_source"] == "isolated_empty_responses_replay"
    assert out_empty_resp["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_empty_resp["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_empty_resp["verification_boundary"]["blocking"] is True

    # Oversized --replay bundle uses bounded read(MAX_REPLAY_BYTES + 1) and fails cleanly
    assert "read_bytes(" not in path.read_text(encoding="utf-8")
    oversized = tmp_path / "oversized_profile.json"
    with oversized.open("wb") as handle:
        handle.truncate(probe.MAX_REPLAY_BYTES + 1)
    res_big = cli(oversized)
    out_big = json.loads(res_big.stdout)
    assert res_big.returncode == 1 and out_big["failed"] == ["replay_bundle_invalid:unreadable"]
    assert out_big["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_big["verification_boundary"]["blocking"] is True


def test_member_book_official_open_replay_cli_missing_empty_invalid_and_valid(tmp_path):
    import subprocess
    import sys

    oo_path = Path(__file__).parent / "probes/persona-member-book-official-open"
    pid = "persona-6507750312870d03a241"
    ref = "artifact-persona-paper-6507750312870d03a241-v1"
    observed_at = "2026-12-03T11:00:00Z"
    probe_now = "2026-12-03T12:00:00Z"

    # Missing env -> exit 77, zero network calls
    res_env = subprocess.run(
        [sys.executable, "-I", str(oo_path)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_env.returncode == 77 and "skipped" in res_env.stdout

    def cli(bundle_path):
        return subprocess.run(
            [sys.executable, "-I", str(oo_path), "--replay", str(bundle_path)],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=15,
        )

    # Missing / malformed bundle -> exit 1, no top-level reason
    res_missing = cli(tmp_path / "missing.json")
    out_missing = json.loads(res_missing.stdout)
    assert res_missing.returncode == 1 and out_missing["passed"] is False and "reason" not in out_missing
    assert out_missing["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_missing["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_missing["verification_boundary"]["blocking"] is True

    # Empty active members (matches hosted 50673380577 shape) -> exit 77, no_member_books_to_check
    empty_path = tmp_path / "oo_empty.json"
    empty_path.write_text(json.dumps({
        "input_source": "hosted_empty_active_members_replay",
        "now": probe_now,
        "responses": {
            "/bff/personas?page_size=200": {"data": {"items": [{"id": pid, "lifecycle_state": "paper_running"}]}},
            f"/bff/personas/{pid}": {
                "meta": {"surfaces": {"strategy_pool": {"status": "ok"}, "member_virtual_books": {"status": "ok", "observed_at": observed_at}}},
                "data": {"ownerLifecycleState": "paper_running", "strategyPool": {"current": {"members": []}, "memberVirtualBooks": []}},
            },
        },
    }), encoding="utf-8")
    res_empty = cli(empty_path)
    out_empty = json.loads(res_empty.stdout)
    assert res_empty.returncode == 77 and out_empty["skipped"] is True and out_empty["passed"] is False
    assert out_empty["reason"] == "no_member_books_to_check"
    assert out_empty["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_empty["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_empty["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is True
    assert out_empty["verification_boundary"]["not_applicable_reasons"] == ["no_member_books_to_check"]

    def make_responses(latest_bar, fill_price):
        return {
            "/bff/personas?page_size=200": {"data": {"items": [{"id": pid, "lifecycle_state": "paper_running"}]}},
            f"/bff/personas/{pid}": {
                "meta": {"surfaces": {"strategy_pool": {"status": "ok"}, "member_virtual_books": {"status": "ok", "observed_at": observed_at}}},
                "data": {
                    "ownerLifecycleState": "paper_running",
                    "strategyPool": {
                        "current": {"members": [{"artifact_ref": ref, "stage": "active"}]},
                        "memberVirtualBooks": [{
                            "artifact_ref": ref,
                            "status": "ok",
                            "book": {
                                "official_open": {
                                    "completed": 1,
                                    "no_official_open": [],
                                    "latest_official_bar": latest_bar,
                                    "unresolved": [],
                                    "observations": [{"symbol": "2317.TW", "count": 1, "first_session": "2026-12-03"}],
                                },
                                "open_mismatch": [],
                                "fills": [{
                                    "symbol": "2317.TW",
                                    "decision_time": "2026-12-02T05:30:00Z",
                                    "fill_time": "2026-12-03T05:30:00Z",
                                    "price": fill_price,
                                    "filled": True,
                                    "reason": None,
                                    "decided_exposure": 1.0,
                                    "exposure_after": 1.0,
                                }],
                            },
                        }],
                    },
                },
            },
            f"/bff/management/trade-journeys?tenant_id=tenant-dev&environment=paper&include_probe=true&page_size=200&persona_id={pid}&from=2026-11-26T00%3A00%3A00%2B08%3A00": {
                "data": {"items": [{"journey_id": "tj-replay-1", "symbol": "2317.TW", "filled_quantity": 10}]},
                "page_info": {"next_page_token": None},
                "meta": {"read_state": "formal"},
            },
            "/bff/management/trade-journeys/tj-replay-1?tenant_id=tenant-dev&environment=paper": {
                "data": {
                    "symbol": "2317.TW",
                    "read_state": "formal",
                    "stage_events": {
                        "trade_decision": {"execution_target_bar_start": "2026-12-03T09:00:00+08:00"},
                        "fill_management": {
                            "event_type": "paper_fill_simulated",
                            "stage_status": "succeeded",
                            "symbol": "2317.TW",
                            "side": "buy",
                            "price": 217.5,
                            "fill_quantity": 10,
                        },
                    },
                },
                "meta": {"read_state": "formal"},
            },
        }

    # Stale/missing watermark -> exit 77, pending
    stale_path = tmp_path / "oo_stale.json"
    stale_path.write_text(json.dumps({
        "input_source": "synthetic_stale_watermark_replay",
        "now": probe_now,
        "responses": make_responses(None, 217.5),
    }), encoding="utf-8")
    res_stale = cli(stale_path)
    out_stale = json.loads(res_stale.stdout)
    assert res_stale.returncode == 77 and out_stale["skipped"] is True
    assert out_stale["reason"] == "member_books_pending_the_latest_official_bar"
    assert out_stale["verification_boundary"]["hosted_acceptance_claim"] is False

    # Watermark older than fixed MIN_WATERMARK (2026-12-03) stays pending/77 with books_checked=0
    old_wm_path = tmp_path / "oo_old_wm.json"
    old_wm_path.write_text(json.dumps({
        "input_source": "synthetic_old_watermark_replay",
        "now": probe_now,
        "responses": make_responses("2026-12-02", 217.5),
    }), encoding="utf-8")
    res_old_wm = cli(old_wm_path)
    out_old_wm = json.loads(res_old_wm.stdout)
    assert res_old_wm.returncode == 77 and out_old_wm["skipped"] is True and out_old_wm["passed"] is False
    assert out_old_wm["books_checked"] == 0
    assert out_old_wm["reason"] == "member_books_pending_the_latest_official_bar"
    assert out_old_wm["verification_boundary"]["hosted_acceptance_claim"] is False

    # Bundle attempting to relax fixed MIN_WATERMARK must be rejected (exit 1, even with mismatched fill price)
    for label, fill_price in (("matching_price", 217.5), ("mismatched_price", 216.0)):
        override_path = tmp_path / f"oo_override_{label}.json"
        override_path.write_text(json.dumps({
            "input_source": f"synthetic_wm_override_{label}",
            "now": probe_now,
            "minimum_watermark": "2026-12-01",
            "responses": make_responses("2026-12-02", fill_price),
        }), encoding="utf-8")
        res_override = cli(override_path)
        out_override = json.loads(res_override.stdout)
        assert res_override.returncode == 1, (label, out_override)
        assert out_override["passed"] is False and out_override["skipped"] is False
        assert out_override["books_checked"] == 0
        assert "reason" not in out_override
        assert out_override["failed"] == {"_replay": ["replay_bundle_invalid:minimum_watermark_override_forbidden"]}
        assert out_override["input_source"] == f"synthetic_wm_override_{label}"
        assert out_override["verification_boundary"]["blocking"] is True
        assert out_override["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid contract with empty responses returns structured failed JSON preserving input_source
    empty_resp_oo = tmp_path / "oo_empty_responses.json"
    empty_resp_oo.write_text(json.dumps({
        "input_source": "synthetic_oo_empty_responses",
        "now": probe_now,
        "responses": {},
    }), encoding="utf-8")
    res_oo_empty_resp = cli(empty_resp_oo)
    out_oo_empty_resp = json.loads(res_oo_empty_resp.stdout)
    assert res_oo_empty_resp.returncode == 1
    assert out_oo_empty_resp["passed"] is False and "reason" not in out_oo_empty_resp
    assert out_oo_empty_resp["failed"] == {"_replay": ["replay_bundle_invalid:evaluation_error"]}
    assert out_oo_empty_resp["input_source"] == "synthetic_oo_empty_responses"
    assert out_oo_empty_resp["verification_boundary"]["blocking"] is True
    assert out_oo_empty_resp["verification_boundary"]["hosted_acceptance_claim"] is False

    # Settlement price mismatch -> exit 1, no top-level reason
    mismatch_path = tmp_path / "oo_mismatch.json"
    mismatch_path.write_text(json.dumps({
        "input_source": "synthetic_settlement_mismatch_replay",
        "now": probe_now,
        "responses": make_responses("2026-12-03", 216.0),
    }), encoding="utf-8")
    res_bad = cli(mismatch_path)
    out_bad = json.loads(res_bad.stdout)
    assert res_bad.returncode == 1 and out_bad["passed"] is False and "reason" not in out_bad
    assert out_bad["failed"][pid][0].startswith("fill_price_not_settlement:")
    assert out_bad["verification_boundary"]["blocking"] is True
    assert out_bad["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid deterministic replay -> exit 0, hosted_acceptance_claim False, no official_receipt
    valid_path = tmp_path / "oo_valid.json"
    valid_path.write_text(json.dumps({
        "input_source": "synthetic_official_open_valid_replay",
        "now": probe_now,
        "responses": make_responses("2026-12-03", 217.5),
    }), encoding="utf-8")
    res_ok = cli(valid_path)
    out_ok = json.loads(res_ok.stdout)
    assert res_ok.returncode == 0 and out_ok["passed"] is True and out_ok["books_checked"] == 1
    assert out_ok["input_source"] == "synthetic_official_open_valid_replay"
    assert out_ok["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_ok["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "official_receipt" not in res_ok.stdout

    # Oversized --replay bundle uses bounded read(MAX_REPLAY_BYTES + 1) and fails cleanly
    assert "read_bytes(" not in oo_path.read_text(encoding="utf-8")
    oversized = tmp_path / "oversized_oo.json"
    with oversized.open("wb") as handle:
        handle.truncate(probe.MAX_REPLAY_BYTES + 1)
    res_big = cli(oversized)
    out_big = json.loads(res_big.stdout)
    assert res_big.returncode == 1 and out_big["failed"] == {"_replay": ["replay_bundle_invalid:unreadable"]}
    assert out_big["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_big["verification_boundary"]["blocking"] is True


def test_member_book_official_open_rejects_invalid_latest_official_bar(tmp_path):
    """Regression: malformed latest_official_bar must fail closed in both --replay and hosted_live run()."""
    from datetime import datetime
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    import subprocess
    import sys

    oo_path = Path(__file__).parent / "probes/persona-member-book-official-open"
    loader = SourceFileLoader("persona_member_book_official_open_regression", str(oo_path))
    spec = spec_from_loader(loader.name, loader)
    oo_mod = module_from_spec(spec)
    loader.exec_module(oo_mod)

    pid = "persona-6507750312870d03a241"
    ref = "artifact-persona-paper-6507750312870d03a241-v1"
    observed_at = "2026-12-03T11:00:00Z"
    probe_now = "2026-12-03T12:00:00Z"
    now_dt = datetime.fromisoformat(probe_now.replace("Z", "+00:00"))

    def make_responses(latest_bar, fill_price=217.5):
        return {
            "/bff/personas?page_size=200": {"data": {"items": [{"id": pid, "lifecycle_state": "paper_running"}]}},
            f"/bff/personas/{pid}": {
                "meta": {"surfaces": {"strategy_pool": {"status": "ok"}, "member_virtual_books": {"status": "ok", "observed_at": observed_at}}},
                "data": {
                    "ownerLifecycleState": "paper_running",
                    "strategyPool": {
                        "current": {"members": [{"artifact_ref": ref, "stage": "active"}]},
                        "memberVirtualBooks": [{
                            "artifact_ref": ref,
                            "status": "ok",
                            "book": {
                                "official_open": {
                                    "completed": 1,
                                    "no_official_open": [],
                                    "latest_official_bar": latest_bar,
                                    "unresolved": [],
                                    "observations": [{"symbol": "2317.TW", "count": 1, "first_session": "2026-12-03"}],
                                },
                                "open_mismatch": [],
                                "fills": [{
                                    "symbol": "2317.TW",
                                    "decision_time": "2026-12-02T05:30:00Z",
                                    "fill_time": "2026-12-03T05:30:00Z",
                                    "price": fill_price,
                                    "filled": True,
                                    "reason": None,
                                    "decided_exposure": 1.0,
                                    "exposure_after": 1.0,
                                }],
                            },
                        }],
                    },
                },
            },
            f"/bff/management/trade-journeys?tenant_id=tenant-dev&environment=paper&include_probe=true&page_size=200&persona_id={pid}&from=2026-11-26T00%3A00%3A00%2B08%3A00": {
                "data": {"items": [{"journey_id": "tj-replay-1", "symbol": "2317.TW", "filled_quantity": 10}]},
                "page_info": {"next_page_token": None},
                "meta": {"read_state": "formal"},
            },
            "/bff/management/trade-journeys/tj-replay-1?tenant_id=tenant-dev&environment=paper": {
                "data": {
                    "symbol": "2317.TW",
                    "read_state": "formal",
                    "stage_events": {
                        "trade_decision": {"execution_target_bar_start": "2026-12-03T09:00:00+08:00"},
                        "fill_management": {
                            "event_type": "paper_fill_simulated",
                            "stage_status": "succeeded",
                            "symbol": "2317.TW",
                            "side": "buy",
                            "price": 217.5,
                            "fill_quantity": 10,
                        },
                    },
                },
                "meta": {"read_state": "formal"},
            },
        }

    def run_cli(bundle_path):
        return subprocess.run(
            [sys.executable, "-I", str(oo_path), "--replay", str(bundle_path)],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=15,
        )

    for idx, bad_latest in enumerate((
        "2026-12-2",
        "2026-12-99",
        "2026-02-29",
        "not-a-date",
        "2026-12-03T00:00:00Z",
        20261203,
    )):
        responses = make_responses(bad_latest)
        bundle_path = tmp_path / f"oo_bad_latest_{idx}.json"
        bundle_path.write_text(json.dumps({
            "input_source": f"synthetic_invalid_latest_{idx}",
            "now": probe_now,
            "responses": responses,
        }), encoding="utf-8")
        res = run_cli(bundle_path)
        out = json.loads(res.stdout)
        assert res.returncode == 1, (bad_latest, out)
        assert out["passed"] is False and out["skipped"] is False
        assert out["books_checked"] == 0
        assert "reason" not in out
        assert out["latest_official_bar"] is None
        assert out["failed"][pid] == [f"official_open_latest_bar_invalid:{ref}"]
        assert out["input_source"] == f"synthetic_invalid_latest_{idx}"
        assert out["verification_boundary"]["evidence_mode"] == "deterministic_replay"
        assert out["verification_boundary"]["blocking"] is True
        assert out["verification_boundary"]["hosted_acceptance_claim"] is False

        hosted_out = oo_mod.run(lambda p, _r=responses: _r[p], now=now_dt)
        assert hosted_out["passed"] is False and hosted_out["skipped"] is False
        assert hosted_out["books_checked"] == 0
        assert "reason" not in hosted_out
        assert hosted_out["latest_official_bar"] is None
        assert hosted_out["failed"][pid] == [f"official_open_latest_bar_invalid:{ref}"]
        assert hosted_out["verification_boundary"]["evidence_mode"] == "hosted_live"
        assert hosted_out["verification_boundary"]["blocking"] is True
        assert hosted_out["verification_boundary"]["hosted_acceptance_claim"] is False

    # Missing ("") and pre-floor ("2026-12-02") stay pending/77 with books_checked=0
    for pending_val, shown in (("", "missing"), ("2026-12-02", "2026-12-02")):
        responses = make_responses(pending_val)
        bundle_path = tmp_path / f"oo_pending_{shown}.json"
        bundle_path.write_text(json.dumps({
            "input_source": f"synthetic_pending_{shown}",
            "now": probe_now,
            "responses": responses,
        }), encoding="utf-8")
        res = run_cli(bundle_path)
        out = json.loads(res.stdout)
        assert res.returncode == 77, (pending_val, out)
        assert out["skipped"] is True and out["passed"] is False
        assert out["books_checked"] == 0
        assert out["pending"][pid] == [
            f"{ref}:official_watermark_stale:latest_official_bar={shown}:minimum=2026-12-03"
        ]
        assert out["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid "2026-12-03" passes with books_checked=1; hosted_live claims hosted acceptance, replay does not
    valid_responses = make_responses("2026-12-03")
    valid_path = tmp_path / "oo_valid_regression.json"
    valid_path.write_text(json.dumps({
        "input_source": "synthetic_valid_2026_12_03",
        "now": probe_now,
        "responses": valid_responses,
    }), encoding="utf-8")
    res_ok = run_cli(valid_path)
    out_ok = json.loads(res_ok.stdout)
    assert res_ok.returncode == 0 and out_ok["passed"] is True and out_ok["books_checked"] == 1
    assert out_ok["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_ok["verification_boundary"]["hosted_acceptance_claim"] is False

    hosted_ok = oo_mod.run(lambda p: valid_responses[p], now=now_dt)
    assert hosted_ok["passed"] is True and hosted_ok["books_checked"] == 1
    assert hosted_ok["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert hosted_ok["verification_boundary"]["hosted_acceptance_claim"] is True
