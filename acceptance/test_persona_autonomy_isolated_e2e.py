"""Isolated temp-store E2E verification for the Persona Autonomy lifecycle.

Task: PERSONA-AUTONOMY-ISOLATED-E2E-20261226
Related hosted soak task: PERSONA-AUTONOMY-HOSTED-ACCEPTANCE-20261112

Verifies all five Persona Autonomy product flows strictly inside temporary
directories and a temporary SQLite database, with loopback-only / in-process
transports, zero hosted writes, zero new persistent writers, and zero imports
of numpy/pandas/vectorbt (so CI ``test-sweep`` executes this file directly).
Both entrypoints (pytest and the standalone JSON report) import and run under
one isolation guard that scrubs ambient owner configuration and blocks any
write outside the temporary roots, any connection other than to the in-test
loopback Source router, and any subprocess:

  1. Pool health short triggers a natural ``research_demand.v1`` record.
  2. Candidate trial admission through risk consultation, real admission
     replay, and single-runtime envelope publication via ``replace``.
  3. Decaying member re-weight (haircut) and severe drawdown removal with
     memory writeback (``tried_family``) and envelope republish.
  4. Screen-derived Paper trade through a real loopback Source router,
     ``PaperSignalProducer``, and ``PaperRuntimeService`` in-process broker.
  5. Quarter-close reallocation across three trading personas backed by a
     temporary SQLite ranking-snapshot database, real evaluator agent, BFF
     capital router, and Capital owner service.
  6. Isolation and CI compatibility contract checks (temp ``BFF_DATA_DIR``,
     no scientific heavy imports, no hosted endpoints).
"""
from __future__ import annotations

import ast
import atexit
import contextlib
import copy
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

REPO_ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Isolation guard (stdlib only: it must be active while product code imports)
# ---------------------------------------------------------------------------

# Ambient owner configuration that must never reach the code under test.
_AMBIENT_ENV = re.compile(
    r"^(PANTHEON|PERSONA|BFF|CAPITAL|DEPLOYMENT|GOVERNANCE|MEMORY|REGISTRY|RUNTIME|"
    r"OPENCLAW|TELEMETRY|SOURCE|CONSULTATION)_|(_URL|_TOKEN|_DSN|_PROXY)$",
    re.IGNORECASE,
)
_GUARDS: List["_IsolationGuard"] = []


class _IsolationGuard:
    """Records, and refuses, every side effect that would leave the sandbox."""

    def __init__(self, *roots: Path) -> None:
        self.roots = [os.path.realpath(root) for root in roots]
        self.loopback_ports: set[int] = set()
        self.writes_inside = 0
        self.outside_writes: List[str] = []
        self.external_connections: List[str] = []
        self.subprocesses: List[str] = []

    def violations(self) -> List[str]:
        return self.outside_writes + self.external_connections + self.subprocesses

    def _block(self, bucket: List[str], what: str) -> None:
        bucket.append(what)
        raise PermissionError(f"isolation guard blocked {what}")

    def _write(self, event: str, path: Any, dir_fd: int = -1) -> None:
        if isinstance(path, int):  # already-open descriptor
            return
        name = os.fsdecode(path)
        if name in ("", ":memory:", os.devnull):
            return
        if dir_fd not in (-1, None):
            name = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), name)
        real = os.path.realpath(name)
        if any(real == root or real.startswith(root + os.sep) for root in self.roots):
            self.writes_inside += 1
        else:
            self._block(self.outside_writes, f"{event} {real}")

    def check(self, event: str, args: tuple) -> None:
        if event == "open":
            path, _, flags = args
            if isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                self._write(event, path)
        elif event in ("os.mkdir", "os.chmod"):
            self._write(event, args[0], args[2])
        elif event in ("os.remove", "os.rmdir"):
            self._write(event, args[0], args[1])
        elif event == "os.rename":
            self._write(event, args[0], args[2])
            self._write(event, args[1], args[3])
        elif event in ("os.link", "os.symlink"):
            self._write(event, args[1])
        elif event in ("os.truncate", "sqlite3.connect"):
            self._write(event, args[0])
        elif event == "socket.connect":
            address = args[1]
            if not (isinstance(address, tuple) and address[0] == "127.0.0.1"
                    and address[1] in self.loopback_ports):
                self._block(self.external_connections, f"{event} {address!r}")
        elif event == "socket.getaddrinfo":
            if args[0] not in (None, "127.0.0.1", b"127.0.0.1"):
                self._block(self.external_connections, f"{event} {args[0]!r}")
        elif event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec"):
            self._block(self.subprocesses, f"{event} {args[0]!r}")


def _audit_hook(event: str, args: tuple) -> None:
    if _GUARDS:
        _GUARDS[-1].check(event, args)


sys.addaudithook(_audit_hook)  # inert unless a guard is active


@contextlib.contextmanager
def _isolated_runtime(
    root: Path, mp: pytest.MonkeyPatch, *extra_roots: Path
) -> Iterator[_IsolationGuard]:
    """Point every store at ``root``, drop owner URLs/credentials, and guard side effects."""
    scratch = root / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    for key in [k for k in os.environ if _AMBIENT_ENV.search(k)]:
        mp.delenv(key)
    for key, value in {
        "TMPDIR": scratch,
        "BFF_DATA_DIR": root / "bff_data",
        "PANTHEON_GOVERNANCE_DATA_DIR": root / "governance",
        "PANTHEON_RUNTIME_DATA_DIR": root / "runtime",
        "PERSONA_STORE_BACKEND": "json",
        "PERSONA_LESSON_RULE_STORE_BACKEND": "json",
        "PERSONA_LESSON_RULE_STORE_PATH": root / "lesson_rule_proposals.json",
    }.items():
        mp.setenv(key, str(value))
    mp.setattr(tempfile, "tempdir", str(scratch))
    mp.setattr(sys, "dont_write_bytecode", True)
    guard = _IsolationGuard(root, *extra_roots)
    _GUARDS.append(guard)
    try:
        yield guard
    finally:
        _GUARDS.remove(guard)


# Some product modules resolve store directories at import time, so imports run
# under the guard too, against a process-scoped temporary root.
_IMPORT_ROOT = Path(tempfile.mkdtemp(prefix="persona-autonomy-e2e-import-"))
atexit.register(shutil.rmtree, _IMPORT_ROOT, ignore_errors=True)
_IMPORT_PATCH = pytest.MonkeyPatch()
_IMPORT_CONTEXT = _isolated_runtime(_IMPORT_ROOT, _IMPORT_PATCH)
_IMPORT_GUARD = _IMPORT_CONTEXT.__enter__()

from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.models import OperatorIdentity
from services.control_plane.bff.persona_pool_publisher import (
    InMemoryPublishRecords,
    PersonaPoolPublisher,
)
from services.control_plane.bff.test_persona_provisioning_coordinator import (
    TrackingStore,
    _fake_risk_officer_drafter,
)
from services.control_plane.bff.persona_provisioning_coordinator import (
    FIRST_EVALUATION_WORKFLOW_ID,
    PersonaProvisioningCoordinator,
    deterministic_provisioning_ids,
)
from services.control_plane.bff.personas.router import create_personas_router
from services.control_plane.bff.personas.routes import lifecycle as personas_lifecycle
from services.control_plane.bff.personas.service import PersonaService
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.control_plane.bff.tests.rebalance_authority_test_support import (
    HEADERS as BFF_HEADERS,
    CapitalBffAuthorityHarness,
)
from services.control_plane.bff.tests.test_persona_pool_publish_real_deployment import (
    RealDeploymentTransport,
)
from services.control_plane.bff.tests.test_persona_pool_publish_route import (
    FakeRuntimeManager,
)
from services.execution.lean_runtime import pool_market_inputs as pmi
from services.execution.lean_runtime.paper_runtime import PaperRuntimeService
from services.execution.lean_runtime.paper_signal_producer import (
    CurrentArtifactStrategy,
    PaperSignalProducer,
)
from services.execution.lean_runtime.pending_signal_store import (
    InMemoryPendingSignalStore,
)
from services.execution.lean_runtime.test_current_artifact_signal import (
    _RuntimeManager,
    _Telemetry,
    _binding as _runtime_signal_binding,
    _identity as _runtime_identity,
    _runtime_binding,
)
from services.execution.lean_runtime.test_expression_inputs import (
    _pool as _expression_pool,
    _summary as _expression_summary,
)
from services.execution.lean_runtime.test_portfolio_target_positions import (
    cash_candidates,
    production_inputs,
)
from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.persona.persona_cycle_controller import (
    CycleOwners,
    PersonaCycleController,
)
from services.persona.harness_cycle import HarnessLoop
from services.persona.lesson_cycle import LessonCycle
from services.persona.pool_autonomy_cycle import (
    HttpPoolCyclePorts,
    PoolAutonomyCycle,
    governed_dataset_loader,
)
from services.rankings.snapshots import snapshot_record
from services.registry import portfolio_envelope
from services.registry.portfolio_envelope import build_portfolio_envelope
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.registry.test_candidate_pool import recorded_market, screen_artifact
from services.registry.test_strategy_artifact import _artifact_with_expression_policy
from services.research.research_demand import ResearchDemandStore
from services.research.tests.test_pool_admission import (
    entries_and_members,
    recorded_dataset,
)
from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
from services.source_ingestion.routers.ingest_operations import (
    create_ingest_operations_router,
)

