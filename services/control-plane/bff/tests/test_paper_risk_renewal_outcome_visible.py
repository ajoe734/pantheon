"""PAPER-RISK-RENEWAL-OUTCOME-VISIBLE-20261211.

Verifies that paper risk-policy renewal outcomes that cannot run (such as missing
proposer configuration, governance/owner errors, redraft requests, or unresolved
renewals) are visible in ``paper_risk_renewal_status()`` and logged once per
attempt without leaking secrets, while staying informational (outside readiness).
"""
from __future__ import annotations

import ast
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pytest

from services.capital.risk_policy import capital_pool_approval_digest, risk_policy_digest
from services.control_plane.bff.persona_provisioning import (
    MemoryPersonaProvisioningStore,
    ProvisioningRecord,
)
from services.control_plane.bff.persona_provisioning_coordinator import (
    PAPER_RISK_RENEWAL_REFERENCE,
    PersonaProvisioningCoordinator,
    deterministic_provisioning_ids,
)
from services.control_plane.bff.personas import service as ps
from services.foundation.health import health_payload, readiness_status_code


TENANT = "tenant-dev"
PERSONA = "persona-alpha"
VALID_POLICY: dict[str, Any] = {
    "risk_policy_id": "rp-test-low",
    "version": "2.0",
    "status": "active",
    "allowed_stages": ["paper"],
    "gross_limit": 0.1,
    "net_limit": 0.1,
    "max_leverage": 0.1,
    "max_single_name_weight": 0.05,
    "min_cash_reserve_pct": 0.5,
    "drawdown_actions": {"warn": 0.04, "risk_off": 0.08},
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _FakeOwnerTransport:
    """Minimal in-memory OwnerTransport serving one paper pool and its bound approval."""

    def __init__(
        self,
        *,
        pool_id: str,
        approval_id: str,
        created_at: datetime,
        expires_at: datetime,
        tenant_id: str = TENANT,
        persona_id: str = PERSONA,
    ) -> None:
        self.pool_id = pool_id
        self.approval_id = approval_id
        digest = risk_policy_digest(VALID_POLICY)
        self.pool: dict[str, Any] = {
            "pool_id": pool_id,
            "tenant_id": tenant_id,
            "status": "active",
            "single_runtime_enforced": True,
            "metadata": {
                "execution_context": "paper",
                "persona_id": persona_id,
                "requested_risk_profile": "low",
                "profile_mapping_approval_id": approval_id,
                "require_approved_profile_mapping": True,
            },
        }
        self.pool["approval_digest"] = capital_pool_approval_digest(self.pool)
        self.approvals: dict[str, dict[str, Any]] = {
            approval_id: {
                "decision_id": approval_id,
                "tenant_id": tenant_id,
                "target_type": "capital_pool_activation",
                "target_id": pool_id,
                "decision_state": "decided",
                "decision": "approved",
                "created_at": _iso(created_at),
                "expires_at": _iso(expires_at),
                "revoked_at": None,
                "superseded_by": None,
                "metadata": {
                    "subject": {
                        "requested_risk": "low",
                        "risk_policy_id": VALID_POLICY["risk_policy_id"],
                        "risk_policy_version": VALID_POLICY["version"],
                        "risk_policy_digest": digest,
                        "risk_officer_draft": {
                            "policy": dict(VALID_POLICY),
                            "provenance": {"source": "test"},
                        },
                    }
                },
            }
        }

    def get(self, owner: str, path: str) -> Mapping[str, Any] | None:
        if owner == "capital" and path == f"/api/capital-pools/{self.pool_id}":
            return self.pool
        if owner == "governance" and path.startswith("/api/governance/approvals/"):
            decision_id = path.rsplit("/", 1)[-1]
            return self.approvals.get(decision_id)
        return None

    def list(self, owner: str, path: str) -> list[Mapping[str, Any]]:
        return []

    def post(self, owner: str, path: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return {}

    def patch(self, owner: str, path: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return {}


def _make_succeeded_record(
    store: MemoryPersonaProvisioningStore,
    *,
    persona_id: str = PERSONA,
    key: str = "k1",
) -> ProvisioningRecord:
    record, _ = store.reserve(
        tenant_id=TENANT,
        idempotency_key=key,
        request_hash=f"h-{key}",
        normalized_name=persona_id,
        persona_id=persona_id,
        request_payload={},
    )
    record.state = "succeeded"
    store.backend.records[(TENANT, key)].state = "succeeded"
    return store.get(TENANT, key)


def _clear_proposer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID",
        "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN",
        "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE",
    ):
        monkeypatch.delenv(name, raising=False)


def _set_valid_proposer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID", "proposer-principal-1")
    monkeypatch.setenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN", "proposer-token-secret-value")
    monkeypatch.delenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE", raising=False)


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch):
    ps._reset_paper_risk_renewal_state_for_tests()
    ps._PAPER_RISK_RENEWAL_THREADS.clear()
    _clear_proposer_env(monkeypatch)
    yield
    ps._reset_paper_risk_renewal_state_for_tests()
    ps._PAPER_RISK_RENEWAL_THREADS.clear()


def test_coordinator_without_proposer_surfaces_error_degraded_and_one_warning(monkeypatch, caplog):
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=6)
    store = MemoryPersonaProvisioningStore()
    record = _make_succeeded_record(store)
    pool_id = deterministic_provisioning_ids(record).capital_pool_id
    transport = _FakeOwnerTransport(
        pool_id=pool_id,
        approval_id="apv-initial-1",
        created_at=now - timedelta(hours=18),
        expires_at=expires,
    )

    def make_coord(tenant_id: str) -> PersonaProvisioningCoordinator:
        return PersonaProvisioningCoordinator(
            store=store,
            transport=transport,
            schedule_registrar=lambda *a, **k: {},
            lease_owner="reconciler-test",
            actor_id="bff-service",
            governance_actor_id="pantheon-dev-paper-provisioner",
        )

    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_chain_paper_capital_coordinator", make_coord)
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", lambda _r: False)

    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    warnings = [
        rec for rec in caplog.records
        if rec.levelno == logging.WARNING and PERSONA in rec.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    msg = warnings[0].getMessage()
    assert "governance_unavailable" in msg
    assert "no governance proposer principal configured" in msg

    payload = ps.paper_risk_renewal_status()
    assert payload["degraded"] is True
    assert payload["proposer_configured"] is False
    pool = payload["pools"][PERSONA]
    assert pool["status"] == "governance_unavailable"
    assert pool["reason"] == "no governance proposer principal configured"
    assert pool["error"] == "governance_unavailable"
    assert pool["approval_expires_at"] == _iso(expires)
    assert pool["next_check_at"] is not None
    assert pool["expiring_without_renewal"] is False

    # Subsequent tick within the 1 h retry interval keeps the failure visible without re-logging.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    second_warnings = [
        rec for rec in caplog.records
        if rec.levelno == logging.WARNING and PERSONA in rec.getMessage()
    ]
    assert second_warnings == []
    payload_after = ps.paper_risk_renewal_status()
    assert payload_after["degraded"] is True
    assert payload_after["pools"][PERSONA]["error"] == "governance_unavailable"
    assert payload_after["pools"][PERSONA]["status"] == "governance_unavailable"
    assert payload_after["pools"][PERSONA]["reason"] == "no governance proposer principal configured"


def test_missing_proposer_id_at_startup_logs_once_without_secret_and_marks_unconfigured(monkeypatch, caplog):
    secret_token = "super-secret-jwt-token-must-never-appear"
    monkeypatch.delenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID", raising=False)
    monkeypatch.setenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN", secret_token)

    async def start_and_cancel() -> None:
        task = asyncio.create_task(ps._paper_risk_renewal_loop())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(start_and_cancel())

    startup_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING and "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID" in rec.getMessage()
    ]
    assert len(startup_warnings) == 1
    assert secret_token not in startup_warnings[0]

    payload = ps.paper_risk_renewal_status()
    assert payload["proposer_configured"] is False
    assert payload["degraded"] is True


def test_missing_proposer_token_or_missing_token_file_marks_unconfigured_and_warns_names_only(
    monkeypatch, tmp_path, caplog
):
    proposer_id = "proposer-principal-secret-id"
    monkeypatch.setenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID", proposer_id)
    monkeypatch.delenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN", raising=False)
    monkeypatch.delenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE", raising=False)

    with caplog.at_level(logging.WARNING):
        assert ps._check_paper_risk_renewal_proposer_on_startup() is False
        # One-shot per startup: calling a second time does not spam warnings.
        assert ps._check_paper_risk_renewal_proposer_on_startup() is False

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN" in warnings[0]
    assert "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE" in warnings[0]
    assert proposer_id not in warnings[0]
    assert ps.paper_risk_renewal_status()["proposer_configured"] is False

    # Configured token file pointing to a missing path also fails closed at startup and in _renewal_proposer.
    ps._reset_paper_risk_renewal_state_for_tests()
    caplog.clear()
    missing_path = tmp_path / "does-not-exist-token"
    monkeypatch.setenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE", str(missing_path))
    with caplog.at_level(logging.WARNING):
        assert ps._check_paper_risk_renewal_proposer_on_startup() is False
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE" in warnings[0]
    assert str(missing_path) not in warnings[0]
    assert ps.paper_risk_renewal_status()["proposer_configured"] is False

    store = MemoryPersonaProvisioningStore()
    record = _make_succeeded_record(store)
    pool_id = deterministic_provisioning_ids(record).capital_pool_id
    now = datetime.now(timezone.utc)
    transport = _FakeOwnerTransport(
        pool_id=pool_id,
        approval_id="apv-missing-file",
        created_at=now - timedelta(hours=18),
        expires_at=now + timedelta(hours=6),
    )
    coord = PersonaProvisioningCoordinator(
        store=store,
        transport=transport,
        schedule_registrar=lambda *a, **k: {},
        lease_owner="reconciler-test",
        actor_id="bff-service",
        governance_actor_id="pantheon-dev-paper-provisioner",
    )
    outcome = coord.renew_paper_risk_policy_approval(
        tenant_id=TENANT, persona_id=PERSONA, pool_id=pool_id, now=now
    )
    assert outcome["status"] == "governance_unavailable"
    assert outcome["reason"] == "no governance proposer principal configured"

    # Valid 0600 token file marks proposer_configured true with no warning.
    ps._reset_paper_risk_renewal_state_for_tests()
    caplog.clear()
    valid_path = tmp_path / "proposer-token"
    valid_path.write_text("valid-proposer-token", encoding="utf-8")
    valid_path.chmod(0o600)
    monkeypatch.setenv("PANTHEON_PERSONA_ENROLLMENT_PROPOSER_TOKEN_FILE", str(valid_path))
    with caplog.at_level(logging.WARNING):
        assert ps._check_paper_risk_renewal_proposer_on_startup() is True
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
    assert ps.paper_risk_renewal_status()["proposer_configured"] is True