PERSONA_DIR = str(REPO_ROOT / "services" / "control-plane" / "persona")
TRAINING_SESSION_DIR = str(REPO_ROOT / "services" / "training-session")

TENANT = "tenant-a"
STAGE5_TENANT = "tenant-test"
PRIMARY_PERSONA = "persona-qinghe"
SECOND_PERSONA = "persona-chengchuan"
THIRD_PERSONA = "persona-hengyue"
THREE_PERSONAS = (PRIMARY_PERSONA, SECOND_PERSONA, THIRD_PERSONA)

JOINED = "2026-01-01T00:00:00+00:00"
PAPER_POOL_ID = "pool-paper-q"
Q4_RANK_TIME = datetime(2026, 11, 12, tzinfo=timezone.utc).timestamp()
Q1_CLOSE_TIME = datetime(2027, 1, 5, tzinfo=timezone.utc).timestamp()
Q2_CLOSE_TIME = datetime(2027, 4, 5, tzinfo=timezone.utc).timestamp()
EXPECTED_Q4_WEIGHTS = {
    PRIMARY_PERSONA: 0.25,
    SECOND_PERSONA: 0.15,
    THIRD_PERSONA: 0.08,
}

SCREEN_DAY = "2026-11-02"
SCREEN_NOW = SCREEN_DAY + "T10:00:00Z"
SCREEN_NEXT_DAY = "2026-11-03"
# The screen ranks the whole market by turnover and picks SCREEN_SYMBOL; the
# constant member trades only CONSTANT_SYMBOL, so it cannot produce that fill.
SCREEN_SYMBOL = "2330.TW"
CONSTANT_SYMBOL = "2317.TW"
EXPECTED_PAPER_QUANTITIES = {CONSTANT_SYMBOL: 81.0, SCREEN_SYMBOL: 8.0}

# Load the real persona evaluator agent module once.
_EVALUATOR_PATH = REPO_ROOT / "services" / "persona-evaluator-agent" / "persona_evaluator_agent.py"
_EVALUATOR_SPEC = importlib.util.spec_from_file_location(
    "isolated_e2e_persona_evaluator_agent", _EVALUATOR_PATH
)
assert _EVALUATOR_SPEC is not None and _EVALUATOR_SPEC.loader is not None
_EVALUATOR_MOD = importlib.util.module_from_spec(_EVALUATOR_SPEC)
sys.modules[_EVALUATOR_SPEC.name] = _EVALUATOR_MOD
_EVALUATOR_SPEC.loader.exec_module(_EVALUATOR_MOD)

_IMPORT_CONTEXT.__exit__(None, None, None)
_IMPORT_PATCH.undo()
assert not _IMPORT_GUARD.violations(), _IMPORT_GUARD.violations()


# ---------------------------------------------------------------------------
# Shared isolated test doubles (owner HTTP boundaries & temp SQLite store)
# ---------------------------------------------------------------------------


class _FakeConsultationOwner:
    """In-memory consultation owner HTTP boundary supporting both gated panel types."""

    def __init__(self) -> None:
        self.requests: Dict[str, Dict[str, Any]] = {}
        self.memos: Dict[str, Dict[str, Any]] = {}
        self.transcripts: List[Dict[str, Any]] = []
        self.opened_by: List[str] = []

    def factory(self, tenant_id: str | None = None, service_actor: str | None = None, **_: Any):
        owner = self

        class Client:
            def list_requests(
                self, *, target_type: str | None = None, target_id: str | None = None,
                status: str | None = None, tenant_id: str | None = None,
            ):
                return [
                    copy.deepcopy(r)
                    for r in owner.requests.values()
                    if (not target_type or r["target_type"] == target_type)
                    and (not target_id or r["target_id"] == target_id)
                    and (not status or r["status"] == status)
                    and (not tenant_id or r["tenant_id"] == tenant_id)
                ]

            def get_request(self, request_id: str, *, tenant_id: str | None = None):
                rec = owner.requests.get(request_id)
                return copy.deepcopy(rec) if rec else None

            def list_memos(self, *, request_id: str | None = None, status: str | None = None):
                return [
                    copy.deepcopy(m)
                    for m in owner.memos.values()
                    if (not request_id or m["request_id"] == request_id)
                    and (not status or m["status"] == status)
                ]

            def get_memo(self, memo_id: str):
                rec = owner.memos.get(memo_id)
                return copy.deepcopy(rec) if rec else None

            def list_transcripts(self):
                return copy.deepcopy(owner.transcripts)

            def open_persona_panel(
                self, requirement: Any, *, persona_id: str, trace_id: str,
                task: str | None = None, evidence_refs: List[str] | None = None,
                request_id: str | None = None, tenant_id: str | None = None,
            ):
                assert requirement.initiator_persona_id == persona_id
                assert service_actor == f"persona:{persona_id}"
                assert request_id not in owner.requests, f"duplicate consultation {request_id}"
                owner.opened_by.append(service_actor)
                owner.requests[request_id] = {
                    "request_id": request_id,
                    "tenant_id": tenant_id,
                    "status": "submitted",
                    "from_persona_id": persona_id,
                    "target_type": requirement.decision_type,
                    "target_id": requirement.decision_id,
                    "metadata": {"panel": requirement.to_panel_metadata()},
                    "trace_id": trace_id,
                }
                return {"request_id": request_id}

        return Client()

    def approve_open(
        self, target_type: str | None = None, request_id: str | None = None
    ) -> List[str]:
        approved_memos: List[str] = []
        for req in self.requests.values():
            if req["status"] == "published":
                continue
            if target_type and req["target_type"] != target_type:
                continue
            if request_id and req["request_id"] != request_id:
                continue
            participants = req["metadata"]["panel"]["participants"]
            self.transcripts.append({
                "request_id": req["request_id"],
                "events": [
                    {
                        "actor": {"actor_type": "persona", "actor_id": p["persona_id"]},
                        "event_type": "persona_contribution",
                        "content": {"recommendation": "approve"},
                        "evidence_refs": ["review:" + p["persona_id"]],
                    }
                    for p in participants
                ],
            })
            req["status"] = "published"
            memo_id = "memo-" + req["request_id"]
            self.memos[memo_id] = {
                "memo_id": memo_id,
                "request_id": req["request_id"],
                "status": "published",
                "target_type": req["target_type"],
                "target_id": req["target_id"],
                "recommendation": "approve",
            }
            approved_memos.append(memo_id)
        return approved_memos