def test_approval_3h_from_expiry_with_governance_unavailable_marks_expiring_without_renewal(
    monkeypatch, caplog
):
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=3)
    store = MemoryPersonaProvisioningStore()
    record = _make_succeeded_record(store)
    pool_id = deterministic_provisioning_ids(record).capital_pool_id
    transport = _FakeOwnerTransport(
        pool_id=pool_id,
        approval_id="apv-expiring-soon",
        created_at=now - timedelta(hours=21),
        expires_at=expires,
    )

    def make_coord(tenant_id: str) -> PersonaProvisioningCoordinator:
        return PersonaProvisioningCoordinator(
            store=store,
            transport=transport,
            schedule_registrar=lambda *a, **k: {},
            lease_owner="reconciler-test",
            actor_id="bff-service",
            governance_actor_id="pantheon-dev-paper-provisioner",
        )

    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_chain_paper_capital_coordinator", make_coord)
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", lambda _r: False)

    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    payload = ps.paper_risk_renewal_status()
    pool = payload["pools"][PERSONA]
    assert pool["status"] == "governance_unavailable"
    assert pool["error"] == "governance_unavailable"
    assert pool["expiring_without_renewal"] is True
    assert payload["degraded"] is True


@pytest.mark.parametrize(
    "status,reason,expected_degraded",
    [
        ("renewal_unresolved", "binding digest mismatch", True),
        ("redraft_requested", "approved policy no longer validates", True),
        ("owner_unavailable", "capital: HTTP 503", True),
        ("gate_rejected", "renewal refused", True),
        ("not_due", None, False),
        ("renewed", None, False),
        ("not_applicable", "pool has no bound approved risk policy", False),
    ],
)
def test_stored_outcomes_map_cleanly_to_pool_error_degraded_and_warnings(
    monkeypatch, caplog, status, reason, expected_degraded
):
    _set_valid_proposer_env(monkeypatch)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=10)
    next_check = now + timedelta(hours=1)
    store = MemoryPersonaProvisioningStore()
    _make_succeeded_record(store)

    class _StubCoordinator:
        def reconcile_paper_risk_policy_renewal(self, rec: ProvisioningRecord, *, now: datetime):
            ref: dict[str, Any] = {
                "status": status,
                "checked_at": _iso(now),
                "next_check_at": _iso(next_check),
                "approval_expires_at": _iso(expires) if status != "not_applicable" else None,
            }
            if reason:
                ref["reason"] = reason
            rec.references[PAPER_RISK_RENEWAL_REFERENCE] = ref
            return rec

    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_chain_paper_capital_coordinator", lambda _t: _StubCoordinator())
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", lambda _r: False)

    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    payload = ps.paper_risk_renewal_status()
    pool = payload["pools"][PERSONA]
    assert payload["proposer_configured"] is True
    assert payload["degraded"] is expected_degraded
    assert pool["status"] == status
    assert pool["reason"] == reason
    assert pool["next_check_at"] == _iso(next_check)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and PERSONA in r.getMessage()]
    if expected_degraded:
        assert pool["error"] == status
        assert len(warnings) == 1
        assert status in warnings[0]
        assert reason in warnings[0]
    else:
        assert "error" not in pool
        assert warnings == []


def test_lease_held_by_another_replica_does_not_emit_duplicate_warning(monkeypatch, caplog):
    now = datetime.now(timezone.utc)
    store = MemoryPersonaProvisioningStore()
    record = _make_succeeded_record(store)
    record.references[PAPER_RISK_RENEWAL_REFERENCE] = {
        "status": "governance_unavailable",
        "reason": "no governance proposer principal configured",
        "checked_at": _iso(now - timedelta(hours=2)),
        "next_check_at": _iso(now - timedelta(hours=1)),
        "approval_expires_at": _iso(now + timedelta(hours=5)),
    }
    store.backend.records[(TENANT, "k1")].references[PAPER_RISK_RENEWAL_REFERENCE] = dict(
        record.references[PAPER_RISK_RENEWAL_REFERENCE]
    )
    # Another replica holds the lease; this replica skips without running an attempt.
    store.acquire(TENANT, "k1", lease_owner="replica-other", lease_seconds=600)

    def make_coord(tenant_id: str) -> PersonaProvisioningCoordinator:
        return PersonaProvisioningCoordinator(
            store=store,
            transport=_FakeOwnerTransport(
                pool_id=deterministic_provisioning_ids(record).capital_pool_id,
                approval_id="apv-held",
                created_at=now - timedelta(hours=19),
                expires_at=now + timedelta(hours=5),
            ),
            schedule_registrar=lambda *a, **k: {},
            lease_owner="replica-this",
            actor_id="bff-service",
            governance_actor_id="pantheon-dev-paper-provisioner",
        )

    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_chain_paper_capital_coordinator", make_coord)
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", lambda _r: False)

    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and PERSONA in r.getMessage()]
    assert warnings == []
    payload = ps.paper_risk_renewal_status()
    assert payload["pools"][PERSONA]["error"] == "governance_unavailable"
    assert payload["degraded"] is True