class _SqliteRankingStore:
    """Temporary SQLite store for admitted ranking snapshots."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS ranking_snapshots ("
                "snapshot_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            self._conn.commit()

    def create_ranking_snapshot(self, record: Any) -> Any:
        payload = json.dumps(record.to_canonical_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO ranking_snapshots (snapshot_id, payload) VALUES (?, ?)",
                (record.ranking_snapshot_id, payload),
            )
            self._conn.commit()
        return record

    def get_ranking_snapshot(self, snapshot_id: str) -> Dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM ranking_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM ranking_snapshots").fetchone()
        return int(row[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class _LocalHarnessOwner:
    """In-memory harness state: nothing is persisted and no persona owner is called."""

    adoption = SimpleNamespace(consultation_factory=None)

    def read(self, persona_id: str) -> Dict[str, Any]:
        return {"active_version": None, "patches": {}}


def _forbidden_http(method: str, url: str, *_: Any):
    raise AssertionError(f"external owner call attempted: {method} {url}")


class _StubOwners(CycleOwners):
    """Real CycleOwners.risk; Observe reads the real pool store and supplied books."""

    def __init__(self, pool_store: Any, books: Dict[str, Dict[str, Any]], observations: List[Dict[str, Any]]):
        super().__init__(None, pool_store, env={})
        self.books = books
        self.observations = observations

    def observe(self, persona: Any, *, since: str | None = None) -> Dict[str, Any]:
        pool = self.pool_store.current(persona["persona_id"], persona["tenant_id"])
        live = {m["artifact_ref"] for m in pool["members"] if m["stage"] != "removed"}
        books = {ref: b for ref, b in self.books.items() if ref in live}
        return {
            "pool": pool,
            "pool_health": self.pool_store.health(
                persona["persona_id"], persona["tenant_id"], books, self.observations
            ),
            "books": books,
            "observations": self.observations,
            "unavailable": [],
            "telemetry_refs": [],
            "incident_refs": [],
            "human_feedback_refs": [],
            "harness_version": 1,
        }


def _healthy_dates(count: int = 30) -> List[str]:
    start = date(2026, 9, 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def _make_book(checksum: str, dates: List[str], returns: List[float], source_ref: str = "isolated:virtual-book") -> Dict[str, Any]:
    assert len(dates) == len(returns)
    return {
        "checksum": checksum,
        "source_ref": source_ref,
        "since_inception": True,
        "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
        "dates": list(dates),
        "returns": list(returns),
    }


def _make_observations(dates: List[str], gross_notional: float = 20.0, gross_limit: float = 100.0) -> List[Dict[str, Any]]:
    return [
        {
            "date": d,
            "source_ref": "isolated:risk-owner",
            "gross_notional": gross_notional,
            "gross_limit": gross_limit,
            "drawdown": 0.01,
            "drawdown_limit": 0.10,
        }
        for d in dates[-20:]
    ]


def _prepare_registry_entry(
    raw_entry: Dict[str, Any], *, ref: str, tenant: str = TENANT,
    spec_id: str | None = None, make_always_long: bool = False,
) -> Dict[str, Any]:
    """Build a coherent approved registry entry accepted by both pool store and publisher."""
    entry = copy.deepcopy(raw_entry)
    artifact = entry["metadata"]["strategy_artifact"]
    artifact["artifact_id"] = ref
    if make_always_long:
        artifact["strategy_logic"].update(positive_action="BUY", non_positive_action="BUY")
        artifact["parameters"]["zero_momentum_action"] = "BUY"
    checksum = strategy_artifact_checksum(artifact)
    entry["registry_id"] = ref
    entry["version"] = str(artifact["version"])
    entry["artifact_type"] = "execution_bundle"
    entry["strategy_id"] = artifact["strategy_id"]
    entry["artifact_state"] = "approved"
    entry["owner_tenant"] = tenant
    entry["checksum"] = checksum
    entry["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = checksum
    entry["metadata"] = {
        **(entry.get("metadata") or {}),
        "tenant_id": tenant,
        "persona_id": PRIMARY_PERSONA,
        "strategy_artifact": artifact,
    }
    lineage = dict(entry.get("lineage") or {})
    if spec_id:
        lineage["source_strategy_spec_id"] = spec_id
    else:
        lineage.pop("source_strategy_spec_id", None)
    entry["lineage"] = lineage
    return entry


def _build_pool_lifecycle_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Wire real PersonaCycleController, PoolStore, DemandStore, Publisher, Coordinator, DeploymentPlanner & BFF."""
    monkeypatch.setenv("BFF_DATA_DIR", str(tmp_path / "bff_data"))
    monkeypatch.syspath_prepend(PERSONA_DIR)
    monkeypatch.syspath_prepend(TRAINING_SESSION_DIR)

    from services.control_plane.persona.persona_strategy_pool import (
        AppendPoolVersionRequest,
        PersonaStrategyPoolStore,
        PoolMember,
    )

    dataset = recorded_dataset()
    entries, one, two = entries_and_members()
    current_entry = _prepare_registry_entry(
        entries[two["artifact_ref"]], ref="current", tenant=TENANT, spec_id=None
    )
    candidate_entry = _prepare_registry_entry(
        entries[one["artifact_ref"]],
        ref="candidate",
        tenant=TENANT,
        spec_id="spec-isolated-001",
        make_always_long=True,
    )
    # Give current and candidate distinct strategy_id so family exclusion on
    # removal is unambiguous and verifiable.
    current_entry["metadata"]["strategy_artifact"]["strategy_id"] = "strat-tw-incumbent-family"
    current_entry["strategy_id"] = "strat-tw-incumbent-family"
    current_entry["checksum"] = strategy_artifact_checksum(current_entry["metadata"]["strategy_artifact"])
    current_entry["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = current_entry["checksum"]

    candidate_entry["metadata"]["strategy_artifact"]["strategy_id"] = "strat-tw-trial-family"
    candidate_entry["strategy_id"] = "strat-tw-trial-family"
    candidate_entry["checksum"] = strategy_artifact_checksum(candidate_entry["metadata"]["strategy_artifact"])
    candidate_entry["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = candidate_entry["checksum"]

    # Also build a same-family candidate to verify tried_family exclusion after removal.
    same_family_entry = _prepare_registry_entry(
        entries[one["artifact_ref"]],
        ref="same-family-candidate",
        tenant=TENANT,
        spec_id="spec-isolated-same-fam",
        make_always_long=True,
    )
    same_family_entry["metadata"]["strategy_artifact"]["strategy_id"] = "strat-tw-incumbent-family"
    same_family_entry["strategy_id"] = "strat-tw-incumbent-family"
    same_family_entry["checksum"] = strategy_artifact_checksum(same_family_entry["metadata"]["strategy_artifact"])
    same_family_entry["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = same_family_entry["checksum"]

    registry: Dict[str, Dict[str, Any]] = {
        "current": current_entry,
        "candidate": candidate_entry,
        "same-family-candidate": same_family_entry,
    }

    # Real runtime manager fake (single-runtime guard: deploy rejects duplicate active bindings)
    runtime = FakeRuntimeManager()
    transport = RealDeploymentTransport(runtime, tmp_path / "plans.json")
    prov_store = TrackingStore()
    prov_payload = {
        "name": "Qinghe",
        "requested_by": "operator-a",
        "mandate": "Paper-only Taiwan momentum autonomy",
        "traits": {"risk_appetite": "low"},
        "budget": 25000,
        "risk": "low",
        "profile_mapping_approval_id": "apv-test-fixture-pool-policy",
    }
    prov_record, created = prov_store.reserve(
        tenant_id=TENANT,
        idempotency_key="create-persona-qinghe",
        request_hash="sha256:qinghe-isolated-e2e",
        normalized_name="qinghe",
        persona_id=PRIMARY_PERSONA,
        request_payload=prov_payload,
    )
    assert created
    coordinator = PersonaProvisioningCoordinator(
        store=prov_store,
        transport=transport,
        schedule_registrar=lambda pid, pool_id, bid, **_: {
            "persona_id": pid,
            "capital_pool_id": pool_id,
            "binding_id": bid,
            "mode": "gateway_rpc",
            "registered": [{"workflow_id": FIRST_EVALUATION_WORKFLOW_ID, "job_id": "cron-first-eval"}],
            "skipped": [],
            "failed": [],
        },
        lease_owner="isolated-e2e-worker",
        actor_id="pantheon-persona-provisioner",
        runtime_binding_reader=runtime.reader,
        risk_policy_drafter=_fake_risk_officer_drafter,
    )
    coordinator.coordinate(prov_record)
    ids = deterministic_provisioning_ids(prov_record)
    assert runtime.calls == ["deploy"]
    boot_binding = next(b for b in runtime.bindings.values() if b["status"] == "active")

    for rid, entry in registry.items():
        transport.objects[("registry", f"/api/registry/strategy-artifacts/{rid}")] = {
            "entry": copy.deepcopy(entry),
            "deployment_stage": "none",
        }

    # Temp-file backed PersonaStrategyPoolStore
    pool_store = PersonaStrategyPoolStore(
        AtomicJsonRecordStore(tmp_path / "pools.json"),
        registry_reader=lambda rid, tenant: copy.deepcopy(registry[rid]),
        owner_lister=lambda pid, tenant: [],
        market_boundary_provider=lambda: SimpleNamespace(
            snapshot_id="gmd-isolated-2026-12-26",
            as_of="2026-12-26T00:00:00+00:00",
            symbols=("2330.TW", "2317.TW", "0050.TW"),
        ),
    )
    pool_store.append(
        PRIMARY_PERSONA,
        TENANT,
        AppendPoolVersionRequest(
            expected_version=0,
            change_reason="seed isolated incumbent member",
            members=[
                PoolMember(
                    artifact_ref="current",
                    checksum=current_entry["checksum"],
                    stage="active",
                    risk_weight=0.5,
                    baseline_ref=current_entry["approval_decision_id"],
                    joined_at=JOINED,
                )
            ],
        ),
        actor_id="isolated-fixture",
    )

    # Temp-file backed PersonaPoolPublisher mounted behind real BFF router
    publisher = PersonaPoolPublisher(
        coordinator=coordinator,
        pool_store=pool_store,
        records=AtomicJsonRecordStore(tmp_path / "publish_records.json"),
    )
    read_store = create_in_memory_read_surface_ports()
    command_store = CommandStore(str(tmp_path / "commands.jsonl"))
    persona_service = PersonaService(
        write_owner=read_store,
        read_store=read_store,
        ranking_write_owner=read_store,
        command_store=command_store,
    )
    bff_app = FastAPI()

    @bff_app.exception_handler(StarletteHTTPException)
    async def _http_err(request, exc):
        detail = exc.detail
        if isinstance(detail, dict) and "error" in detail:
            return JSONResponse(status_code=exc.status_code, content=detail)
        return JSONResponse(status_code=exc.status_code, content={"error": {"message": str(detail)}})

    def _identity(authorization, mfa_token=None, session_cookie=None):
        return OperatorIdentity(
            operator_id="operator-a",
            roles=["operator"],
            mfa_verified=False,
            claims={"sub": "operator-a", "tenant_id": TENANT, "roles": ["operator"]},
            token_kind="structured",
        )

    bff_app.include_router(
        create_personas_router(
            service=persona_service,
            get_read_store=lambda: read_store,
            get_command_store=lambda: command_store,
            extract_identity_fn=_identity,
        )
    )
    monkeypatch.setattr(personas_lifecycle, "_pool_publisher", lambda authorization: publisher)
    monkeypatch.setattr(personas_lifecycle, "_ensure_persona_exists", lambda *a, **k: None)
    bff_client = TestClient(bff_app)

    # Real ResearchDemandStore backed by temp JSON file
    clock = [datetime.now(timezone.utc) - timedelta(days=1)]
    demands = ResearchDemandStore(tmp_path / "demands.json", now=lambda: clock[0])
    memory: List[Dict[str, Any]] = []
    supply: List[Dict[str, Any]] = []
    http_log: List[tuple[str, str, str]] = []

    def owner_transport(method: str, service: str, path: str, tenant: str, body: Any = None):
        http_log.append((method, service, path))
        assert tenant == TENANT
        if service == "research" and path.endswith("/persona-demands"):
            return demands.open(tenant, body)
        if service == "research" and path.endswith("/persona-demands/reconcile"):
            return {"demands": demands.reconcile(tenant, body["persona_id"], body["members"])}
        if service == "research" and "alpha-replication" in path:
            return list(supply)
        if service == "registry" and path.endswith("/entries") and "/strategies/" in path:
            strategy_id = path.split("/")[4]
            return [
                {"entry": copy.deepcopy(e), "deployment_stage": None}
                for e in registry.values()
                if e["metadata"]["strategy_artifact"]["strategy_id"] == strategy_id
            ]
        if service == "registry":
            rid = path.rsplit("/", 1)[1]
            return {"entry": copy.deepcopy(registry[rid])}
        if service == "memory" and method == "POST":
            memory.append(body)
            return {"created": True}
        if service == "memory":
            return {"entries": [{"content": {"tags": m["tags"]}} for m in memory]}
        if service == "bff" and method == "GET" and path.endswith("/publish-history"):
            resp = bff_client.get(path, headers={"Authorization": "Bearer operator-a"})
            assert resp.status_code == 200, resp.text
            return resp.json()
        if service == "bff" and method == "POST" and path.endswith("/publish"):
            # Publish synchronously inside the isolated harness so the binding
            # move is immediately confirmed in the same step.
            payload = dict(body or {})
            payload["defer_confirmation"] = False
            resp = bff_client.post(path, json=payload, headers={"Authorization": "Bearer operator-a"})
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json()
        if service == "evolution" and method == "GET" and "/api/evolution/proposals" in path:
            return []
        raise AssertionError(f"unexpected transport call: {(method, service, path)}")

    # Patch evaluation authority to return the recorded TWSE dataset (no hosted read).
    authority = importlib.import_module("evaluation_authority")
    monkeypatch.setattr(
        authority,
        "load_evaluation_authority",
        lambda *a, **k: SimpleNamespace(vectorbt_dataset=dataset),
    )
    consult = _FakeConsultationOwner()
    import services.consultation.client as consultation_client
    monkeypatch.setattr(consultation_client, "ConsultationServiceClient", consult.factory)

    dates = _healthy_dates(30)
    books: Dict[str, Dict[str, Any]] = {
        "current": _make_book(current_entry["checksum"], dates, [0.001] * (len(dates) - 1) + [-0.055]),
        "candidate": _make_book(candidate_entry["checksum"], dates, [0.003, -0.0004] * 15),
    }
    observations = _make_observations(dates, gross_notional=20.0, gross_limit=100.0)

    env_cfg = {
        "PERSONA_POOL_CANONICAL_DATASET_PATH": "/isolated/recorded-dataset.json",
        "PERSONA_POOL_THRESHOLD_POLICY_PATH": "/isolated/threshold-policy.json",
    }
    ports = HttpPoolCyclePorts(
        owner_transport,
        pool_store=pool_store,
        dataset_loader=governed_dataset_loader(env_cfg),
        env=env_cfg,
    )
    owners = _StubOwners(pool_store, books, observations)
    controller = PersonaCycleController(
        None,
        owners,
        store_path=tmp_path / "packets.jsonl",
        turn_runner=lambda *a: SimpleNamespace(status="error", persona_id=PRIMARY_PERSONA, decision="", to_dict=lambda: {}),
        pool_cycle=PoolAutonomyCycle(ports),
        harness_loop=HarnessLoop(_LocalHarnessOwner()),
        lesson_cycle=LessonCycle(
            turn_runner=lambda *a, **k: SimpleNamespace(status="error"),
            memory_url="", persona_url="", env={}, http=_forbidden_http,
        ),
    )
    persona = {
        "persona_id": PRIMARY_PERSONA,
        "tenant_id": TENANT,
        "lifecycle_state": "paper_owner",
        "name": "Qinghe",
        "mandate": "Taiwan momentum",
        "required_data_sources": ["tw-margin-balance"],
    }
    day_counter = [0]

    def run_day() -> Dict[str, Any]:
        day_counter[0] += 1
        n = day_counter[0]
        return controller.consume_run(
            persona,
            "job-isolated-e2e",
            {
                "runId": f"run-isolated-{n}",
                "runAtMs": 1794477600000 + n * 86400000,
                "jobId": "job-isolated-e2e",
                "status": "ok",
            },
        )

    return {
        "tmp_path": tmp_path,
        "dataset": dataset,
        "registry": registry,
        "current_entry": current_entry,
        "candidate_entry": candidate_entry,
        "same_family_entry": same_family_entry,
        "pool_store": pool_store,
        "publisher": publisher,
        "runtime": runtime,
        "transport": transport,
        "boot_binding": boot_binding,
        "ids": ids,
        "bff_client": bff_client,
        "demands": demands,
        "clock": clock,
        "memory": memory,
        "supply": supply,
        "http_log": http_log,
        "consult": consult,
        "owners": owners,
        "books": books,
        "dates": dates,
        "observations": observations,
        "controller": controller,
        "persona": persona,
        "run_day": run_day,
    }


def _add_candidate_supply(env: Dict[str, Any], entry: Dict[str, Any], spec_id: str) -> None:
    artifact = entry["metadata"]["strategy_artifact"]
    row = {
        "tenant_id": TENANT,
        "strategy_spec_id": spec_id,
        "strategy_id": artifact["strategy_id"],
        "spec_version": str(artifact["version"]),
        "checksum": entry["checksum"],
        "status": "completed",
        "admission_status": "admitted",
        "queue_status": "completed",
        "admission": {
            "tenant_id": TENANT,
            "strategy_spec_id": spec_id,
            "strategy_id": artifact["strategy_id"],
            "checksum": entry["checksum"],
            "status": "admitted",
        },
        "queue": {
            "tenant_id": TENANT,
            "strategy_spec_id": spec_id,
            "strategy_id": artifact["strategy_id"],
            "checksum": entry["checksum"],
            "status": "completed",
        },
    }
    env["supply"].append(row)


def _live_bindings(runtime: FakeRuntimeManager) -> List[Dict[str, Any]]:
    return [b for b in runtime.bindings.values() if b["status"] == "active"]


# ---------------------------------------------------------------------------
# Stage implementations (called by pytest and reusable for JSON evidence)
# ---------------------------------------------------------------------------


def _run_stage1(env: Dict[str, Any]) -> Dict[str, Any]:
    pkt1 = env["run_day"]()
    cycle1 = pkt1["pool_autonomy"]
    assert cycle1["status"] == "completed", cycle1
    assert "low_risk_budget_utilisation" in cycle1["observe"]["health"]["demand_reasons"]
    assert cycle1["orient"]["short_measures"] == ["gross_utilisation"]
    assert cycle1["decide"]["kind"] == "open_demand"
    assert cycle1["decide"]["short_measure"] == "gross_utilisation"
    assert pkt1["act"]["live_capital_side_effects"] is False
    assert cycle1["act"]["paper_only"] is True

    open_demands = env["demands"].list(TENANT, PRIMARY_PERSONA, "open")
    assert len(open_demands) == 1
    demand = open_demands[0]
    assert demand["short_measure"] == "gross_utilisation"
    assert demand["mandate"] == "Taiwan momentum"
    assert demand["missing_datasets"] == ["tw-margin-balance"]
    assert demand["tried_families"] == ["strat-tw-incumbent-family"]
    assert demand["evidence_ref"].startswith("ooda://")
    assert cycle1["act"]["receipts"][0]["demand_id"] == demand["demand_id"]

    # Repeat cycle with no candidate: must not duplicate the open demand.
    pkt_repeat = env["run_day"]()
    cycle_repeat = pkt_repeat["pool_autonomy"]
    assert cycle_repeat["decide"]["kind"] == "no_action"
    assert len(env["demands"].list(TENANT, PRIMARY_PERSONA, "open")) == 1

    return {
        "status": "passed",
        "persona_id": PRIMARY_PERSONA,
        "short_measures": cycle1["orient"]["short_measures"],
        "demand_reasons": cycle1["observe"]["health"]["demand_reasons"],
        "gross_utilisation": round(cycle1["observe"]["health"]["gross_utilisation"]["value"], 4),
        "decision_kind": cycle1["decide"]["kind"],
        "demand_id": demand["demand_id"],
        "open_demand_count_after_repeat": len(env["demands"].list(TENANT, PRIMARY_PERSONA, "open")),
        "repeat_decision_kind": cycle_repeat["decide"]["kind"],
        "paper_only": cycle1["act"]["paper_only"],
        "live_capital_side_effects": pkt1["act"]["live_capital_side_effects"],
    }


def _run_stage2(env: Dict[str, Any]) -> Dict[str, Any]:
    _add_candidate_supply(env, env["candidate_entry"], "spec-isolated-001")
    env["clock"][0] = datetime.now(timezone.utc) - timedelta(seconds=5)

    # Day A: opens trial_admission consultation; must not admit in the same cycle.
    pkt_open = env["run_day"]()
    cycle_open = pkt_open["pool_autonomy"]
    assert cycle_open["decide"]["kind"] == "admit_trial", cycle_open["decide"]
    assert cycle_open["decide"]["candidate_ref"] == "candidate"
    consult_receipt = cycle_open["act"]["receipts"][0]
    assert consult_receipt["route"] == "consultation:trial_admission"
    assert consult_receipt["status"] == "consultation_opened", consult_receipt
    assert "admission_pending" in cycle_open["learn"]["memory_entries"]
    assert not any(
        m["artifact_ref"] == "candidate"
        for m in env["pool_store"].current(PRIMARY_PERSONA, TENANT)["members"]
    )

    # Approve trial_admission memo -> next cycle admits candidate as trial & opens
    # envelope_publication consultation (because live membership changed).
    trial_memos = env["consult"].approve_open(target_type="trial_admission")
    assert len(trial_memos) == 1
    pkt_admit = env["run_day"]()
    cycle_admit = pkt_admit["pool_autonomy"]
    admit_receipt = next(
        r for r in cycle_admit["act"]["receipts"] if r.get("route") == "persona:strategy-pool/decisions"
    )
    assert admit_receipt["status"] == "applied", admit_receipt
    assert admit_receipt["consultation_memo_id"] == trial_memos[0]

    pool_after_admit = env["pool_store"].current(PRIMARY_PERSONA, TENANT)
    members_by_ref = {m["artifact_ref"]: m for m in pool_after_admit["members"]}
    assert members_by_ref["candidate"]["stage"] == "trial"
    assert members_by_ref["candidate"]["risk_weight"] <= 0.10
    assert cycle_admit["act"]["publication"]["status"] == "consultation_opened"

    # Next cycle runs CycleOwners.risk, which promotes the 30-day healthy trial
    # candidate to active (v7), changing membership_digest and opening an
    # envelope_publication consultation for the active 2-member pool.
    pkt_promoted = env["run_day"]()
    promoted_pub = pkt_promoted["pool_autonomy"]["act"]["publication"]
    assert promoted_pub["status"] == "consultation_opened", promoted_pub
    pub_req_id = promoted_pub["request_id"]
    pub_memos = env["consult"].approve_open(
        target_type="envelope_publication", request_id=pub_req_id
    )
    assert len(pub_memos) == 1
    pkt_pub = env["run_day"]()
    cycle_pub = pkt_pub["pool_autonomy"]
    pub = cycle_pub["act"]["publication"]
    assert pub["status"] == "published", pub
    assert pub["consultation_memo_id"] == pub_memos[0]

    # Verify single-runtime continuity: bootstrap deploy + forward replace only.
    runtime = env["runtime"]
    assert runtime.calls[0] == "deploy"
    assert runtime.calls[1:] == ["replace"]
    live = _live_bindings(runtime)
    assert len(live) == 1
    active = live[0]
    boot = env["boot_binding"]
    assert active["runtime_id"] == boot["runtime_id"]
    assert active["capital_pool_id"] == boot["capital_pool_id"] == env["ids"].capital_pool_id
    assert active["persona_capital_binding_id"] == env["ids"].persona_capital_binding_id
    assert active["artifact_id"] == pub["envelope_artifact_id"]
    assert active["metadata"]["replacement_kind"] == "forward"
    assert runtime.bindings[boot["binding_id"]]["status"] == "retired"

    # Verify envelope registry artifact pins both members with exact checksums & joined_at.
    env_entry = env["transport"].objects[
        ("registry", f"/api/registry/strategy-artifacts/{pub['envelope_artifact_id']}")
    ]["entry"]
    assert env_entry["artifact_state"] == "approved"
    pinned = {
        m["member_id"]: m
        for m in env_entry["metadata"]["strategy_artifact"]["strategy_logic"]["members"]
    }
    assert set(pinned) == {"current", "candidate"}
    for ref, pin in pinned.items():
        assert pin["checksum"] == env["registry"][ref]["checksum"]
        assert pin["version"] == env["registry"][ref]["version"]
        assert pin.get("joined_at")

    all_demands = env["demands"].list(TENANT, PRIMARY_PERSONA)
    assert all_demands and all(d["status"] == "satisfied" for d in all_demands)
    assert len(env["transport"].real_plan_calls) >= 1

    return {
        "status": "passed",
        "trial_admission_memo_id": trial_memos[0],
        "envelope_publication_memo_id": pub_memos[0],
        "admitted_pool_version": pool_after_admit["pool_version"],
        "trial_risk_weight": round(members_by_ref["candidate"]["risk_weight"], 6),
        "envelope_artifact_id": pub["envelope_artifact_id"],
        "runtime_calls": list(runtime.calls),
        "active_binding_count": len(live),
        "replacement_kind": active["metadata"]["replacement_kind"],
        "demand_statuses": [d["status"] for d in all_demands],
    }


def _run_stage3(env: Dict[str, Any]) -> Dict[str, Any]:
    dates = env["dates"]
    pool_before = env["pool_store"].current(PRIMARY_PERSONA, TENANT)
    weight_before = {m["artifact_ref"]: m["risk_weight"] for m in pool_before["members"] if m["stage"] != "removed"}
    calls_before_3a = len(env["runtime"].calls)

    # Phase 3a: Moderate decay (-6% drop => drawdown in [0.05, 0.10)) on candidate => re-weight haircut.
    env["books"]["candidate"] = _make_book(
        env["candidate_entry"]["checksum"],
        dates,
        [0.001] * (len(dates) - 1) + [-0.06],
    )
    pkt_reweight = env["run_day"]()
    cycle_reweight = pkt_reweight["pool_autonomy"]
    pool_3a = env["pool_store"].current(PRIMARY_PERSONA, TENANT)
    members_3a = {m["artifact_ref"]: m for m in pool_3a["members"]}
    assert members_3a["candidate"]["stage"] != "removed"
    assert members_3a["candidate"]["risk_weight"] <= weight_before["candidate"] * 0.5 + 1e-9
    assert sum(m["risk_weight"] for m in pool_3a["members"] if m["stage"] != "removed") < 1.0
    # Find the risk decision that applied the drawdown cap to candidate.
    versions = env["pool_store"].versions(PRIMARY_PERSONA, TENANT)
    haircut_version = next(
        v for v in reversed(versions)
        if (v.get("decision") or {}).get("action") == "reweight"
        and ((v["decision"].get("member_statistics") or {}).get("candidate") or {}).get("drawdown_cap") is not None
    )
    haircut_cap = haircut_version["decision"]["member_statistics"]["candidate"]["drawdown_cap"]
    # Pure weight change beyond tolerance publishes without opening a membership consultation.
    pub_3a = cycle_reweight["act"]["publication"]
    assert pub_3a["status"] == "published", pub_3a
    assert "consultation_memo_id" not in pub_3a
    assert env["runtime"].calls[calls_before_3a:] == ["replace"]
    assert len(_live_bindings(env["runtime"])) == 1

    # Phase 3b: Severe decay (-12% drop => drawdown >= 0.10) on current => removal + memory writeback + republish.
    env["books"]["current"] = _make_book(
        env["current_entry"]["checksum"],
        dates,
        [0.001] * (len(dates) - 1) + [-0.12],
    )
    # Offer a same-family candidate to prove the removed family is excluded once learned.
    _add_candidate_supply(env, env["same_family_entry"], "spec-isolated-same-fam")
    pkt_remove = env["run_day"]()
    cycle_remove = pkt_remove["pool_autonomy"]
    pool_3b = env["pool_store"].current(PRIMARY_PERSONA, TENANT)
    members_3b = {m["artifact_ref"]: m for m in pool_3b["members"]}
    assert members_3b["current"]["stage"] == "removed"
    assert members_3b["current"]["risk_weight"] == 0.0
    assert members_3b["current"]["removal_reason"] == "own_high_water_drawdown"
    assert "strat-tw-incumbent-family" in cycle_remove["orient"]["tried_families"]
    assert "strat-tw-incumbent-family" in cycle_remove["learn"]["tried_families"]
    assert cycle_remove["decide"]["kind"] != "admit_trial"
    assert any(
        "removed" in e.get("tags", [])
        and "tried_family:strat-tw-incumbent-family" in e.get("tags", [])
        for e in env["memory"]
    )
    # Membership change (removal) opens an envelope_publication consultation.
    assert cycle_remove["act"]["publication"]["status"] == "consultation_opened"
    removal_req_id = cycle_remove["act"]["publication"]["request_id"]
    removal_memos = env["consult"].approve_open(
        target_type="envelope_publication", request_id=removal_req_id
    )
    assert len(removal_memos) == 1
    calls_before_pub3b = len(env["runtime"].calls)
    pkt_pub3b = env["run_day"]()
    pub_3b = pkt_pub3b["pool_autonomy"]["act"]["publication"]
    assert pub_3b["status"] == "published", pub_3b
    assert pub_3b["consultation_memo_id"] == removal_memos[0]
    assert env["runtime"].calls[calls_before_pub3b:] == ["replace"]
    assert len(_live_bindings(env["runtime"])) == 1
    env_entry_3b = env["transport"].objects[
        ("registry", f"/api/registry/strategy-artifacts/{pub_3b['envelope_artifact_id']}")
    ]["entry"]
    pinned_3b = {
        m["member_id"]
        for m in env_entry_3b["metadata"]["strategy_artifact"]["strategy_logic"]["members"]
    }
    assert pinned_3b == {"candidate"}

    return {
        "status": "passed",
        "haircut_member": "candidate",
        "weight_before_haircut": round(weight_before["candidate"], 6),
        "weight_after_haircut": round(members_3a["candidate"]["risk_weight"], 6),
        "drawdown_cap": round(haircut_cap, 6),
        "haircut_publish_status": pub_3a["status"],
        "removed_member": "current",
        "removal_reason": members_3b["current"]["removal_reason"],
        "tried_families_learned": list(cycle_remove["learn"]["tried_families"]),
        "same_family_candidate_excluded": (
            "same-family-candidate" not in members_3b
            and cycle_remove["decide"]["kind"] != "admit_trial"
        ),
        "removal_publish_memo_id": removal_memos[0],
        "removal_publish_status": pub_3b["status"],
        "surviving_envelope_members": sorted(pinned_3b),
        "total_runtime_calls": list(env["runtime"].calls),
        "active_binding_count": len(_live_bindings(env["runtime"])),
    }


def _store_recorded_market(root: Path) -> None:
    market = recorded_market()
    for symbol, payload in market["symbols"].items():
        for bar in payload["bars"]:
            day = bar["event_time"][:10]
            path = root / "normalized" / "tw_price_daily" / f"date={day}" / "run-1.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "date": day,
                "symbol_canonical": symbol,
                "symbol": symbol[:4],
                "venue": "TWSE",
                "close": bar["close"],
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "volume": bar["volume"],
                "value": bar["traded_value"],
                "available_time": bar["available_time"],
            }
            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "source_id": f"s-{symbol}-{day}",
                            "dataset": "tw_price_daily",
                            "metadata": {"normalized_row": row, "available_time": bar["available_time"]},
                        }
                    )
                    + "\n"
                )


def _screened_pool_artifact() -> Dict[str, Any]:
    screened = screen_artifact()
    screened["parameters"]["symbols"] = [SCREEN_SYMBOL]
    constant = _artifact_with_expression_policy()
    constant["parameters"].update(
        symbols=[CONSTANT_SYMBOL],
        market="TW",
        data_source=screened["parameters"]["data_source"],
    )
    constant["mutation_surface"]["immutable_parameters"].append("market")
    constant["strategy_logic"].update(positive_action="SELL", non_positive_action="BUY")
    constant["parameters"]["zero_momentum_action"] = "BUY"
    artifact = build_portfolio_envelope(
        artifact_id="screened-pool-isolated-e2e",
        strategy_id="screened-pool-isolated-e2e",
        version="1.0.0",
        members=[
            {"member_id": "screen", "artifact": screened, "risk_weight": 0.5},
            {"member_id": "constant", "artifact": constant, "risk_weight": 0.5},
        ],
    )
    artifact["expression_policy"]["parameters"]["notional_fraction_at_full_strength"] = 0.2
    return artifact


def _neutralize_screen(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Negative control: keep the screen snapshots but turn every signal into FLAT/0."""
    real = portfolio_envelope.screened_member_history
    neutralized: List[str] = []

    def flat(artifact, market, decision_time):
        views = real(artifact, market, decision_time)
        for symbol, view in views.items():
            view.update(direction="FLAT", strength=0.0)
            neutralized.append(symbol)
        return views

    monkeypatch.setattr(portfolio_envelope, "screened_member_history", flat)
    return neutralized


def _run_stage4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    source_root = tmp_path / "source_store"
    _store_recorded_market(source_root)
    snapshot_store = LatestMarketSnapshotStore(tmp_path / "source_latest.jsonl")
    app = FastAPI()
    app.include_router(
        create_ingest_operations_router(
            SimpleNamespace(
                latest_market_snapshot_store=snapshot_store,
                MARKET_DATA_STORAGE_ROOT=source_root,
            )
        )
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, "loopback source router failed to start"
        port = server.servers[0].sockets[0].getsockname()[1]
        _GUARDS[-1].loopback_ports.add(port)
        monkeypatch.setenv("PANTHEON_SOURCE_INGEST_URL", f"http://127.0.0.1:{port}")

        calls: List[int] = []
        real_fetch = pmi.fetch_candidate_pool_market
        monkeypatch.setattr(
            pmi,
            "fetch_candidate_pool_market",
            lambda *a, **k: (calls.append(1), real_fetch(*a, **k))[1],
        )

        artifact = _screened_pool_artifact()
        binding = _runtime_signal_binding(artifact, binding_id="rb-screen-e2e", include_market_input=False)
        binding["symbol"] = None
        binding["capital_pool_id"] = "pool-1"
        binding["market_data_policy"] = {
            "owner": "source-ingest",
            "contract": "latest_stored_normalized",
            "minimum_closes": 2,
            "max_age_seconds": 86400,
        }

        strategy = CurrentArtifactStrategy(
            expression_layer=True,
            expression_inputs=production_inputs(_expression_summary()),
            candidates_builder=cash_candidates,
        )
        store = InMemoryPendingSignalStore()
        telemetry = _Telemetry()

        def open_reader(symbol: str, session_date: str, now: Any):
            if session_date != SCREEN_NEXT_DAY:
                return []
            return [
                {
                    "symbol": symbol,
                    "bar_start": f"{session_date}T09:00:00+08:00",
                    "bar_frequency": "1d",
                    "bar_availability_ts": f"{session_date}T16:00:00+08:00",
                    "open": 101.0,
                }
            ]

        producer = PaperSignalProducer(lambda _: store, strategy, daily_bar_reader=open_reader)
        lifecycle_path = tmp_path / "paper_lifecycle.json"
        service = PaperRuntimeService(
            store=store,
            identity=_runtime_identity(binding),
            runtime_manager_client=_RuntimeManager(_runtime_binding(binding)),
            telemetry_emitter=telemetry,
            lifecycle_outbox_path=lifecycle_path,
            capital_pool_reader=lambda _: _expression_pool(),
        )
        service._algo._in_process_broker = True
        service._algo.Time = datetime.fromisoformat(SCREEN_DAY + "T10:00:00+00:00")

        # Day 1 close: parks the screened daily decision for next-session open.
        day1_count = producer.produce(binding, SCREEN_NOW)
        assert day1_count == 0, producer.degraded_bindings
        assert producer.degraded_bindings == {}
        assert service.drain_once()["status"] == "ok"
        assert service._algo.positions() == []
        # Repeated tick on the same decision bar reuses the cached whole-market read.
        producer.produce(binding, SCREEN_DAY + "T10:01:00Z")
        same_day_fetch_calls = len(calls)
        assert same_day_fetch_calls == 1

        # Next session open: releases parked signals and fills paper positions.
        day2_count = producer.produce(binding, SCREEN_NEXT_DAY + "T10:00:00Z")
        assert day2_count > 0, producer.degraded_bindings
        service._algo.Time = datetime.fromisoformat(SCREEN_NEXT_DAY + "T10:00:00+00:00")
        snapshot: Dict[str, Any] = {}
        for _ in range(4):
            snapshot = service.drain_once()
        assert snapshot["status"] == "ok", snapshot
        positions = service._algo.positions()
        pool_record_keys = [k for k in store._decision_records if k.startswith("candidate-pool-")]
        assert len(pool_record_keys) == 1, pool_record_keys
        screen_selection = store._decision_records[pool_record_keys[0]]["members"]
        assert screen_selection == [SCREEN_SYMBOL]
        quantities = {p["symbol"]: p["quantity"] for p in positions}
        assert SCREEN_SYMBOL in quantities, f"screen-selected symbol {SCREEN_SYMBOL} not filled: {quantities}"
        assert quantities == EXPECTED_PAPER_QUANTITIES
        lifecycle_in_tmp = lifecycle_path.resolve().is_relative_to(tmp_path.resolve())
        assert lifecycle_in_tmp

        return {
            "status": "passed",
            "decision_day": SCREEN_DAY,
            "settlement_day": SCREEN_NEXT_DAY,
            "day1_enqueued": day1_count,
            "market_fetch_calls_same_day": same_day_fetch_calls,
            "market_fetch_calls_total": len(calls),
            "day2_enqueued": day2_count,
            "position_symbols": sorted(p["symbol"] for p in positions),
            "position_count": len(positions),
            "position_quantities": quantities,
            "screen_selection": screen_selection,
            "candidate_pool_records": len(pool_record_keys),
            "lifecycle_outbox_in_tmp": lifecycle_in_tmp,
        }
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _run_stage4_negative_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The same stage-4 assertions must fail once the screen stops signalling."""
    with monkeypatch.context() as patch:
        neutralized = _neutralize_screen(patch)
        with pytest.raises(AssertionError, match="screen-selected symbol") as failure:
            _run_stage4(tmp_path, patch)
    assert SCREEN_SYMBOL in neutralized
    return {
        "neutralized_screen_rejected": True,
        "neutralized_symbols": sorted(set(neutralized)),
        "rejection": str(failure.value).splitlines()[0],
    }


def _ranking_item(persona_id: str, tier: str, score: float) -> Dict[str, Any]:
    return {
        "persona_id": persona_id,
        "name": persona_id,
        "owner_lifecycle_state": "paper_owner",
        "stage": "paper_running",
        "score": score,
        "tier": tier,
        "eligible": True,
        "exclusion_codes": [],
        "paper_ledger_id": f"ledger-{persona_id}",
        "components": {"risk_score": 50, "execution_score": 50, "activity_score": 50},
        "evidence_refs": [{"refId": f"ev-{persona_id}"}],
    }


def _run_stage5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setenv("BFF_DATA_DIR", str(tmp_path / "bff_data_q5"))
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    db_path = tmp_path / "isolated_rankings.sqlite3"
    ranking_store = _SqliteRankingStore(db_path)
    monkeypatch.setattr(_EVALUATOR_MOD, "build_rankings_store", lambda: ranking_store)
    evaluator_headers = {"Authorization": f"Bearer evaluator-1:operator:{STAGE5_TENANT}"}

    try:
        with CapitalBffAuthorityHarness(
            tmp_path / "capital_harness", seed_allocation=False, ranking_reader=ranking_store
        ) as harness:
            clock = {"now": Q1_CLOSE_TIME}
            monkeypatch.setattr(
                harness.capital_module,
                "_utc_now",
                lambda: datetime.fromtimestamp(clock["now"], tz=timezone.utc),
            )
            assert (
                harness.client.post(
                    "/bff/capital-pools",
                    json={
                        "pool_id": PAPER_POOL_ID,
                        "name": "Isolated paper pool",
                        "owner_id": "org-isolated",
                        "owner_type": "org",
                        "budget": 1000.0,
                        "metadata": {"internal": True, "execution_context": "paper"},
                    },
                    headers={**BFF_HEADERS, "Idempotency-Key": "create-paper-pool-e2e"},
                ).status_code
                == 201
            )
            for pid in THREE_PERSONAS:
                res = harness.client.post(
                    "/api/v1/bindings",
                    json={
                        "binding_id": f"binding-{pid}",
                        "persona_id": pid,
                        "capital_pool_id": PAPER_POOL_ID,
                        "capital_sleeve_id": None,
                        "role": "paper_owner",
                        "allowed_deployment_scope": "paper",
                    },
                    headers={**BFF_HEADERS, "Idempotency-Key": f"create-binding-{pid}"},
                )
                assert res.status_code == 201, res.text

            state = {"period": "2026-Q4", "items": [
                _ranking_item(PRIMARY_PERSONA, "tier-1", 90.0),
                _ranking_item(SECOND_PERSONA, "tier-2", 70.0),
                _ranking_item(THIRD_PERSONA, "tier-3", 60.0),
            ]}
            calls: List[str] = []

            def fetch(url: str, data: Any = None, headers: Dict[str, str] | None = None, timeout: float = 20):
                calls.append(url)
                if "quarterly-ranking" in url:
                    snap = snapshot_record(state["items"], surface="quarterly", period=state["period"])
                    return {
                        "data": {"ranking_snapshot_id": snap.ranking_snapshot_id, "items": state["items"]},
                        "meta": {"surfaces": {}},
                    }
                if "/structured" in url:
                    return {"data": {"output": {"structured_data": {"recommendations": []}}}}
                if "/strategy-pool" in url:
                    if f"/{PRIMARY_PERSONA}/" in url:
                        return {
                            "pool_version": 3,
                            "decision": {
                                "policy": {"budget_full": 0.8},
                                "health": {
                                    "gross_utilisation": {"status": "known", "value": 0.4},
                                    "idle_day_share": {"status": "known", "value": 0.25},
                                },
                            },
                        }
                    raise OSError("no strategy pool")
                assert "/bff/management/allocation-policy/evaluate" in url, url
                resp = harness.client.post(
                    "/bff/management/allocation-policy/evaluate", json=data, headers=headers
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[-300:]}")
                return resp.json()

            eval_store = _EVALUATOR_MOD.Store(tmp_path / "evaluator.json")

            def weights() -> Dict[str, float]:
                return {
                    a["persona_id"]: a["current_weight"]
                    for a in harness.capital_client.get("/api/allocations").json()["items"]
                }

            # Open quarter: snapshot saved in temp SQLite, cycle waits, early POST refused.
            clock["now"] = Q4_RANK_TIME
            assert _EVALUATOR_MOD.run_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                adapter_url="http://ad", adapter_token="t", governance_url="http://gov",
                governance_token="g", tenant=STAGE5_TENANT, actor="evaluator", fetch=fetch,
                now=lambda: Q4_RANK_TIME, ranking_store=ranking_store,
            )["status"] == "ok"
            assert ranking_store.count() == 1
            assert _EVALUATOR_MOD.paper_cycle_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                persona_url="http://persona", persona_token="p", tenant=STAGE5_TENANT,
                paper_pool_id=PAPER_POOL_ID, fetch=fetch, now=lambda: Q4_RANK_TIME,
            )["status"] == "waiting_for_quarter_close"
            snap_id = eval_store.load()["latest"]["2026-Q4"]
            early = harness.client.post(
                "/bff/management/allocation-policy/evaluate",
                json={
                    "authority_mode": "governed_paper_quarterly_cycle",
                    "quarter": "2026-Q4",
                    "ranking_snapshot_id": snap_id,
                    "capital_pool_id": PAPER_POOL_ID,
                },
                headers={**BFF_HEADERS, "Idempotency-Key": "early-q4"},
            )
            assert early.status_code >= 400
            assert weights() == {}

            # Quarter close 2026-Q4: applies exactly 1 paper rebalance across all 3 personas.
            clock["now"] = Q1_CLOSE_TIME
            q4_cycle = _EVALUATOR_MOD.paper_cycle_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                persona_url="http://persona", persona_token="p", tenant=STAGE5_TENANT,
                paper_pool_id=PAPER_POOL_ID, fetch=fetch, now=lambda: Q1_CLOSE_TIME,
            )
            assert q4_cycle["status"] == "applied", q4_cycle
            q4_weights = weights()
            assert q4_weights == EXPECTED_Q4_WEIGHTS
            assert sum(q4_weights.values()) <= 1.0

            rebalances = harness.capital_client.get("/api/rebalances").json()
            assert len(rebalances) == 1
            proposal = rebalances[0]
            assert proposal["allocation_policy_version"] == "persona-paper-quarterly-allocation-v1"
            assert proposal["apply_receipt"]["live_capital_side_effects"] is False
            assert {line["capital_scope"] for line in proposal["lines"]} == {"paper_ledger"}
            assert proposal["rollback_target"]["allocations"]

            # Rerun reuses evaluator state; clearing evaluator state stays idempotent at owner.
            eval_posts_before = sum("allocation-policy/evaluate" in u for u in calls)
            rerun = _EVALUATOR_MOD.paper_cycle_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                persona_url="http://persona", persona_token="p", tenant=STAGE5_TENANT,
                paper_pool_id=PAPER_POOL_ID, fetch=fetch, now=lambda: Q1_CLOSE_TIME + 900,
            )
            assert rerun["reused"] is True
            assert sum("allocation-policy/evaluate" in u for u in calls) == eval_posts_before

            eval_store.update(lambda s: s.pop("paper_cycles"))
            catchup = _EVALUATOR_MOD.paper_cycle_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                persona_url="http://persona", persona_token="p", tenant=STAGE5_TENANT,
                paper_pool_id=PAPER_POOL_ID, fetch=fetch, now=lambda: Q1_CLOSE_TIME + 3600,
            )
            assert catchup["status"] == "applied" and catchup["rebalance_id"] == q4_cycle["rebalance_id"]
            assert len(harness.capital_client.get("/api/rebalances").json()) == 1

            # Management readback exposes the cycle proposal and paper-only receipt.
            harness.read_surface.add_authoritative_rebalance(proposal)
            listed = harness.client.get("/bff/rebalances", headers=BFF_HEADERS).json()["items"]
            assert len(listed) == 1 and listed[0]["simulation"]["quarter"] == "2026-Q4"
            detail = harness.client.get(
                f"/bff/rebalances/{proposal['rebalance_id']}", headers=BFF_HEADERS
            ).json()["data"]
            assert detail["apply_receipt"]["live_capital_side_effects"] is False

            # Real capital pool is refused and untouched.
            real_refused = _EVALUATOR_MOD.paper_cycle_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                persona_url="http://persona", persona_token="p", tenant=STAGE5_TENANT,
                paper_pool_id="pool-real", fetch=fetch, now=lambda: Q1_CLOSE_TIME,
            )
            assert real_refused["status"] == "degraded"

            # Next quarter 2027-Q1: verifies 1.25x quarterly increase cap.
            state["period"] = "2027-Q1"
            state["items"] = [
                _ranking_item(PRIMARY_PERSONA, "tier-1", 90.0),
                _ranking_item(SECOND_PERSONA, "tier-1", 80.0),
                _ranking_item(THIRD_PERSONA, "tier-1", 95.0),
            ]
            clock["now"] = Q1_CLOSE_TIME
            assert _EVALUATOR_MOD.run_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                adapter_url="http://ad", adapter_token="t", governance_url="http://gov",
                governance_token="g", tenant=STAGE5_TENANT, actor="evaluator", fetch=fetch,
                now=lambda: Q1_CLOSE_TIME, ranking_store=ranking_store,
            )["status"] == "ok"
            clock["now"] = Q2_CLOSE_TIME
            q1_cycle = _EVALUATOR_MOD.paper_cycle_once(
                store=eval_store, bff_url="http://bff", bff_headers=evaluator_headers,
                persona_url="http://persona", persona_token="p", tenant=STAGE5_TENANT,
                paper_pool_id=PAPER_POOL_ID, fetch=fetch, now=lambda: Q2_CLOSE_TIME,
            )
            assert q1_cycle["status"] == "applied", q1_cycle
            q1_weights = weights()
            assert q1_weights[THIRD_PERSONA] == pytest.approx(0.08 * 1.25)
            assert q1_weights[SECOND_PERSONA] == pytest.approx(0.15 * 1.25)
            assert sum(q1_weights.values()) <= 1.0
            assert len(harness.capital_client.get("/api/rebalances").json()) == 2
            assert db_path.resolve().is_relative_to(tmp_path.resolve())

            all_rebalances = harness.capital_client.get("/api/rebalances").json()
            live_side_effects = any(
                r["apply_receipt"]["live_capital_side_effects"] for r in all_rebalances
            )
            assert live_side_effects is False

            return {
                "status": "passed",
                "sqlite_snapshots_stored": ranking_store.count(),
                "personas": list(THREE_PERSONAS),
                "q4_rebalance_id": q4_cycle["rebalance_id"],
                "q4_weights": q4_weights,
                "q4_weight_sum": round(sum(q4_weights.values()), 6),
                "q1_rebalance_id": q1_cycle["rebalance_id"],
                "q1_weights": {k: round(v, 6) for k, v in q1_weights.items()},
                "real_pool_refused_status": real_refused["status"],
                "live_capital_side_effects": live_side_effects,
                "catchup_idempotent": catchup["rebalance_id"] == q4_cycle["rebalance_id"],
                "total_rebalances": len(all_rebalances),
            }
    finally:
        ranking_store.close()