def test_bearer_secret_is_redacted_and_healthz_remains_informational(monkeypatch, caplog):
    now = datetime.now(timezone.utc)
    store = MemoryPersonaProvisioningStore()
    _make_succeeded_record(store)
    leaked = "eyJhbGciOiJIUzI1NiJ9.secret-payload.signature"

    class _LeakyCoordinator:
        def reconcile_paper_risk_policy_renewal(self, rec: ProvisioningRecord, *, now: datetime):
            rec.references[PAPER_RISK_RENEWAL_REFERENCE] = {
                "status": "governance_unavailable",
                "checked_at": _iso(now),
                "next_check_at": _iso(now + timedelta(hours=1)),
                "approval_expires_at": _iso(now + timedelta(hours=2)),
                "reason": f"governance rejected Authorization: Bearer {leaked}",
            }
            return rec

    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_chain_paper_capital_coordinator", lambda _t: _LeakyCoordinator())
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", lambda _r: False)

    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    for rec in caplog.records:
        assert leaked not in rec.getMessage()
    payload = ps.paper_risk_renewal_status()
    assert leaked not in (payload["pools"][PERSONA]["reason"] or "")
    assert payload["degraded"] is True
    assert payload["pools"][PERSONA]["expiring_without_renewal"] is True

    # Verify /bff/readyz readiness status code is unaffected by degraded paper_risk_renewal
    # without importing the BFF composition root (main.py) in a non-composition test suite.
    health = health_payload("operator-bff", dependencies={})
    health["paper_risk_renewal"] = payload
    assert health["paper_risk_renewal"]["degraded"] is True
    assert health["status"] == "ok"
    assert health["ready"] is True
    assert readiness_status_code(health) == 200

    # Confirm via AST that _sem_bff_health_payload attaches paper_risk_renewal outside
    # health_payload() readiness dependencies and never modifies readiness status.
    main_source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(main_source)
    health_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_sem_bff_health_payload"
    )
    fn_src = ast.get_source_segment(main_source, health_fn) or ""
    health_call_pos = fn_src.index("health_payload(")
    renewal_assign_pos = fn_src.index('payload["paper_risk_renewal"] = paper_risk_renewal_status()')
    assert renewal_assign_pos > health_call_pos
    assert "paper_risk_renewal" not in fn_src[:health_call_pos]
    assert 'payload["status"]' not in fn_src
    assert 'payload["ready"]' not in fn_src


def test_transient_owner_outage_preserves_previous_approval_expiry_for_expiring_flag(monkeypatch, caplog):
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=2)
    store = MemoryPersonaProvisioningStore()
    record = _make_succeeded_record(store)
    record.references[PAPER_RISK_RENEWAL_REFERENCE] = {
        "status": "not_due",
        "checked_at": _iso(now - timedelta(hours=10)),
        "next_check_at": _iso(now - timedelta(minutes=5)),
        "approval_expires_at": _iso(expires),
    }
    store.backend.records[(TENANT, "k1")].references[PAPER_RISK_RENEWAL_REFERENCE] = dict(
        record.references[PAPER_RISK_RENEWAL_REFERENCE]
    )

    class _DownTransport(_FakeOwnerTransport):
        def get(self, owner: str, path: str):
            raise RuntimeError("HTTP 503 service unavailable")

    def make_coord(tenant_id: str) -> PersonaProvisioningCoordinator:
        return PersonaProvisioningCoordinator(
            store=store,
            transport=_DownTransport(
                pool_id=deterministic_provisioning_ids(record).capital_pool_id,
                approval_id="apv-down",
                created_at=now - timedelta(hours=22),
                expires_at=expires,
            ),
            schedule_registrar=lambda *a, **k: {},
            lease_owner="reconciler-test",
            actor_id="bff-service",
            governance_actor_id="pantheon-dev-paper-provisioner",
        )

    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_chain_paper_capital_coordinator", make_coord)
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", lambda _r: False)

    with caplog.at_level(logging.WARNING):
        ps._reconcile_paper_risk_policy_renewal_once()

    payload = ps.paper_risk_renewal_status()
    pool = payload["pools"][PERSONA]
    assert pool["status"] == "owner_unavailable"
    assert pool["error"] == "owner_unavailable"
    assert pool["approval_expires_at"] == _iso(expires)
    assert pool["expiring_without_renewal"] is True
    assert payload["degraded"] is True