# ---------------------------------------------------------------------------
# Pytest test cases (one per stage + isolation/CI compatibility contract)
# ---------------------------------------------------------------------------


def _plant_sentinel(sentinel: Path, mp: pytest.MonkeyPatch) -> str:
    """Aim hostile ambient config at a directory outside the sandbox; return its digest."""
    (sentinel / "sentinel.txt").write_text("untouched", encoding="utf-8")
    for key, value in {
        "PERSONA_LESSON_RULE_STORE_BACKEND": "json",
        "PERSONA_LESSON_RULE_STORE_PATH": sentinel / "lesson_rule_proposals.json",
        "PANTHEON_GOVERNANCE_DATA_DIR": sentinel / "governance",
        "BFF_DATA_DIR": sentinel / "bff",
        "PANTHEON_MEMORY_API_URL": "http://memory-owner.invalid",
        "PERSONA_API_URL": "http://persona-owner.invalid",
    }.items():
        mp.setenv(key, str(value))
    return _tree_digest(sentinel)


def _tree_digest(root: Path) -> str:
    rows = []
    for path in [root, *sorted(root.rglob("*"))]:
        stat = path.stat()
        content = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        rows.append((str(path.relative_to(root)), stat.st_mtime_ns, content))
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.fixture(autouse=True)
def isolation(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_IsolationGuard]:
    sentinel = tmp_path_factory.mktemp("sentinel")
    before = _plant_sentinel(sentinel, monkeypatch)
    with _isolated_runtime(tmp_path, monkeypatch, _IMPORT_ROOT) as guard:
        yield guard
    assert not guard.violations(), guard.violations()
    assert _tree_digest(sentinel) == before, "sentinel outside the sandbox was modified"


def test_stage1_pool_health_short_opens_natural_demand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _build_pool_lifecycle_env(tmp_path, monkeypatch)
    summary = _run_stage1(env)
    assert summary["status"] == "passed"


def test_stage2_trial_admission_and_single_runtime_envelope_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_pool_lifecycle_env(tmp_path, monkeypatch)
    _run_stage1(env)
    summary = _run_stage2(env)
    assert summary["status"] == "passed"


def test_stage3_decaying_member_reweight_and_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build_pool_lifecycle_env(tmp_path, monkeypatch)
    _run_stage1(env)
    _run_stage2(env)
    summary = _run_stage3(env)
    assert summary["status"] == "passed"


def test_stage4_screen_derived_paper_trade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = _run_stage4(tmp_path, monkeypatch)
    assert summary["status"] == "passed"


def test_stage4_negative_control_neutralized_screen_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run_stage4_negative_control(tmp_path, monkeypatch)["neutralized_screen_rejected"]


def test_stage5_quarter_close_reallocation_three_personas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = _run_stage5(tmp_path, monkeypatch)
    assert summary["status"] == "passed"


def test_stage6_guard_refuses_outside_writes_and_external_calls(tmp_path: Path) -> None:
    """Negative control for the guard itself, on a private instance."""
    guard = _IsolationGuard(tmp_path)
    for event, args in (
        ("open", (str(tmp_path.parent / "leak.lock"), "a", os.O_WRONLY | os.O_CREAT)),
        ("os.mkdir", (str(tmp_path.parent / "leak"), 0o777, -1)),
        ("socket.connect", (None, ("127.0.0.1", 8002))),
        ("socket.getaddrinfo", ("memory-owner.invalid", 80)),
        ("subprocess.Popen", ("curl",)),
    ):
        with pytest.raises(PermissionError):
            guard.check(event, args)
    assert len(guard.violations()) == 5


def test_stage6_isolated_temp_stores_and_no_scientific_deps(tmp_path: Path) -> None:
    bff_dir = os.environ.get("BFF_DATA_DIR", "")
    assert Path(bff_dir).is_relative_to(tmp_path), f"unexpected BFF_DATA_DIR: {bff_dir}"

    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned = {"numpy", "pandas", "vectorbt"}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in banned:
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in banned:
                found.add(node.module)
    assert not found, f"scientific imports not allowed in CI test-sweep: {sorted(found)}"

    # Confirm no hosted environment URLs are hardcoded in this suite.
    hosted_pat = re.compile(r"https?://[^\s'\"]*(?:pantheon" + r"-dev|sslip\.io|run\.app|lovable\.app)")
    assert not hosted_pat.search(source), f"unexpected hosted URL: {hosted_pat.search(source)}"


def run_isolated_e2e_report() -> Dict[str, Any]:
    """Run all five stages in a fresh temporary directory and return a JSON-serializable report."""
    with tempfile.TemporaryDirectory(prefix="persona-autonomy-e2e-") as outer_str:
        outer = Path(outer_str)
        root, sentinel = outer / "run", outer / "sentinel"
        sentinel.mkdir()
        mp = pytest.MonkeyPatch()
        try:
            before = _plant_sentinel(sentinel, mp)
            with _isolated_runtime(root, mp, _IMPORT_ROOT) as guard:
                env = _build_pool_lifecycle_env(root / "pool_lifecycle", mp)
                stage1 = _run_stage1(env)
                stage2 = _run_stage2(env)
                stage3 = _run_stage3(env)
                stage4 = _run_stage4(root / "screen_paper", mp)
                stage4["negative_control"] = _run_stage4_negative_control(root / "screen_control", mp)
                stage5 = _run_stage5(root / "quarter_close", mp)
            sentinel_unchanged = _tree_digest(sentinel) == before
        finally:
            mp.undo()

    guards = (_IMPORT_GUARD, guard)
    outside_writes = [v for g in guards for v in g.outside_writes]
    external = [v for g in guards for v in g.external_connections]
    subprocesses = [v for g in guards for v in g.subprocesses]
    # Product code may swallow a blocked call, so the records decide the outcome.
    assert not (outside_writes or external or subprocesses), (outside_writes, external, subprocesses)
    assert sentinel_unchanged, "sentinel outside the sandbox was modified"

    return {
        "task_id": "PERSONA-AUTONOMY-ISOLATED-E2E-20261226",
        "new_persistent_writer": bool(outside_writes),
        "hosted_writes": len(external),
        "all_stores_isolated_to_temp_dir": not outside_writes and sentinel_unchanged,
        "isolation_checks": {
            "writes_inside_temp_roots": sum(g.writes_inside for g in guards),
            "writes_outside_temp_roots": outside_writes,
            "external_connection_attempts": external,
            "subprocess_attempts": subprocesses,
            "allowed_loopback_ports": len(guard.loopback_ports),
            "outside_sentinel_unchanged": sentinel_unchanged,
        },
        "stages": {
            "stage1_pool_health_short_demand": stage1,
            "stage2_trial_admission_and_single_runtime_publish": stage2,
            "stage3_decay_reweight_and_removal": stage3,
            "stage4_screen_derived_paper_trade": stage4,
            "stage5_quarter_close_reallocation_three_personas": stage5,
        },
    }


if __name__ == "__main__":
    print(json.dumps(run_isolated_e2e_report(), indent=2, ensure_ascii=False))
