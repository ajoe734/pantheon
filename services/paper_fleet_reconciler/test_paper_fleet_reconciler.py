"""Tests for PaperFleetReconciler."""
from __future__ import annotations

import json
from contextlib import ExitStack
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = Path(__file__).resolve().parent
for _p in (REPO_ROOT, SERVICE_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


from scripts.disposable_container import label_args  # noqa: E402


def _unit_leader_store():
    from services.paper_fleet_reconciler.paper_fleet_reconciler import InMemoryFencedLeaderStore

    return InMemoryFencedLeaderStore()


def _redis_lease_process(
    redis_url: str,
    reconciler_id: str,
    ttl_seconds: float,
    result_queue,
) -> None:
    import redis
    from paper_fleet_reconciler import (
        PaperFleetReconciler,
        RedisFencedLeaderStore,
    )

    store = RedisFencedLeaderStore(
        redis.Redis.from_url(redis_url, decode_responses=True),
        lease_key="pantheon:test:l12-cap:leader",
    )
    reconciler = PaperFleetReconciler(
        leader_store=store,
        leader_lease_ttl_seconds=ttl_seconds,
        reconciler_id=reconciler_id,
    )
    acquired = reconciler.try_acquire_lease()
    result_queue.put(
        {
            "reconciler_id": reconciler_id,
            "acquired": acquired,
            "token": reconciler._fence_token,
            "expires_at_ms": reconciler._lease_expires_at_ms,
        }
    )


class _RealRedisDockerTestCase(unittest.TestCase):
    redis_url = ""
    _container_name = ""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        try:
            import redis
        except ImportError as exc:
            raise unittest.SkipTest("redis package is required for real Redis proof") from exc
        if shutil.which("docker") is None:
            raise unittest.SkipTest("docker is required for real Redis proof")
        if subprocess.run(
            ["docker", "info"],
            check=False,
            capture_output=True,
            text=True,
        ).returncode != 0:
            raise unittest.SkipTest("docker daemon is unavailable for real Redis proof")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        cls._container_name = f"l12-cap-leader-{uuid.uuid4().hex[:10]}"
        with ExitStack() as rollback:
            # Register before docker run: even an ambiguous start must clean up
            # only this fixture's uniquely named container.
            rollback.callback(cls.tearDownClass)
            started = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-d",
                    *label_args("l12-cap-leader"),
                    "--name",
                    cls._container_name,
                    "-p",
                    f"127.0.0.1:{port}:6379",
                    "redis:7-alpine",
                    "redis-server",
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if started.returncode != 0:
                raise unittest.SkipTest(f"could not start Redis container: {started.stderr}")
            cls.redis_url = f"redis://127.0.0.1:{port}/14"
            client = redis.Redis.from_url(cls.redis_url, decode_responses=True)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    if client.ping():
                        cls.addClassCleanup(cls.tearDownClass)
                        rollback.pop_all()
                        return
                except Exception:
                    time.sleep(0.05)
            raise RuntimeError("real Redis container did not become ready")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._container_name:
            subprocess.run(
                ["docker", "rm", "-f", "-v", cls._container_name],
                check=False,
                capture_output=True,
                text=True,
            )
            cls._container_name = ""
        super().tearDownClass()

    def setUp(self) -> None:
        import redis

        self.redis = redis.Redis.from_url(self.redis_url, decode_responses=True)
        self.redis.flushdb()


class _FakeProcess:
    """Minimal subprocess.Popen stub."""

    def __init__(self, pid: int = 42, returncode: Optional[int] = None) -> None:
        self.pid = pid
        self._returncode = returncode
        self.terminated = False
        self.killed = False
        self.stdout = None
        self.stderr = None

    @property
    def returncode(self) -> Optional[int]:
        return self._returncode

    def poll(self) -> Optional[int]:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        self._returncode = -15

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    def wait(self, timeout: float = 0) -> int:
        return self._returncode or 0


def _make_binding(
    binding_id: str = "b-001",
    runtime_id: str = "rt-001",
    capital_pool_id: str = "pool-a",
    deployment_mode: str = "paper",
    status: str = "active",
    **kwargs: Any,
) -> Dict[str, Any]:
    return {
        "binding_id": binding_id,
        "runtime_id": runtime_id,
        "capital_pool_id": capital_pool_id,
        "artifact_id": "art-001",
        "artifact_version": "1.0.0",
        "plan_id": "plan-001",
        "persona_capital_binding_id": "pcb-001",
        "deployment_mode": deployment_mode,
        "status": status,
        **kwargs,
    }


class _InstrumentedReconciler:
    """
    Wrap PaperFleetReconciler with:
    - injected fake binding list and excluded set
    - spawns replaced by _FakeProcess factories
    """

    def __init__(self, **kwargs: Any) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        self.spawned: List[Dict[str, Any]] = []
        self._fake_bindings: List[Dict[str, Any]] = []
        self._fake_excluded_ids: set = set()
        self._next_pid = 100

        class _TestReconciler(PaperFleetReconciler):
            def _fetch_fleet_state(inner_self):
                from paper_fleet_reconciler import validate_executable_binding
                valid = []
                excluded = set(self._fake_excluded_ids)
                for b in self._fake_bindings:
                    if isinstance(b, dict):
                        is_val, _ = validate_executable_binding(b)
                        if is_val:
                            valid.append(b)
                        elif b.get("binding_id"):
                            excluded.add(str(b["binding_id"]))
                return (valid, excluded)

            def _spawn(inner_self, binding_id: str, port: int, env: Any) -> _FakeProcess:
                pid = self._next_pid
                self._next_pid += 1
                proc = _FakeProcess(pid=pid)
                self.spawned.append({"binding_id": binding_id, "port": port, "pid": pid, "proc": proc})
                return proc

        kwargs.setdefault("leader_store", _unit_leader_store())
        self.recon = _TestReconciler(**kwargs)

    def set_bindings(self, bindings: List[Dict[str, Any]]) -> None:
        self._fake_bindings = bindings

    def set_excluded(self, binding_ids: set) -> None:
        self._fake_excluded_ids = set(binding_ids)


class TestPaperFleetReconcilerBasic(unittest.TestCase):
    def setUp(self) -> None:
        self.wrapper = _InstrumentedReconciler(
            poll_interval_seconds=999,
            worker_base_port=9100,
            max_restarts=3,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
        )
        self.recon = self.wrapper.recon

    def test_no_active_bindings_no_workers(self) -> None:
        self.wrapper.set_bindings([])
        snap = self.recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(snap["running_count"], 0)

    def test_one_active_binding_starts_worker(self) -> None:
        self.wrapper.set_bindings([_make_binding("b-001")])
        snap = self.recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["running_count"], 1)
        self.assertEqual(len(self.wrapper.spawned), 1)
        self.assertEqual(self.wrapper.spawned[0]["binding_id"], "b-001")

    def test_invalid_binding_no_spawn(self) -> None:
        invalid_b = _make_binding("b-invalid", runtime_id="")
        self.wrapper.set_bindings([invalid_b])
        snap = self.recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.wrapper.spawned), 0)

    def test_second_reconcile_does_not_duplicate(self) -> None:
        self.wrapper.set_bindings([_make_binding("b-001")])
        self.recon.reconcile_once()
        self.recon.reconcile_once()
        self.assertEqual(len(self.wrapper.spawned), 1)

    def test_two_bindings_two_workers_different_ports(self) -> None:
        self.wrapper.set_bindings([
            _make_binding("b-001", runtime_id="rt-1"),
            _make_binding("b-002", runtime_id="rt-2"),
        ])
        snap = self.recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 2)
        ports = {w["port"] for w in self.wrapper.spawned}
        self.assertEqual(len(ports), 2)

    def test_binding_retired_stops_worker(self) -> None:
        self.wrapper.set_bindings([_make_binding("b-001")])
        self.recon.reconcile_once()
        self.assertEqual(len(self.recon._workers), 1)

        # Remove from desired → reconciler should stop it
        self.wrapper.set_bindings([])
        snap = self.recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(snap["running_count"], 0)
        # Process should have been terminated
        proc = self.wrapper.spawned[0]["proc"]
        self.assertTrue(proc.terminated or proc.killed)

    def test_snapshot_is_ready_after_first_cycle(self) -> None:
        self.assertFalse(self.recon.is_ready())
        self.recon.reconcile_once()
        self.assertTrue(self.recon.is_ready())

    def test_cycle_count_increments(self) -> None:
        snap1 = self.recon.reconcile_once()
        snap2 = self.recon.reconcile_once()
        self.assertEqual(snap1["cycle_count"], 1)
        self.assertEqual(snap2["cycle_count"], 2)

    def test_worker_spawn_does_not_use_undrained_stdio_pipes(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        recon = PaperFleetReconciler(
            runtime_manager_url="http://rm:8081",
            runtime_manager_token="tok",
            poll_interval_seconds=999,
            worker_script_path="/tmp/paper_runtime.py",
        )

        with patch("paper_fleet_reconciler.subprocess.Popen", return_value=_FakeProcess()) as popen:
            recon._spawn("b-stdio-001", 8123, {"PATH": "/usr/bin", "PORT": "8123"})

        _args, kwargs = popen.call_args
        self.assertNotIn("stdout", kwargs)
        self.assertNotIn("stderr", kwargs)
        self.assertTrue(kwargs["close_fds"])


class TestPaperFleetReconcilerRestarts(unittest.TestCase):
    def setUp(self) -> None:
        self.wrapper = _InstrumentedReconciler(
            poll_interval_seconds=999,
            worker_base_port=9200,
            max_restarts=2,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
        )
        self.recon = self.wrapper.recon

    def test_dead_worker_triggers_restart(self) -> None:
        self.wrapper.set_bindings([_make_binding("b-001")])
        self.recon.reconcile_once()
        # Simulate worker exit
        proc = self.wrapper.spawned[0]["proc"]
        proc._returncode = 1

        # Second reconcile: detects dead worker, marks restarting
        self.recon.reconcile_once()
        # Third reconcile: dead+desired → restart spawned
        self.recon.reconcile_once()
        # Should have spawned a second process
        self.assertGreater(len(self.wrapper.spawned), 1)

    def test_restart_cap_honored(self) -> None:
        self.wrapper.set_bindings([_make_binding("b-001")])
        # Run enough cycles to exhaust restarts
        for _ in range(10):
            # Kill the latest proc
            if self.wrapper.spawned:
                self.wrapper.spawned[-1]["proc"]._returncode = 1
            self.recon.reconcile_once()

        # No more than max_restarts + 1 total spawns
        self.assertLessEqual(len(self.wrapper.spawned), 3 + 1)


class TestPaperFleetReconcilerEnvBuilder(unittest.TestCase):
    def test_registry_read_credential_only_reaches_persona_scoped_workers(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler
        keys = {
            "PAPER_RUNTIME_REGISTRY_READ_TOKEN_FILE": "/run/pantheon-registry-read/PAPER_RUNTIME_REGISTRY_READ_TOKEN",
            "PERSONA_REGISTRY_BASE_URL": "http://registry:8087",
        }
        with patch.dict(os.environ, keys):
            recon = PaperFleetReconciler(runtime_manager_url="http://rm:8081",
                                         runtime_manager_token="tok", poll_interval_seconds=999)
            scoped = recon._build_worker_env(_make_binding("b-p", metadata={"persona_id": "persona-x"}))
            plain = recon._build_worker_env(_make_binding("b-n"))
        for key, value in keys.items():
            self.assertEqual(scoped[key], value)
            self.assertNotIn(key, plain)

    def test_worker_env_contains_binding_fields(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler
        recon = PaperFleetReconciler(
            runtime_manager_url="http://rm:8081",
            runtime_manager_token="tok",
            poll_interval_seconds=999,
        )
        binding = _make_binding(
            "b-x",
            runtime_id="rt-x",
            capital_pool_id="pool-x",
            artifact_id="art-x",
            artifact_version="2.0.0",
            plan_id="plan-x",
            persona_capital_binding_id="pcb-x",
            metadata={"persona_id": "persona-x"},
        )
        env = recon._build_worker_env(binding)
        self.assertEqual(env["PANTHEON_RUNTIME_BINDING_ID"], "b-x")
        self.assertEqual(env["PANTHEON_RUNTIME_ID"], "rt-x")
        self.assertEqual(env["PANTHEON_CAPITAL_POOL_ID"], "pool-x")
        self.assertEqual(env["PANTHEON_DEPLOYMENT_STAGE"], "paper")
        self.assertEqual(env["PANTHEON_RUNTIME_MODE"], "paper")
        self.assertEqual(env["PANTHEON_ARTIFACT_ID"], "art-x")
        self.assertEqual(env["PANTHEON_ARTIFACT_VERSION"], "2.0.0")
        self.assertEqual(env["PANTHEON_DEPLOYMENT_PLAN_ID"], "plan-x")
        self.assertEqual(env["PANTHEON_PERSONA_CAPITAL_BINDING_ID"], "pcb-x")
        self.assertEqual(env["PANTHEON_PERSONA_ID"], "persona-x")
        self.assertEqual(env["PANTHEON_RUNTIME_MANAGER_URL"], "http://rm:8081")
        self.assertEqual(env["PANTHEON_RUNTIME_MANAGER_TOKEN"], "tok")

    def test_worker_env_port_is_set(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler
        recon = PaperFleetReconciler(
            worker_base_port=9300,
            poll_interval_seconds=999,
        )
        binding = _make_binding("b-y")
        env = recon._build_worker_env(binding)
        # PORT is set by _start_worker, not _build_worker_env;
        # verify other keys are present
        self.assertIn("PANTHEON_RUNTIME_BINDING_ID", env)

    def test_worker_env_contains_performance_mark_contract(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        recon = PaperFleetReconciler(
            source_ingest_url="http://source-ingest:8097/",
            performance_mark_max_age_seconds=172800,
            performance_state_root="/data/runtime/paper-performance",
            poll_interval_seconds=999,
        )
        env = recon._build_worker_env(_make_binding("binding-safe-001"))

        self.assertEqual(
            env["PANTHEON_SOURCE_INGEST_URL"],
            "http://source-ingest:8097",
        )
        self.assertEqual(
            env["PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS"],
            "172800",
        )
        state_path = Path(env["PANTHEON_PERFORMANCE_STATE_PATH"])
        self.assertEqual(state_path.parent, Path("/data/runtime/paper-performance"))
        self.assertTrue(state_path.name.startswith("paper-account-"))
        self.assertEqual(env['PANTHEON_PAPER_ACCOUNT_LEDGER'], '1')
        self.assertIn('binding-safe-001-', env['PANTHEON_LIFECYCLE_OUTBOX_PATH'])
        self.assertEqual(state_path.suffix, ".json")

    def test_retired_binding_state_removed_only_when_nothing_pending(self) -> None:
        from paper_fleet_reconciler import (
            PaperFleetReconciler, _binding_state_filename,
            paper_account_identity, paper_account_state_filename,
        )

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            recon = PaperFleetReconciler(
                performance_state_root=str(root), poll_interval_seconds=999
            )

            def files(binding_id: str, pending: bool = False):
                state = root / _binding_state_filename(binding_id)
                outbox = state.with_name(state.name + ".lifecycle-outbox.json")
                books = outbox.with_name(outbox.name + ".member-books.json")
                state.write_text(json.dumps({"pending_fill_publications": []}))
                outbox.write_text(json.dumps({"pending": [{"x": 1}] if pending else []}))
                books.write_text("{}")
                tmp = state.with_name(f"{state.name}.{uuid.uuid4().hex}.tmp")
                tmp.write_text("orphan")
                old_ns = time.time_ns() - 48 * 3600 * 10**9
                os.utime(tmp, ns=(old_ns, old_ns))
                return [state, outbox, books, tmp]

            retired = files("retired-clean")
            retired_pending = files("retired-pending", pending=True)
            active = files("active-one")
            paused = files("paused-one")
            excluded = [
                _make_binding("retired-clean", status="retired"),
                _make_binding("retired-pending", status="retired"),
                _make_binding("paused-one", status="paused"),
            ]
            account_path = root / paper_account_state_filename(excluded[0])
            account_path.write_text(json.dumps({
                "schema_version": "paper_performance_ledger.v1",
                "paper_account": paper_account_identity(excluded[0]),
                "binding_lineage": ["retired-clean", "active-one"],
            }))
            removed = recon._cleanup_retired_state_files(
                excluded, desired_ids={"active-one"}, active_ids=set()
            )
            self.assertEqual(removed, ["retired-clean"])
            self.assertFalse(any(p.exists() for p in (retired[0], retired[1], retired[3])))
            self.assertTrue(retired[2].exists())
            self.assertTrue(account_path.exists())
            self.assertTrue(all(p.exists() for p in retired_pending))
            self.assertTrue(all(p.exists() for p in active))
            self.assertTrue(all(p.exists() for p in paused))
            # A retired binding that still has a live worker keeps its files.
            again = files("retired-clean")
            self.assertEqual(
                recon._cleanup_retired_state_files(
                    excluded[:1], desired_ids=set(), active_ids={"retired-clean"}
                ),
                [],
            )
            self.assertTrue(all(p.exists() for p in again))

    def test_retired_cleanup_preserves_recent_pending_and_unverifiable_temps(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        now_ns = time.time_ns()
        recent_ns = now_ns - 3600 * 10**9
        old_ns = now_ns - 48 * 3600 * 10**9

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            recon = PaperFleetReconciler(
                performance_state_root=str(root), poll_interval_seconds=999
            )

            # 1. Retired binding with 1h recent corrupt temp -> temp AND real files kept
            s1 = root / _binding_state_filename("retired-recent")
            o1 = s1.with_name(s1.name + ".lifecycle-outbox.json")
            s1.write_text(json.dumps({"pending_fill_publications": []}))
            o1.write_text(json.dumps({"pending": []}))
            t1 = s1.with_name(f"{o1.name}.{uuid.uuid4().hex}.tmp")
            t1.write_text("{partial")
            os.utime(t1, ns=(recent_ns, recent_ns))

            # 2. Retired binding with 48h valid state temp containing unsent data -> kept
            s2 = root / _binding_state_filename("retired-state-pending")
            o2 = s2.with_name(s2.name + ".lifecycle-outbox.json")
            s2.write_text(json.dumps({"pending_fill_publications": []}))
            o2.write_text(json.dumps({"pending": []}))
            t2 = s2.with_name(f"{s2.name}.{uuid.uuid4().hex}.tmp")
            t2.write_text(json.dumps({"pending_fill_publications": [{"fill_id": "f1"}]}))
            os.utime(t2, ns=(old_ns, old_ns))

            # 3. Retired binding with 48h unknown-schema outbox temp -> kept
            s3 = root / _binding_state_filename("retired-unknown")
            o3 = s3.with_name(s3.name + ".lifecycle-outbox.json")
            s3.write_text(json.dumps({"pending_fill_publications": []}))
            o3.write_text(json.dumps({"pending": []}))
            t3 = s3.with_name(f"{o3.name}.{uuid.uuid4().hex}.tmp")
            t3.write_text(json.dumps({"unknown": 1}))
            os.utime(t3, ns=(old_ns, old_ns))

            excluded = [
                _make_binding("retired-recent", status="retired"),
                _make_binding("retired-state-pending", status="retired"),
                _make_binding("retired-unknown", status="retired"),
            ]
            # Adopt retired-state-pending so state is included in cleanup targets.
            from paper_fleet_reconciler import paper_account_identity, paper_account_state_filename

            account_path = root / paper_account_state_filename(excluded[1])
            account_path.write_text(json.dumps({
                "schema_version": "paper_performance_ledger.v1",
                "paper_account": paper_account_identity(excluded[1]),
                "binding_lineage": ["retired-state-pending"],
            }))

            removed = recon._cleanup_retired_state_files(
                excluded, desired_ids=set(), active_ids=set()
            )
            self.assertEqual(removed, [])
            for p in (s1, o1, t1, s2, o2, t2, s3, o3, t3):
                self.assertTrue(p.exists(), p)

    def test_reconcile_once_preserves_admitted_pending_outbox_temps_and_reclaims_safe_old_temps(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        now_ns = time.time_ns()
        recent_ns = now_ns - 3600 * 10**9
        old_ns = now_ns - 48 * 3600 * 10**9

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            seed_outbox_path = root / "seed-lifecycle-outbox.json"
            outbox = LifecycleTelemetryOutbox(seed_outbox_path)
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now="2026-12-25T00:00:00Z",
            )
            payload = {
                "event_id": env["event_id"],
                "aggregate_type": "trade_journey",
                "aggregate_id": env["journey_id"],
                "sequence_no": 1,
                "causal_parent_id": env["causation_event_id"],
                "correlation_envelope": env,
            }
            checkpoint = {
                "sequence_no": 1,
                "event_id": env["event_id"],
                "correlation_envelope": env,
            }
            outbox.admit(payload=payload, journey_id=env["journey_id"], checkpoint=checkpoint)
            pending_bytes = seed_outbox_path.read_bytes()
            seed_outbox_path.unlink()

            # Scenario A: retired binding with ABSENT real outbox, 1h & 48h pending=1 temps
            retired_id = "retired-admitted-pending"
            retired_base = _binding_state_filename(retired_id)
            retired_outbox_name = f"{retired_base}.lifecycle-outbox.json"
            ret_recent_pending = root / f"{retired_outbox_name}.{uuid.uuid4().hex}.tmp"
            ret_recent_pending.write_bytes(pending_bytes)
            os.utime(ret_recent_pending, ns=(recent_ns, recent_ns))
            ret_old_pending = root / f"{retired_outbox_name}.{uuid.uuid4().hex}.tmp"
            ret_old_pending.write_bytes(pending_bytes)
            os.utime(ret_old_pending, ns=(old_ns, old_ns))

            # Scenario B: inactive binding with NEWER empty real outbox, 1h & 48h pending=1 temps
            inactive_id = "inactive-newer-real"
            inactive_base = _binding_state_filename(inactive_id)
            inactive_outbox = root / f"{inactive_base}.lifecycle-outbox.json"
            inactive_outbox.write_text(
                json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": []})
            )
            os.utime(inactive_outbox, ns=(now_ns, now_ns))
            ina_recent_pending = root / f"{inactive_outbox.name}.{uuid.uuid4().hex}.tmp"
            ina_recent_pending.write_bytes(pending_bytes)
            os.utime(ina_recent_pending, ns=(recent_ns, recent_ns))
            ina_old_pending = root / f"{inactive_outbox.name}.{uuid.uuid4().hex}.tmp"
            ina_old_pending.write_bytes(pending_bytes)
            os.utime(ina_old_pending, ns=(old_ns, old_ns))

            # Extra safety checks in same reconcile_once:
            # 1h corrupt temp (older than newer real file) -> KEPT
            ina_recent_corrupt = root / f"{inactive_outbox.name}.{uuid.uuid4().hex}.tmp"
            ina_recent_corrupt.write_text("{corrupt")
            os.utime(ina_recent_corrupt, ns=(recent_ns, recent_ns))
            # 48h valid unknown-schema temp -> KEPT
            ina_old_unknown = root / f"{inactive_outbox.name}.{uuid.uuid4().hex}.tmp"
            ina_old_unknown.write_text(json.dumps({"unverifiable": True}))
            os.utime(ina_old_unknown, ns=(old_ns, old_ns))
            # 48h corrupt temp & 48h valid empty-pending temp -> BOTH REMOVED
            ina_old_corrupt = root / f"{inactive_outbox.name}.{uuid.uuid4().hex}.tmp"
            ina_old_corrupt.write_text("{truncated")
            os.utime(ina_old_corrupt, ns=(old_ns, old_ns))
            ina_old_empty = root / f"{inactive_outbox.name}.{uuid.uuid4().hex}.tmp"
            ina_old_empty.write_text(
                json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": []})
            )
            os.utime(ina_old_empty, ns=(old_ns, old_ns))

            retired_binding = _make_binding(retired_id, status="retired")

            class _FullFleetReconciler(PaperFleetReconciler):
                def _fetch_fleet_state(inner_self):
                    return ([], {retired_id}, [retired_binding])

                def _fetch_runtime_summaries(inner_self):
                    return []

            recon = _FullFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            recon.reconcile_once()

            for keep in (
                ret_recent_pending,
                ret_old_pending,
                inactive_outbox,
                ina_recent_pending,
                ina_old_pending,
                ina_recent_corrupt,
                ina_old_unknown,
            ):
                self.assertTrue(keep.exists(), keep)
            self.assertFalse(ina_old_corrupt.exists())
            self.assertFalse(ina_old_empty.exists())

    def test_reconcile_once_caches_unchanged_kept_retired_outbox_temp_and_detects_mutations(self) -> None:
        import paper_fleet_reconciler as pfr_mod
        from paper_fleet_reconciler import (
            PaperFleetReconciler,
            _binding_state_filename,
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        now_ns = time.time_ns()
        old_ns = now_ns - 48 * 3600 * 10**9

        def _make_pending_bytes(note: str) -> bytes:
            with tempfile.TemporaryDirectory() as sd:
                seed_path = Path(sd) / "seed-lifecycle-outbox.json"
                outbox = LifecycleTelemetryOutbox(seed_path)
                env = mint_trade_envelope(
                    {"tenant_id": "default", "environment": "paper"},
                    producer="paper_runtime",
                    now="2026-12-25T00:00:00Z",
                )
                payload = {
                    "event_id": env["event_id"],
                    "aggregate_type": "trade_journey",
                    "aggregate_id": env["journey_id"],
                    "sequence_no": 1,
                    "causal_parent_id": env["causation_event_id"],
                    "correlation_envelope": env,
                    "note": note,
                }
                checkpoint = {
                    "sequence_no": 1,
                    "event_id": env["event_id"],
                    "correlation_envelope": env,
                }
                outbox.admit(payload=payload, journey_id=env["journey_id"], checkpoint=checkpoint)
                return seed_path.read_bytes()

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            retired_id = "retired-cache-check"
            retired_base = _binding_state_filename(retired_id)
            real_state = root / retired_base
            real_state.write_text(json.dumps({"pending_fill_publications": []}))
            real_outbox = root / f"{retired_base}.lifecycle-outbox.json"
            real_outbox.write_text(
                json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": []})
            )
            ret_tmp = root / f"{real_outbox.name}.{uuid.uuid4().hex}.tmp"
            ret_tmp.write_bytes(_make_pending_bytes("v1"))
            os.utime(ret_tmp, ns=(old_ns, old_ns))

            # Non-outbox retired state temp differing from adopted real state
            state_tmp = root / f"{real_state.name}.{uuid.uuid4().hex}.tmp"
            state_tmp.write_text(json.dumps({"pending_fill_publications": [], "rev": 2}))
            os.utime(state_tmp, ns=(old_ns, old_ns))

            retired_binding = _make_binding(retired_id, status="retired")
            account_path = root / paper_account_state_filename(retired_binding)
            account_path.write_text(json.dumps({
                "schema_version": "paper_performance_ledger.v1",
                "paper_account": paper_account_identity(retired_binding),
                "binding_lineage": [retired_id],
            }))
            leader_store = _unit_leader_store()

            class _FullFleetReconciler(PaperFleetReconciler):
                def _fetch_fleet_state(inner_self):
                    return ([], {retired_id}, [retired_binding])

                def _fetch_runtime_summaries(inner_self):
                    return []

            recon = _FullFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=leader_store,
            )

            real_inspect = pfr_mod.inspect_json_object_file
            real_classify = pfr_mod.classify_json_object_file
            inspect_calls: List[str] = []
            classify_calls: List[str] = []

            def _counting_inspect(path, *args, **kwargs):
                inspect_calls.append(str(path))
                return real_inspect(path, *args, **kwargs)

            def _counting_classify(path, *args, **kwargs):
                classify_calls.append(str(path))
                return real_classify(path, *args, **kwargs)

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_counting_inspect), \
                 patch.object(pfr_mod, "classify_json_object_file", side_effect=_counting_classify):
                # Rounds 1-3 at fixed fence=1: inspect once, classify once, keep files
                cumulative_inspect: List[int] = []
                cumulative_classify: List[int] = []
                for _ in range(3):
                    recon.reconcile_once()
                    cumulative_inspect.append(len(inspect_calls))
                    cumulative_classify.append(len(classify_calls))
                    self.assertTrue(ret_tmp.exists())
                    self.assertTrue(real_outbox.exists())
                    self.assertTrue(state_tmp.exists())
                    self.assertTrue(real_state.exists())
                self.assertEqual(recon._fence_token, 1)
                self.assertEqual(cumulative_inspect, [1, 1, 1])
                self.assertEqual(cumulative_classify, [1, 1, 1])

                # Rounds 4-5: mutate outbox temp to a different pending payload -> re-inspect once, still kept
                ret_tmp.write_bytes(_make_pending_bytes("v2-longer-payload"))
                os.utime(ret_tmp, ns=(old_ns, old_ns))
                recon.reconcile_once()
                self.assertEqual(len(inspect_calls), 2)
                self.assertTrue(ret_tmp.exists())
                recon.reconcile_once()
                self.assertEqual(len(inspect_calls), 2)
                self.assertEqual(len(classify_calls), 1)
                self.assertTrue(ret_tmp.exists())

                # Leadership epoch advance (fence 1 -> 2) triggers one fresh inspection
                self.assertTrue(leader_store.release(recon._reconciler_id, recon._fence_token))
                recon.reconcile_once()
                self.assertEqual(recon._fence_token, 2)
                self.assertEqual(len(inspect_calls), 3)
                self.assertEqual(len(classify_calls), 2)
                recon.reconcile_once()
                self.assertEqual(len(inspect_calls), 3)
                self.assertEqual(len(classify_calls), 2)

                # Non-outbox target changes to match state_tmp -> re-evaluated and removed
                real_state.write_text(json.dumps({"pending_fill_publications": [], "rev": 2}))
                recon.reconcile_once()
                self.assertEqual(len(classify_calls), 3)
                self.assertFalse(state_tmp.exists())
                self.assertTrue(ret_tmp.exists())
                self.assertTrue(real_state.exists())

                # Mutate outbox temp to valid empty-pending -> re-inspected, removed, cache cleared
                ret_tmp.write_text(
                    json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": []})
                )
                os.utime(ret_tmp, ns=(old_ns, old_ns))
                recon.reconcile_once()
                self.assertEqual(len(inspect_calls), 4)
                self.assertFalse(ret_tmp.exists())
                self.assertNotIn(str(ret_tmp), recon._kept_retired_temp_cache)

    def test_inactive_sweep_preserves_orphan_outbox_with_duplicate_top_level_chains_or_excess_keys(
        self,
    ) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        now_ns = time.time_ns()
        old_ns = now_ns - 48 * 3600 * 10**9

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
            )

            dup_before = root / f"{_binding_state_filename('dup-before')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            dup_before.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"chains":{"j1":{"event_id":"e1"}},"chains":{},"pending":[]}',
                encoding="utf-8",
            )
            os.utime(dup_before, ns=(old_ns, old_ns))

            dup_after = root / f"{_binding_state_filename('dup-after')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            dup_after.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"pending":[],"chains":{"j1":{"event_id":"e1"}},"chains":{}}',
                encoding="utf-8",
            )
            os.utime(dup_after, ns=(old_ns, old_ns))

            excess_keys = root / f"{_binding_state_filename('excess-keys')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            extra = ",".join(f'"k{i}":0' for i in range(1030))
            excess_keys.write_text(
                f'{{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[],{extra}}}',
                encoding="utf-8",
            )
            os.utime(excess_keys, ns=(old_ns, old_ns))

            clean_empty = root / f"{_binding_state_filename('clean-empty')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            clean_empty.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                        "next_admission_no": 1,
                        "chains": {},
                        "pending": [],
                    }
                ),
                encoding="utf-8",
            )
            os.utime(clean_empty, ns=(old_ns, old_ns))

            removed = recon._sweep_inactive_binding_stale_temps(
                desired_bindings={},
                active_ids=set(),
                now_ns=now_ns,
            )
            self.assertEqual(removed, [clean_empty])
            self.assertFalse(clean_empty.exists())
            self.assertTrue(dup_before.exists())
            self.assertTrue(dup_after.exists())
            self.assertTrue(excess_keys.exists())

    def test_reconcile_once_handles_surrogate_pair_and_lone_surrogate_retired_outbox_temps(
        self,
    ) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        now_ns = time.time_ns()
        old_ns = now_ns - 48 * 3600 * 10**9

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            store = _unit_leader_store()

            # Exact Codex P2 repro: json.dumps emits \ud83d\ude80 for rocket emoji key.
            unknown_pair = root / f"{_binding_state_filename('aaa-unknown-pair')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            unknown_pair.write_text(
                json.dumps(
                    {
                        "schema_version": "unknown",
                        "pending": [{"id": "p1"}],
                        "🚀": 1,
                    },
                    ensure_ascii=True,
                ),
                encoding="utf-8",
            )
            os.utime(unknown_pair, ns=(old_ns, old_ns))

            dup_pair = root / f"{_binding_state_filename('bbb-dup-pair')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            dup_pair.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"pending":[],"🚀":1,"\\ud83d\\ude80":2}',
                encoding="utf-8",
            )
            os.utime(dup_pair, ns=(old_ns, old_ns))

            lone_surr = root / f"{_binding_state_filename('ccc-lone-surr')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            lone_surr.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"pending":[],"\\ud83d":1}',
                encoding="utf-8",
            )
            os.utime(lone_surr, ns=(old_ns, old_ns))

            normal_r1 = root / f"{_binding_state_filename('zzz-normal-1')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            normal_r1.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                        "pending": [],
                    }
                ),
                encoding="utf-8",
            )
            os.utime(normal_r1, ns=(old_ns, old_ns))

            recon = PaperFleetReconciler(
                runtime_manager_url="http://rm:8081",
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="surrogate-repro",
            )
            with patch.object(recon, "_fetch_fleet_state", return_value=([], [], [])):
                # Round 1: must not raise UnicodeEncodeError; cleans zzz-normal-1
                recon.reconcile_once()
                self.assertTrue(unknown_pair.exists())
                self.assertTrue(dup_pair.exists())
                self.assertTrue(lone_surr.exists())
                self.assertFalse(normal_r1.exists())

                # Round 2: new normal retired candidate added (via retired binding cleanup)
                retired_b2 = _make_binding("zzz-normal-2", status="retired")
                b2_outbox = root / f"{_binding_state_filename('zzz-normal-2')}.lifecycle-outbox.json"
                b2_outbox.write_text(
                    json.dumps(
                        {
                            "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                            "pending": [],
                        }
                    ),
                    encoding="utf-8",
                )
                os.utime(b2_outbox, ns=(old_ns, old_ns))
                b2_tmp = b2_outbox.with_name(f"{b2_outbox.name}.{uuid.uuid4().hex}.tmp")
                b2_tmp.write_text(
                    json.dumps(
                        {
                            "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                            "pending": [],
                        }
                    ),
                    encoding="utf-8",
                )
                os.utime(b2_tmp, ns=(old_ns, old_ns))
                with patch.object(
                    recon, "_fetch_fleet_state", return_value=([], ["zzz-normal-2"], [retired_b2])
                ):
                    recon.reconcile_once()
                self.assertTrue(unknown_pair.exists())
                self.assertTrue(dup_pair.exists())
                self.assertTrue(lone_surr.exists())
                self.assertFalse(b2_tmp.exists())
                self.assertFalse(b2_outbox.exists())

    def test_retired_outbox_short_reads_and_premature_eof_preserve_pending_and_reclaim_truncated(
        self,
    ) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        now_ns = time.time_ns()
        old_ns = now_ns - 48 * 3600 * 10**9
        real_read = os.read

        def _make_hook(mode_by_id: dict[tuple[int, int], str]):
            counts: dict[tuple[int, int], int] = {}

            def _hook(fd: int, n: int) -> bytes:
                try:
                    st = os.fstat(fd)
                    key = (st.st_dev, st.st_ino)
                except OSError:
                    key = None
                mode = mode_by_id.get(key) if key is not None else None
                if mode is None:
                    return real_read(fd, n)
                cnt = counts.get(key, 0) + 1
                counts[key] = cnt
                if mode == "first_128" and cnt == 1:
                    return real_read(fd, min(n, 128))
                if mode == "tail_128" and cnt == 2:
                    return real_read(fd, min(n, 128))
                if mode == "eof_first" and cnt == 1:
                    return b""
                if mode == "repeat_128":
                    return real_read(fd, min(n, 128))
                return real_read(fd, n)

            return _hook

        def _id(path: Path) -> tuple[int, int]:
            st = path.lstat()
            return (st.st_dev, st.st_ino)

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            seed_path = root / "seed-outbox.json"
            ob = LifecycleTelemetryOutbox(seed_path)
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now="2026-12-25T00:00:00Z",
            )
            ob.admit(
                payload={
                    "event_id": env["event_id"],
                    "aggregate_type": "trade_journey",
                    "aggregate_id": env["journey_id"],
                    "sequence_no": 1,
                    "causal_parent_id": env["causation_event_id"],
                    "correlation_envelope": env,
                },
                journey_id=env["journey_id"],
                checkpoint={
                    "sequence_no": 1,
                    "event_id": env["event_id"],
                    "correlation_envelope": env,
                },
            )
            small_pending_bytes = seed_path.read_bytes()
            seed_path.unlink()
            small_payload = json.loads(small_pending_bytes.decode("utf-8"))
            large_payload = dict(small_payload)
            large_payload["pad"] = "p" * 5000
            large_pending_bytes = json.dumps(large_payload).encode("utf-8")
            self.assertGreater(len(large_pending_bytes), 4096)

            bid_small = "retired-short-small"
            bid_large = "retired-short-large"
            bid_eof = "retired-short-eof"
            bid_trunc = "retired-short-trunc"

            tmp_small = root / f"{_binding_state_filename(bid_small)}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            tmp_small.write_bytes(small_pending_bytes)
            os.utime(tmp_small, ns=(old_ns, old_ns))

            tmp_large = root / f"{_binding_state_filename(bid_large)}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            tmp_large.write_bytes(large_pending_bytes)
            os.utime(tmp_large, ns=(old_ns, old_ns))

            tmp_eof = root / f"{_binding_state_filename(bid_eof)}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            tmp_eof.write_bytes(small_pending_bytes)
            os.utime(tmp_eof, ns=(old_ns, old_ns))

            tmp_trunc = root / f"{_binding_state_filename(bid_trunc)}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            tmp_trunc.write_bytes(small_pending_bytes[:120])
            os.utime(tmp_trunc, ns=(old_ns, old_ns))

            hooks = {
                _id(tmp_small): "first_128",
                _id(tmp_large): "tail_128",
                _id(tmp_eof): "eof_first",
                _id(tmp_trunc): "repeat_128",
            }
            recon = PaperFleetReconciler(
                runtime_manager_url="http://rm:8081",
                performance_state_root=str(root),
                poll_interval_seconds=999,
            )
            with patch("os.read", side_effect=_make_hook(hooks)):
                recon._cleanup_retired_state_files(
                    [
                        _make_binding(bid_small, status="retired"),
                        _make_binding(bid_large, status="retired"),
                        _make_binding(bid_eof, status="retired"),
                        _make_binding(bid_trunc, status="retired"),
                    ],
                    desired_ids=set(),
                    active_ids=set(),
                )

            self.assertTrue(tmp_small.exists())
            self.assertEqual(tmp_small.read_bytes(), small_pending_bytes)
            self.assertTrue(tmp_large.exists())
            self.assertEqual(tmp_large.read_bytes(), large_pending_bytes)
            self.assertTrue(tmp_eof.exists())
            self.assertEqual(tmp_eof.read_bytes(), small_pending_bytes)
            self.assertFalse(tmp_trunc.exists())

            # Also verify reconcile_once inactive sweep preserves the small first-128 pending outbox
            store = _unit_leader_store()
            recon2 = PaperFleetReconciler(
                runtime_manager_url="http://rm:8081",
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="short-read-reconcile",
            )
            with patch("os.read", side_effect=_make_hook({_id(tmp_small): "first_128"})), patch.object(
                recon2, "_fetch_fleet_state", return_value=([], [], [])
            ):
                recon2.reconcile_once()
            self.assertTrue(tmp_small.exists())

    def test_retired_cleanup_guards_mid_sweep_admit_mutations_and_fence_loss(self) -> None:
        import paper_fleet_reconciler as pfr_mod
        from paper_fleet_reconciler import (
            InMemoryFencedLeaderStore,
            PaperFleetReconciler,
            _binding_state_filename,
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        now_ns = time.time_ns()
        old_ns = now_ns - 48 * 3600 * 10**9
        real_inspect = pfr_mod.inspect_json_object_file
        empty_v1 = {
            "schema_version": "paper_lifecycle_telemetry_outbox.v1",
            "next_admission_no": 1,
            "chains": {},
            "pending": [],
        }

        def _admit_one(ob: LifecycleTelemetryOutbox, note: str) -> dict:
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now="2026-12-27T00:00:00Z",
            )
            ob.admit(
                payload={
                    "event_id": env["event_id"],
                    "aggregate_type": "trade_journey",
                    "aggregate_id": env["journey_id"],
                    "sequence_no": 1,
                    "causal_parent_id": env["causation_event_id"],
                    "correlation_envelope": env,
                    "note": note,
                },
                journey_id=env["journey_id"],
                checkpoint={
                    "sequence_no": 1,
                    "event_id": env["event_id"],
                    "correlation_envelope": env,
                },
            )
            return env

        def _write_old_empty_tmp(outbox: Path, suffix: str = "12345678") -> Path:
            tmp = outbox.with_name(f"{outbox.name}.{suffix}.tmp")
            tmp.write_text(json.dumps(empty_v1), encoding="utf-8")
            os.utime(tmp, ns=(old_ns, old_ns))
            return tmp

        # 1. Mid-sweep real LifecycleTelemetryOutbox.admit() when real outbox starts ABSENT
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-mid-admit-absent"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            ob = LifecycleTelemetryOutbox(outbox)
            self.assertFalse(outbox.exists())
            tmp = _write_old_empty_tmp(outbox)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-absent-admit",
            )
            state_seen: dict = {"done": False, "env": None, "pending_before_return": None}

            def _wrap_absent(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not state_seen["done"] and Path(path) == tmp:
                    state_seen["done"] = True
                    state_seen["env"] = _admit_one(ob, "mid-sweep-absent")
                    state_seen["pending_before_return"] = len(
                        json.loads(outbox.read_text(encoding="utf-8"))["pending"]
                    )
                return res

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_absent), \
                 patch.object(
                     recon,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                 ):
                recon.reconcile_once()

            self.assertTrue(state_seen["done"])
            self.assertEqual(state_seen["pending_before_return"], 1)
            self.assertTrue(outbox.exists())
            self.assertTrue(tmp.exists())
            reloaded = json.loads(outbox.read_text(encoding="utf-8"))
            self.assertEqual(len(reloaded["pending"]), 1)
            self.assertEqual(reloaded["pending"][0]["event_id"], state_seen["env"]["event_id"])
            self.assertEqual(reloaded["pending"][0]["journey_id"], state_seen["env"]["journey_id"])

        # 2. Mid-sweep real LifecycleTelemetryOutbox.admit() when real outbox starts EMPTY (+ .lock)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-mid-admit-empty"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
            lock_file = outbox.with_name(f".{outbox.name}.lock")
            lock_file.write_text("", encoding="utf-8")
            ob = LifecycleTelemetryOutbox(outbox)
            tmp = _write_old_empty_tmp(outbox)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-empty-admit",
            )
            state_seen = {"done": False, "env": None, "pending_before_return": None}

            def _wrap_empty(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not state_seen["done"] and Path(path) == tmp:
                    state_seen["done"] = True
                    state_seen["env"] = _admit_one(ob, "mid-sweep-empty")
                    state_seen["pending_before_return"] = len(
                        json.loads(outbox.read_text(encoding="utf-8"))["pending"]
                    )
                return res

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_empty), \
                 patch.object(
                     recon,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                 ):
                recon.reconcile_once()

            self.assertTrue(state_seen["done"])
            self.assertEqual(state_seen["pending_before_return"], 1)
            self.assertTrue(outbox.exists())
            self.assertTrue(lock_file.exists())
            self.assertTrue(tmp.exists())
            reloaded = json.loads(outbox.read_text(encoding="utf-8"))
            self.assertEqual(len(reloaded["pending"]), 1)
            self.assertEqual(reloaded["pending"][0]["event_id"], state_seen["env"]["event_id"])
            self.assertEqual(reloaded["pending"][0]["journey_id"], state_seen["env"]["journey_id"])

        # 3a. Mid-sweep lease expiry + reconciler B takeover (simulated clock +60s)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-fence-lost"
            retired_binding = _make_binding(bid, status="retired")
            state = root / _binding_state_filename(bid)
            state.write_text(json.dumps({"pending_fill_publications": []}), encoding="utf-8")
            account_path = root / paper_account_state_filename(retired_binding)
            account_path.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_performance_ledger.v1",
                        "paper_account": paper_account_identity(retired_binding),
                        "binding_lineage": [bid],
                    }
                ),
                encoding="utf-8",
            )
            outbox = state.with_name(f"{state.name}.lifecycle-outbox.json")
            outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
            lock_file = outbox.with_name(f".{outbox.name}.lock")
            lock_file.write_text("", encoding="utf-8")
            tmp = _write_old_empty_tmp(outbox)
            inactive_outbox = root / f"{_binding_state_filename('inactive-orphan')}.lifecycle-outbox.json"
            inactive_tmp = _write_old_empty_tmp(inactive_outbox, suffix="87654321")

            store = InMemoryFencedLeaderStore()
            clock = {"now": 1_800_000_000.0}
            recon_a = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="reconciler-a",
                leader_lease_ttl_seconds=30.0,
            )
            recon_b = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="reconciler-b",
                leader_lease_ttl_seconds=30.0,
            )
            fence_seen: dict = {"done": False, "b_acquired": None, "b_token": None, "a_fence": None}

            def _wrap_fence(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not fence_seen["done"] and Path(path) == tmp:
                    fence_seen["done"] = True
                    clock["now"] += 60.0
                    fence_seen["b_acquired"] = recon_b.try_acquire_lease()
                    fence_seen["b_token"] = recon_b._fence_token
                    fence_seen["a_fence"] = recon_a._has_current_fence()
                return res

            with patch.object(pfr_mod.time, "time", side_effect=lambda: clock["now"]), \
                 patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_fence), \
                 patch.object(
                     recon_a,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [retired_binding]),
                 ):
                recon_a.reconcile_once()

            self.assertTrue(fence_seen["done"])
            self.assertTrue(fence_seen["b_acquired"])
            self.assertEqual(fence_seen["b_token"], 2)
            self.assertFalse(fence_seen["a_fence"])
            self.assertFalse(recon_a.is_leader)
            self.assertIsNone(recon_a._inactive_temp_sweep_fence)
            for keep in (tmp, outbox, state, lock_file, inactive_tmp):
                self.assertTrue(keep.exists(), keep)

        # 3b. Leader store validate() raising mid-sweep fails closed and preserves all files
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-fence-error"
            retired_binding = _make_binding(bid, status="retired")
            state = root / _binding_state_filename(bid)
            state.write_text(json.dumps({"pending_fill_publications": []}), encoding="utf-8")
            account_path = root / paper_account_state_filename(retired_binding)
            account_path.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_performance_ledger.v1",
                        "paper_account": paper_account_identity(retired_binding),
                        "binding_lineage": [bid],
                    }
                ),
                encoding="utf-8",
            )
            outbox = state.with_name(f"{state.name}.lifecycle-outbox.json")
            outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
            lock_file = outbox.with_name(f".{outbox.name}.lock")
            lock_file.write_text("", encoding="utf-8")
            tmp = _write_old_empty_tmp(outbox)
            store = InMemoryFencedLeaderStore()
            real_validate = store.validate
            trip = {"raised": False}

            def _flaky_validate(holder: str, token: int) -> bool:
                if trip["raised"]:
                    raise RuntimeError("lease backend unavailable")
                return real_validate(holder, token)

            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="reconciler-err",
            )

            def _wrap_err(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not trip["raised"] and Path(path) == tmp:
                    trip["raised"] = True
                return res

            with patch.object(store, "validate", side_effect=_flaky_validate), \
                 patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_err), \
                 patch.object(
                     recon,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [retired_binding]),
                 ):
                recon.reconcile_once()

            self.assertTrue(trip["raised"])
            self.assertFalse(recon.is_leader)
            self.assertIsNone(recon._inactive_temp_sweep_fence)
            for keep in (tmp, outbox, state, lock_file):
                self.assertTrue(keep.exists(), keep)

        # 4a. New fresh temp sibling appearing mid-sweep aborts cleanup
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-new-temp"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
            lock_file = outbox.with_name(f".{outbox.name}.lock")
            lock_file.write_text("", encoding="utf-8")
            tmp = _write_old_empty_tmp(outbox)
            new_tmp = outbox.with_name(f"{outbox.name}.abcdef01.tmp")
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-new-temp",
            )
            created = {"done": False}

            def _wrap_new_temp(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not created["done"] and Path(path) == tmp:
                    created["done"] = True
                    new_tmp.write_text(json.dumps(empty_v1), encoding="utf-8")
                return res

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_new_temp), \
                 patch.object(
                     recon,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                 ):
                recon.reconcile_once()

            self.assertTrue(created["done"])
            for keep in (outbox, lock_file, new_tmp):
                self.assertTrue(keep.exists(), keep)

        # 4b. Absent outbox created mid-sweep as empty file aborts cleanup
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-absent-created"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            tmp = _write_old_empty_tmp(outbox)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-absent-created",
            )
            created = {"done": False}

            def _wrap_absent_create(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not created["done"] and Path(path) == tmp:
                    created["done"] = True
                    outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
                return res

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_absent_create), \
                 patch.object(
                     recon,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                 ):
                recon.reconcile_once()

            self.assertTrue(created["done"])
            self.assertTrue(outbox.exists())
            self.assertTrue(tmp.exists())

        # 4c. Adopted state gaining pending_fill_publications mid-sweep aborts cleanup
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-state-mutated"
            retired_binding = _make_binding(bid, status="retired")
            state = root / _binding_state_filename(bid)
            state.write_text(json.dumps({"pending_fill_publications": []}), encoding="utf-8")
            account_path = root / paper_account_state_filename(retired_binding)
            account_path.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_performance_ledger.v1",
                        "paper_account": paper_account_identity(retired_binding),
                        "binding_lineage": [bid],
                    }
                ),
                encoding="utf-8",
            )
            outbox = state.with_name(f"{state.name}.lifecycle-outbox.json")
            outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
            tmp = _write_old_empty_tmp(outbox)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-state-mut",
            )
            mutated = {"done": False}

            def _wrap_state_mut(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not mutated["done"] and Path(path) == tmp:
                    mutated["done"] = True
                    state.write_text(
                        json.dumps({"pending_fill_publications": [{"fill_id": "f-1"}]}),
                        encoding="utf-8",
                    )
                return res

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_state_mut), \
                 patch.object(
                     recon,
                     "_fetch_fleet_state",
                     return_value=([], {bid}, [retired_binding]),
                 ):
                recon.reconcile_once()

            self.assertTrue(mutated["done"])
            self.assertTrue(outbox.exists())
            self.assertTrue(state.exists())
            self.assertEqual(
                json.loads(state.read_text(encoding="utf-8"))["pending_fill_publications"],
                [{"fill_id": "f-1"}],
            )

        # 5a. Unchanged normal cleanup control (outbox initially absent)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-control-absent"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            tmp = _write_old_empty_tmp(outbox)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-control-absent",
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertFalse(tmp.exists())
            self.assertFalse(outbox.exists())
            self.assertTrue(recon.is_leader)

        # 5b. Unchanged normal cleanup control (adopted clean state + empty outbox + .lock)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-control-full"
            retired_binding = _make_binding(bid, status="retired")
            state = root / _binding_state_filename(bid)
            state.write_text(json.dumps({"pending_fill_publications": []}), encoding="utf-8")
            outbox = state.with_name(f"{state.name}.lifecycle-outbox.json")
            outbox.write_text(json.dumps(empty_v1), encoding="utf-8")
            lock_file = outbox.with_name(f".{outbox.name}.lock")
            lock_file.write_text("", encoding="utf-8")
            books = outbox.with_name(f"{outbox.name}.member-books.json")
            books.write_text("{}", encoding="utf-8")
            account_path = root / paper_account_state_filename(retired_binding)
            account_path.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_performance_ledger.v1",
                        "paper_account": paper_account_identity(retired_binding),
                        "binding_lineage": [bid],
                    }
                ),
                encoding="utf-8",
            )
            tmp = _write_old_empty_tmp(outbox)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="reconciler-control-full",
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [retired_binding]),
            ):
                recon.reconcile_once()
            for gone in (tmp, outbox, state, lock_file):
                self.assertFalse(gone.exists(), gone)
            self.assertTrue(books.exists())
            self.assertTrue(account_path.exists())
            self.assertTrue(recon.is_leader)

    def test_retired_cleanup_and_atomic_write_text_mutual_exclusion_interleavings(self) -> None:
        import inspect
        import shutil
        import sys
        import threading
        import paper_fleet_reconciler as pfr_mod
        from paper_fleet_reconciler import (
            FileFencedLeaderStore,
            InMemoryFencedLeaderStore,
            PaperFleetReconciler,
            _binding_state_filename,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.foundation import reliable_delivery as rd_mod
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        pfr_file = os.path.abspath(pfr_mod.__file__)
        rd_file = os.path.abspath(rd_mod.__file__)

        def _func_line(fn: Any, needle: str) -> int:
            lines, start = inspect.getsourcelines(fn)
            for offset, text in enumerate(lines):
                if needle in text:
                    return start + offset
            raise AssertionError(f"line {needle!r} not found in {fn.__name__}")

        l_cleanup_guard = _func_line(
            PaperFleetReconciler._cleanup_retired_state_files,
            "with atomic_write_guard(outbox, blocking=False) as acquired:",
        )
        l_cleanup_unlink = _func_line(
            PaperFleetReconciler._cleanup_retired_state_files,
            "os.unlink(target)",
        )
        l_sweep_guard = _func_line(
            PaperFleetReconciler._sweep_safe_retired_temp_siblings,
            "with atomic_write_guard(target, blocking=False) as acquired:",
        )
        l_sweep_unlink = _func_line(
            PaperFleetReconciler._sweep_safe_retired_temp_siblings,
            "os.unlink(temp_path)",
        )
        l_rd_replace = _func_line(
            rd_mod.atomic_write_text,
            "os.replace(temporary, target)",
        )
        # `_atomic_write_dir_guard` is wrapped by @contextmanager.
        l_rd_flock = _func_line(
            rd_mod._atomic_write_dir_guard.__wrapped__,
            "fcntl.flock(directory_fd, mode)",
        )

        old_ns = time.time_ns() - 48 * 3600 * 10**9

        def _setup_outbox(root: Path, bid: str) -> tuple[Path, Path, LifecycleTelemetryOutbox]:
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            ob = LifecycleTelemetryOutbox(outbox)
            ob.verify_writable()
            tmp = outbox.with_name(f"{outbox.name}.tmp")
            shutil.copyfile(outbox, tmp)
            os.utime(tmp, ns=(old_ns, old_ns))
            return (outbox, tmp, ob)

        def _admit_one(ob: LifecycleTelemetryOutbox, note: str) -> dict:
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now="2026-12-27T00:00:00Z",
            )
            ob.admit(
                payload={
                    "event_id": env["event_id"],
                    "aggregate_type": "trade_journey",
                    "aggregate_id": env["journey_id"],
                    "sequence_no": 1,
                    "causal_parent_id": env["causation_event_id"],
                    "correlation_envelope": env,
                    "note": note,
                },
                journey_id=env["journey_id"],
                checkpoint={
                    "sequence_no": 1,
                    "event_id": env["event_id"],
                    "correlation_envelope": env,
                },
            )
            return env

        def _assert_reloaded_event(outbox: Path, env: dict) -> None:
            reloaded = LifecycleTelemetryOutbox(outbox)
            pending = reloaded.pending()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["event_id"], env["event_id"])
            self.assertEqual(pending[0]["journey_id"], env["journey_id"])

        def _make_recon(root: Path, rid: str, leader_store: Any = None) -> PaperFleetReconciler:
            return PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=leader_store if leader_store is not None else InMemoryFencedLeaderStore(),
                reconciler_id=rid,
            )

        # A1: cleaner paused inside atomic_write_guard right before os.unlink(target);
        # writer must block on directory flock until cleaner finishes, then commit cleanly.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "mutex-a1"
            outbox, tmp, ob = _setup_outbox(root, bid)
            recon = _make_recon(root, "mutex-a1")
            c_paused = threading.Event()
            c_resume = threading.Event()
            w_at_flock = threading.Event()
            w_done = threading.Event()
            c_hit = {"done": False}
            w_hit = {"done": False}
            c_errs: list[BaseException] = []
            w_errs: list[BaseException] = []
            w_env: dict = {}

            def _c_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not c_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == pfr_file
                    and frame.f_lineno == l_cleanup_unlink
                ):
                    c_hit["done"] = True
                    c_paused.set()
                    c_resume.wait(timeout=10.0)
                return _c_trace

            def _w_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not w_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == rd_file
                    and frame.f_lineno == l_rd_flock
                ):
                    w_hit["done"] = True
                    w_at_flock.set()
                return _w_trace

            def _cleaner() -> None:
                sys.settrace(_c_trace)
                try:
                    with patch.object(
                        recon,
                        "_fetch_fleet_state",
                        return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                    ):
                        recon.reconcile_once()
                except BaseException as exc:  # noqa: BLE001
                    c_errs.append(exc)
                finally:
                    sys.settrace(None)

            def _writer() -> None:
                sys.settrace(_w_trace)
                try:
                    w_env["env"] = _admit_one(ob, "a1")
                except BaseException as exc:  # noqa: BLE001
                    w_errs.append(exc)
                finally:
                    w_done.set()
                    sys.settrace(None)

            ct = threading.Thread(target=_cleaner)
            wt = threading.Thread(target=_writer)
            ct.start()
            try:
                self.assertTrue(c_paused.wait(timeout=10.0))
                wt.start()
                self.assertTrue(w_at_flock.wait(timeout=10.0))
                self.assertFalse(w_done.wait(timeout=0.1))
            finally:
                c_resume.set()
                ct.join(timeout=15.0)
                if wt.ident is not None:
                    wt.join(timeout=15.0)
            self.assertFalse(ct.is_alive())
            self.assertFalse(wt.is_alive())
            self.assertEqual(c_errs, [])
            self.assertEqual(w_errs, [])
            self.assertTrue(c_hit["done"] and w_hit["done"])
            self.assertTrue(outbox.exists())
            self.assertFalse(tmp.exists())
            _assert_reloaded_event(outbox, w_env["env"])

        # A2: cleaner paused right before acquiring atomic_write_guard in _cleanup_retired_state_files;
        # writer completes full admit() first -> cleaner sees mutation under guard and keeps outbox.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "mutex-a2"
            outbox, tmp, ob = _setup_outbox(root, bid)
            recon = _make_recon(root, "mutex-a2")
            c_paused = threading.Event()
            c_resume = threading.Event()
            c_hit = {"done": False}
            c_errs: list[BaseException] = []

            def _c_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not c_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == pfr_file
                    and frame.f_lineno == l_cleanup_guard
                ):
                    c_hit["done"] = True
                    c_paused.set()
                    c_resume.wait(timeout=10.0)
                return _c_trace

            def _cleaner() -> None:
                sys.settrace(_c_trace)
                try:
                    with patch.object(
                        recon,
                        "_fetch_fleet_state",
                        return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                    ):
                        recon.reconcile_once()
                except BaseException as exc:  # noqa: BLE001
                    c_errs.append(exc)
                finally:
                    sys.settrace(None)

            ct = threading.Thread(target=_cleaner)
            ct.start()
            try:
                self.assertTrue(c_paused.wait(timeout=10.0))
                old_ino = outbox.stat().st_ino
                env = _admit_one(ob, "a2")
                new_ino = outbox.stat().st_ino
                self.assertNotEqual(old_ino, new_ino)
                self.assertEqual(len(json.loads(outbox.read_text(encoding="utf-8"))["pending"]), 1)
            finally:
                c_resume.set()
                ct.join(timeout=15.0)
            self.assertFalse(ct.is_alive())
            self.assertEqual(c_errs, [])
            self.assertTrue(c_hit["done"])
            self.assertTrue(outbox.exists())
            self.assertEqual(outbox.stat().st_ino, new_ino)
            self.assertFalse(tmp.exists())
            _assert_reloaded_event(outbox, env)

        # B1: cleaner paused right before acquiring atomic_write_guard in _sweep_safe_retired_temp_siblings;
        # writer writes & fsyncs pending=1 into same tmp and pauses before os.replace -> cleaner must
        # fail to acquire guard and leave tmp intact so writer's os.replace succeeds cleanly.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "mutex-b1"
            outbox, tmp, ob = _setup_outbox(root, bid)
            recon = _make_recon(root, "mutex-b1")
            c_paused = threading.Event()
            c_resume = threading.Event()
            w_paused = threading.Event()
            w_resume = threading.Event()
            c_hit = {"done": False}
            w_hit = {"done": False}
            c_errs: list[BaseException] = []
            w_errs: list[BaseException] = []
            w_env: dict = {}

            def _c_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not c_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == pfr_file
                    and frame.f_lineno == l_sweep_guard
                ):
                    c_hit["done"] = True
                    c_paused.set()
                    c_resume.wait(timeout=10.0)
                return _c_trace

            def _w_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not w_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == rd_file
                    and frame.f_lineno == l_rd_replace
                ):
                    w_hit["done"] = True
                    w_paused.set()
                    w_resume.wait(timeout=10.0)
                return _w_trace

            def _cleaner() -> None:
                sys.settrace(_c_trace)
                try:
                    with patch.object(
                        recon,
                        "_fetch_fleet_state",
                        return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                    ):
                        recon.reconcile_once()
                except BaseException as exc:  # noqa: BLE001
                    c_errs.append(exc)
                finally:
                    sys.settrace(None)

            def _writer() -> None:
                sys.settrace(_w_trace)
                try:
                    w_env["env"] = _admit_one(ob, "b1")
                except BaseException as exc:  # noqa: BLE001
                    w_errs.append(exc)
                finally:
                    sys.settrace(None)

            ct = threading.Thread(target=_cleaner)
            wt = threading.Thread(target=_writer)
            ct.start()
            try:
                self.assertTrue(c_paused.wait(timeout=10.0))
                wt.start()
                self.assertTrue(w_paused.wait(timeout=10.0))
                self.assertEqual(len(json.loads(tmp.read_text(encoding="utf-8"))["pending"]), 1)
                c_resume.set()
                ct.join(timeout=15.0)
                self.assertFalse(ct.is_alive())
                self.assertTrue(tmp.exists())
                self.assertEqual(len(json.loads(tmp.read_text(encoding="utf-8"))["pending"]), 1)
                self.assertTrue(outbox.exists())
            finally:
                c_resume.set()
                w_resume.set()
                if ct.is_alive():
                    ct.join(timeout=15.0)
                if wt.ident is not None:
                    wt.join(timeout=15.0)
            self.assertFalse(wt.is_alive())
            self.assertEqual(c_errs, [])
            self.assertEqual(w_errs, [])
            self.assertTrue(c_hit["done"] and w_hit["done"])
            self.assertTrue(outbox.exists())
            self.assertFalse(tmp.exists())
            _assert_reloaded_event(outbox, w_env["env"])

        # B2: cleaner paused inside atomic_write_guard right before os.unlink(temp_path);
        # writer blocks on directory flock until cleaner finishes temp unlink, then commits cleanly.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "mutex-b2"
            outbox, tmp, ob = _setup_outbox(root, bid)
            recon = _make_recon(root, "mutex-b2")
            c_paused = threading.Event()
            c_resume = threading.Event()
            w_at_flock = threading.Event()
            w_done = threading.Event()
            c_hit = {"done": False}
            w_hit = {"done": False}
            c_errs: list[BaseException] = []
            w_errs: list[BaseException] = []
            w_env: dict = {}

            def _c_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not c_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == pfr_file
                    and frame.f_lineno == l_sweep_unlink
                ):
                    c_hit["done"] = True
                    c_paused.set()
                    c_resume.wait(timeout=10.0)
                return _c_trace

            def _w_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not w_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == rd_file
                    and frame.f_lineno == l_rd_flock
                ):
                    w_hit["done"] = True
                    w_at_flock.set()
                return _w_trace

            def _cleaner() -> None:
                sys.settrace(_c_trace)
                try:
                    with patch.object(
                        recon,
                        "_fetch_fleet_state",
                        return_value=([], {bid}, [_make_binding(bid, status="retired")]),
                    ):
                        recon.reconcile_once()
                except BaseException as exc:  # noqa: BLE001
                    c_errs.append(exc)
                finally:
                    sys.settrace(None)

            def _writer() -> None:
                sys.settrace(_w_trace)
                try:
                    w_env["env"] = _admit_one(ob, "b2")
                except BaseException as exc:  # noqa: BLE001
                    w_errs.append(exc)
                finally:
                    w_done.set()
                    sys.settrace(None)

            ct = threading.Thread(target=_cleaner)
            wt = threading.Thread(target=_writer)
            ct.start()
            try:
                self.assertTrue(c_paused.wait(timeout=10.0))
                wt.start()
                self.assertTrue(w_at_flock.wait(timeout=10.0))
                self.assertFalse(w_done.wait(timeout=0.1))
            finally:
                c_resume.set()
                ct.join(timeout=15.0)
                if wt.ident is not None:
                    wt.join(timeout=15.0)
            self.assertFalse(ct.is_alive())
            self.assertFalse(wt.is_alive())
            self.assertEqual(c_errs, [])
            self.assertEqual(w_errs, [])
            self.assertTrue(c_hit["done"] and w_hit["done"])
            self.assertTrue(outbox.exists())
            self.assertFalse(tmp.exists())
            _assert_reloaded_event(outbox, w_env["env"])

        # Control: no contention removes both stale tmp and empty outbox.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "mutex-control"
            outbox, tmp, _ob = _setup_outbox(root, bid)
            recon = _make_recon(root, "mutex-control")
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertFalse(tmp.exists())
            self.assertFalse(outbox.exists())
            self.assertTrue(recon.is_leader)

        # Control: FileFencedLeaderStore in the same directory as performance_state_root
        # completes retired cleanup without deadlock.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "mutex-same-dir-leader"
            outbox, tmp, _ob = _setup_outbox(root, bid)
            leader_store = FileFencedLeaderStore(root / "leader.json")
            recon = _make_recon(root, "mutex-same-dir-leader", leader_store=leader_store)
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertFalse(tmp.exists())
            self.assertFalse(outbox.exists())
            self.assertTrue(recon.is_leader)

    def test_inactive_temp_sweep_retries_bounded_after_contention_without_rescanning_kept_files(
        self,
    ) -> None:
        import fcntl
        import inspect

        import services.foundation.reliable_delivery as rd_mod
        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr_mod
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            InMemoryFencedLeaderStore,
            PaperFleetReconciler,
            _INACTIVE_TEMP_SWEEP_MAX_RETRIES,
            _binding_state_filename,
        )

        self.assertEqual(_INACTIVE_TEMP_SWEEP_MAX_RETRIES, 5)
        old_ns = time.time_ns() - 48 * 3600 * 10**9
        recent_ns = time.time_ns() - 3600 * 10**9

        def _find_line(func, needle: str) -> int:
            src, start = inspect.getsourcelines(func)
            for offset, line in enumerate(src):
                if needle in line:
                    return start + offset
            raise AssertionError(f"needle not found: {needle}")

        def _write_temp(root: Path, bid: str, suffix: str, body: str, mtime_ns: int) -> tuple[str, Path]:
            outbox_name = f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            tmp = root / f".{outbox_name}.{suffix}.tmp"
            tmp.write_text(body, encoding="utf-8")
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
            return outbox_name, tmp

        truncated_body = '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":'
        perm_pending_body = json.dumps(
            {
                "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                "pending": [{"event_id": "keep-1"}],
            }
        )
        rd_file = os.path.abspath(rd_mod.__file__)
        l_rd_replace = _find_line(rd_mod.atomic_write_text, "os.replace(")

        # 1. Exact Codex contention-then-release repro (same token == 1) without re-inspecting perm keep.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            orphan_name, orphan_tmp = _write_temp(root, "orphan-r1", "12345678", truncated_body, old_ns)
            _perm_name, perm_tmp = _write_temp(root, "perm-r1", "abcdef01", perm_pending_body, old_ns)
            other = root / "paper-account-other.json"
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="r12-contention-repro",
            )
            real_sweep = recon._sweep_inactive_binding_stale_temps
            real_inspect = pfr_mod.inspect_json_object_file
            sweep_calls: List[Optional[set[str]]] = []
            inspect_counts: Dict[Path, int] = {}

            def _counting_sweep(*args, **kwargs):
                sweep_calls.append(kwargs.get("only_targets"))
                return real_sweep(*args, **kwargs)

            def _counting_inspect(path, *args, **kwargs):
                p = Path(path)
                inspect_counts[p] = inspect_counts.get(p, 0) + 1
                return real_inspect(path, *args, **kwargs)

            w_paused = threading.Event()
            w_resume = threading.Event()
            w_hit = {"done": False}
            w_errs: List[BaseException] = []

            def _w_trace(frame, event, _arg):
                if (
                    event == "line"
                    and not w_hit["done"]
                    and os.path.abspath(frame.f_code.co_filename) == rd_file
                    and frame.f_lineno == l_rd_replace
                ):
                    w_hit["done"] = True
                    w_paused.set()
                    w_resume.wait(timeout=10.0)
                return _w_trace

            def _writer() -> None:
                sys.settrace(_w_trace)
                try:
                    rd_mod.atomic_write_text(other, json.dumps({"ok": True}))
                except BaseException as exc:  # noqa: BLE001
                    w_errs.append(exc)
                finally:
                    sys.settrace(None)

            wt = threading.Thread(target=_writer)
            wt.start()
            self.assertTrue(w_paused.wait(timeout=10.0))
            try:
                with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                     patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep), \
                     patch.object(pfr_mod, "inspect_json_object_file", side_effect=_counting_inspect):
                    recon.reconcile_once()
                    self.assertEqual(recon._fence_token, 1)
                    self.assertIsNone(recon._inactive_temp_sweep_fence)
                    self.assertEqual(recon._inactive_temp_sweep_deferred_targets, {orphan_name})
                    self.assertEqual(len(sweep_calls), 1)
                    self.assertIsNone(sweep_calls[0])
                    self.assertEqual(inspect_counts.get(perm_tmp), 1)
                    self.assertTrue(orphan_tmp.exists())
                    self.assertTrue(perm_tmp.exists())

                    w_resume.set()
                    wt.join(timeout=10.0)
                    self.assertFalse(wt.is_alive())
                    self.assertEqual(w_errs, [])
                    self.assertEqual(json.loads(other.read_text(encoding="utf-8")), {"ok": True})

                    # Round 2 (same token == 1): targeted retry removes orphan without re-inspecting perm_tmp.
                    recon.reconcile_once()
                    self.assertEqual(recon._fence_token, 1)
                    self.assertFalse(orphan_tmp.exists())
                    self.assertTrue(perm_tmp.exists())
                    self.assertEqual(recon._inactive_temp_sweep_fence, 1)
                    self.assertEqual(recon._inactive_temp_sweep_deferred_targets, set())
                    self.assertEqual(len(sweep_calls), 2)
                    self.assertEqual(sweep_calls[1], {orphan_name})
                    self.assertEqual(inspect_counts.get(perm_tmp), 1)

                    # Rounds 3-4: no further sweeps.
                    recon.reconcile_once()
                    recon.reconcile_once()
                    self.assertEqual(len(sweep_calls), 2)
                    self.assertEqual(inspect_counts.get(perm_tmp), 1)
            finally:
                w_resume.set()
                if wt.is_alive():
                    wt.join(timeout=10.0)

        # 2. No-contention control: removes orphan on round 1, zero further sweeps.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _orphan_name, orphan_tmp = _write_temp(root, "orphan-ctrl", "12345678", truncated_body, old_ns)
            _perm_name, perm_tmp = _write_temp(root, "perm-ctrl", "abcdef01", perm_pending_body, old_ns)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="r12-no-contention",
            )
            real_sweep = recon._sweep_inactive_binding_stale_temps
            real_inspect = pfr_mod.inspect_json_object_file
            sweep_count = 0
            inspect_counts: Dict[Path, int] = {}

            def _counting_sweep(*args, **kwargs):
                nonlocal sweep_count
                sweep_count += 1
                return real_sweep(*args, **kwargs)

            def _counting_inspect(path, *args, **kwargs):
                p = Path(path)
                inspect_counts[p] = inspect_counts.get(p, 0) + 1
                return real_inspect(path, *args, **kwargs)

            with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                 patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep), \
                 patch.object(pfr_mod, "inspect_json_object_file", side_effect=_counting_inspect):
                recon.reconcile_once()
                self.assertFalse(orphan_tmp.exists())
                self.assertTrue(perm_tmp.exists())
                self.assertEqual(recon._inactive_temp_sweep_fence, 1)
                self.assertEqual(sweep_count, 1)
                self.assertEqual(inspect_counts.get(perm_tmp), 1)
                recon.reconcile_once()
                recon.reconcile_once()
                self.assertEqual(sweep_count, 1)
                self.assertEqual(inspect_counts.get(perm_tmp), 1)

        # 3. Definite-keep-only directory: pending, recent, and symlink temps finish on round 1.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _p_name, perm_tmp = _write_temp(root, "keep-pending", "11111111", perm_pending_body, old_ns)
            _r_name, recent_tmp = _write_temp(root, "keep-recent", "22222222", truncated_body, recent_ns)
            sym_name = f"{_binding_state_filename('keep-symlink')}.lifecycle-outbox.json"
            sym_target = root / "outside-target.json"
            sym_target.write_text("{}", encoding="utf-8")
            sym_tmp = root / f".{sym_name}.33333333.tmp"
            os.symlink(sym_target, sym_tmp)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="r12-definite-keeps",
            )
            real_sweep = recon._sweep_inactive_binding_stale_temps
            real_inspect = pfr_mod.inspect_json_object_file
            sweep_count = 0
            inspect_counts: Dict[Path, int] = {}

            def _counting_sweep(*args, **kwargs):
                nonlocal sweep_count
                sweep_count += 1
                return real_sweep(*args, **kwargs)

            def _counting_inspect(path, *args, **kwargs):
                p = Path(path)
                inspect_counts[p] = inspect_counts.get(p, 0) + 1
                return real_inspect(path, *args, **kwargs)

            with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                 patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep), \
                 patch.object(pfr_mod, "inspect_json_object_file", side_effect=_counting_inspect):
                recon.reconcile_once()
                self.assertEqual(recon._inactive_temp_sweep_fence, 1)
                self.assertEqual(recon._inactive_temp_sweep_deferred_targets, set())
                self.assertEqual(sweep_count, 1)
                self.assertEqual(inspect_counts.get(perm_tmp), 1)
                for _ in range(3):
                    recon.reconcile_once()
                self.assertEqual(sweep_count, 1)
                self.assertEqual(inspect_counts.get(perm_tmp), 1)
                self.assertTrue(perm_tmp.exists())
                self.assertTrue(recent_tmp.exists())
                self.assertTrue(sym_tmp.is_symlink())

        # 4. Bounded retry cap under persistent dir flock + fresh epoch recovery.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _orphan_name, orphan_tmp = _write_temp(root, "orphan-cap", "44444444", truncated_body, old_ns)
            store = InMemoryFencedLeaderStore()
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="r12-retry-cap",
            )
            real_sweep = recon._sweep_inactive_binding_stale_temps
            sweep_count = 0

            def _counting_sweep(*args, **kwargs):
                nonlocal sweep_count
                sweep_count += 1
                return real_sweep(*args, **kwargs)

            dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX)
                with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                     patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep):
                    for cycle in range(1, 9):
                        recon.reconcile_once()
                        self.assertTrue(orphan_tmp.exists())
                        if cycle < 6:
                            self.assertIsNone(recon._inactive_temp_sweep_fence)
                            self.assertEqual(sweep_count, cycle)
                        else:
                            self.assertEqual(recon._inactive_temp_sweep_fence, 1)
                            self.assertEqual(recon._inactive_temp_sweep_deferred_targets, set())
                            self.assertEqual(sweep_count, 6)
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
                os.close(dir_fd)

            self.assertTrue(store.release(recon._reconciler_id, recon._fence_token))
            with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                 patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep):
                recon.reconcile_once()
            self.assertEqual(recon._fence_token, 2)
            self.assertEqual(recon._inactive_temp_sweep_fence, 2)
            self.assertFalse(orphan_tmp.exists())
            self.assertEqual(sweep_count, 7)

        # 5a. Retry re-verifies protection list (desired and excluded paused bindings).
        for mode in ("desired", "paused"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                bid = f"reprotected-{mode}"
                name, tmp = _write_temp(root, bid, "55555555", truncated_body, old_ns)
                recon = PaperFleetReconciler(
                    performance_state_root=str(root),
                    poll_interval_seconds=999,
                    leader_store=InMemoryFencedLeaderStore(),
                    reconciler_id=f"r12-{mode}",
                )
                dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    fcntl.flock(dir_fd, fcntl.LOCK_EX)
                    with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])):
                        recon.reconcile_once()
                    self.assertIsNone(recon._inactive_temp_sweep_fence)
                    self.assertEqual(recon._inactive_temp_sweep_deferred_targets, {name})
                finally:
                    fcntl.flock(dir_fd, fcntl.LOCK_UN)
                    os.close(dir_fd)

                if mode == "desired":
                    fleet = ([_make_binding(bid, status="active")], set(), [])
                else:
                    fleet = ([], {bid}, [_make_binding(bid, status="paused")])
                with patch.object(recon, "_fetch_fleet_state", return_value=fleet), \
                     patch.object(recon, "_start_worker", return_value=True):
                    recon.reconcile_once()
                self.assertTrue(tmp.exists())
                self.assertEqual(recon._inactive_temp_sweep_fence, 1)
                self.assertEqual(recon._inactive_temp_sweep_deferred_targets, set())

        # 5b. Retry re-verifies content/identity mutation and converts to definite keep.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            name, tmp = _write_temp(root, "mutated-retry", "66666666", truncated_body, old_ns)
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=InMemoryFencedLeaderStore(),
                reconciler_id="r12-mutated",
            )
            real_sweep = recon._sweep_inactive_binding_stale_temps
            sweep_count = 0

            def _counting_sweep(*args, **kwargs):
                nonlocal sweep_count
                sweep_count += 1
                return real_sweep(*args, **kwargs)

            dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX)
                with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                     patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep):
                    recon.reconcile_once()
                self.assertIsNone(recon._inactive_temp_sweep_fence)
                self.assertEqual(recon._inactive_temp_sweep_deferred_targets, {name})
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
                os.close(dir_fd)

            mutated_body = json.dumps(
                {
                    "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                    "pending": [{"event_id": "mutated"}],
                }
            )
            tmp.write_text(mutated_body, encoding="utf-8")
            os.utime(tmp, ns=(old_ns, old_ns))
            with patch.object(recon, "_fetch_fleet_state", return_value=([], set(), [])), \
                 patch.object(recon, "_sweep_inactive_binding_stale_temps", side_effect=_counting_sweep):
                recon.reconcile_once()
                self.assertTrue(tmp.exists())
                self.assertEqual(recon._inactive_temp_sweep_fence, 1)
                self.assertEqual(recon._inactive_temp_sweep_deferred_targets, set())
                self.assertEqual(sweep_count, 2)
                recon.reconcile_once()
                self.assertEqual(sweep_count, 2)

        # 5c. Leadership fence loss during retry aborts, demotes, and clears retry state.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            name, tmp = _write_temp(root, "fence-retry", "77777777", truncated_body, old_ns)
            clock = {"now": 1000.0}
            store = InMemoryFencedLeaderStore()
            recon_a = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="r12-fence-a",
            )
            recon_b = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=store,
                reconciler_id="r12-fence-b",
            )
            real_inspect = pfr_mod.inspect_json_object_file
            takeover = {"done": False, "b_acquired": False, "b_token": 0}

            def _wrap_inspect(path, *args, **kwargs):
                res = real_inspect(path, *args, **kwargs)
                if not takeover["done"] and Path(path) == tmp:
                    takeover["done"] = True
                    clock["now"] += 60.0
                    takeover["b_acquired"] = recon_b.try_acquire_lease()
                    takeover["b_token"] = recon_b._fence_token
                return res

            with patch.object(pfr_mod.time, "time", side_effect=lambda: clock["now"]):
                dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    fcntl.flock(dir_fd, fcntl.LOCK_EX)
                    with patch.object(recon_a, "_fetch_fleet_state", return_value=([], set(), [])):
                        recon_a.reconcile_once()
                    self.assertEqual(recon_a._fence_token, 1)
                    self.assertIsNone(recon_a._inactive_temp_sweep_fence)
                    self.assertEqual(recon_a._inactive_temp_sweep_deferred_targets, {name})
                finally:
                    fcntl.flock(dir_fd, fcntl.LOCK_UN)
                    os.close(dir_fd)

                with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_wrap_inspect), \
                     patch.object(recon_a, "_fetch_fleet_state", return_value=([], set(), [])):
                    recon_a.reconcile_once()

            self.assertTrue(takeover["done"])
            self.assertTrue(takeover["b_acquired"])
            self.assertEqual(takeover["b_token"], 2)
            self.assertTrue(tmp.exists())
            self.assertFalse(recon_a.is_leader)
            self.assertIsNone(recon_a._inactive_temp_sweep_fence)
            self.assertEqual(recon_a._inactive_temp_sweep_deferred_targets, set())

    def test_inactive_member_books_temp_sweep_creates_zero_lock_files_and_respects_existing_locks(
        self,
    ) -> None:
        import fcntl

        import services.paper_fleet_reconciler.paper_fleet_reconciler as pfr_mod
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            PaperFleetReconciler,
            _binding_state_filename,
        )

        now_ns = time.time_ns()
        old_ns = now_ns - 48 * 3600 * 10**9
        recent_ns = now_ns - 60 * 10**9

        def _member_books_tmp(root: Path, binding_id: str, mtime_ns: int) -> tuple[str, Path]:
            target_name = f"{_binding_state_filename(binding_id)}.lifecycle-outbox.json.member-books.json"
            tmp = root / f"{target_name}.tmp"
            tmp.write_text("{", encoding="utf-8")
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
            return target_name, tmp

        # 1. Exact Codex 4-binding repro: absent target & absent lock -> 0 new .lock files across 2 scans.
        with self.subTest("four_bindings_absent_target_and_lock_creates_zero_lock_files"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                recon = PaperFleetReconciler(performance_state_root=d, poll_interval_seconds=999)
                _, fresh_a = _member_books_tmp(root, "mb-fresh-a", recent_ns)
                _, fresh_b = _member_books_tmp(root, "mb-fresh-b", recent_ns)
                _, old_a = _member_books_tmp(root, "mb-old-a", old_ns)
                _, old_b = _member_books_tmp(root, "mb-old-b", old_ns)

                removed_1 = recon._sweep_inactive_binding_stale_temps(
                    desired_bindings={},
                    active_ids=set(),
                    now_ns=now_ns,
                )
                self.assertEqual(sorted(removed_1), sorted([old_a, old_b]))
                self.assertTrue(fresh_a.exists())
                self.assertTrue(fresh_b.exists())
                self.assertEqual(list(root.glob("*.lock")), [])

                removed_2 = recon._sweep_inactive_binding_stale_temps(
                    desired_bindings={},
                    active_ids=set(),
                    now_ns=now_ns,
                )
                self.assertEqual(removed_2, [])
                self.assertTrue(fresh_a.exists())
                self.assertTrue(fresh_b.exists())
                self.assertEqual(list(root.glob("*.lock")), [])

        # 2. Existing .lock file: defer while locked, reclaim after release, never unlink or create new locks.
        with self.subTest("existing_lock_contention_defers_and_preserves_lock"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                recon = PaperFleetReconciler(performance_state_root=d, poll_interval_seconds=999)
                target_name, old_tmp = _member_books_tmp(root, "mb-locked", old_ns)
                lock_path = root / f"{target_name}.lock"
                lock_path.write_text("", encoding="utf-8")

                with lock_path.open("r+") as holder:
                    fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
                    try:
                        deferred: Set[str] = set()
                        removed_1 = recon._sweep_inactive_binding_stale_temps(
                            desired_bindings={},
                            active_ids=set(),
                            now_ns=now_ns,
                            deferred_targets=deferred,
                        )
                    finally:
                        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

                self.assertEqual(removed_1, [])
                self.assertIn(target_name, deferred)
                self.assertTrue(old_tmp.exists())
                self.assertEqual(list(root.glob("*.lock")), [lock_path])

                deferred_2: Set[str] = set()
                removed_2 = recon._sweep_inactive_binding_stale_temps(
                    desired_bindings={},
                    active_ids=set(),
                    now_ns=now_ns,
                    deferred_targets=deferred_2,
                )
                self.assertEqual(removed_2, [old_tmp])
                self.assertEqual(deferred_2, set())
                self.assertFalse(old_tmp.exists())
                self.assertEqual(list(root.glob("*.lock")), [lock_path])

        # 3. Concurrent lock creation mid-sweep when initially absent -> defer and preserve temp & lock.
        with self.subTest("concurrent_lock_creation_mid_sweep_defers_and_preserves"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                recon = PaperFleetReconciler(performance_state_root=d, poll_interval_seconds=999)
                target_name, old_tmp = _member_books_tmp(root, "mb-race", old_ns)
                lock_path = root / f"{target_name}.lock"
                created = {"done": False}

                def _create_lock_then_invalid(path: Path) -> str:
                    if not created["done"]:
                        created["done"] = True
                        lock_path.write_text("", encoding="utf-8")
                    return "invalid"

                deferred: Set[str] = set()
                with patch.object(
                    pfr_mod,
                    "classify_json_object_file",
                    side_effect=_create_lock_then_invalid,
                ):
                    removed = recon._sweep_inactive_binding_stale_temps(
                        desired_bindings={},
                        active_ids=set(),
                        now_ns=now_ns,
                        deferred_targets=deferred,
                    )

                self.assertTrue(created["done"])
                self.assertEqual(removed, [])
                self.assertIn(target_name, deferred)
                self.assertTrue(old_tmp.exists())
                self.assertTrue(lock_path.exists())

        # 4. Symlink at .member-books.json.lock -> fail closed, keep both temp and symlink.
        with self.subTest("symlink_lock_fails_closed"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                recon = PaperFleetReconciler(performance_state_root=d, poll_interval_seconds=999)
                target_name, old_tmp = _member_books_tmp(root, "mb-symlink", old_ns)
                other = root / "real-target"
                other.write_text("keep", encoding="utf-8")
                lock_path = root / f"{target_name}.lock"
                os.symlink(other, lock_path)

                removed = recon._sweep_inactive_binding_stale_temps(
                    desired_bindings={},
                    active_ids=set(),
                    now_ns=now_ns,
                )
                self.assertEqual(removed, [])
                self.assertTrue(old_tmp.exists())
                self.assertTrue(lock_path.is_symlink())
                self.assertEqual(other.read_text(encoding="utf-8"), "keep")

    def test_reconcile_once_sweeps_safe_temps_for_retired_binding_with_pending_or_unverifiable_real_files(
        self,
    ) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        now_ns = time.time_ns()
        recent_ns = now_ns - 3600 * 10**9
        old_ns = now_ns - 48 * 3600 * 10**9

        def _make_pending_bytes(note: str) -> bytes:
            with tempfile.TemporaryDirectory() as sd:
                seed_path = Path(sd) / "seed-lifecycle-outbox.json"
                outbox = LifecycleTelemetryOutbox(seed_path)
                env = mint_trade_envelope(
                    {"tenant_id": "default", "environment": "paper"},
                    producer="paper_runtime",
                    now="2026-12-29T00:00:00Z",
                )
                outbox.admit(
                    payload={
                        "event_id": env["event_id"],
                        "aggregate_type": "trade_journey",
                        "aggregate_id": env["journey_id"],
                        "sequence_no": 1,
                        "causal_parent_id": env["causation_event_id"],
                        "correlation_envelope": env,
                        "note": note,
                    },
                    journey_id=env["journey_id"],
                    checkpoint={
                        "sequence_no": 1,
                        "event_id": env["event_id"],
                        "correlation_envelope": env,
                    },
                )
                return seed_path.read_bytes()

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            empty_outbox = json.dumps(
                {
                    "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                    "next_admission_no": 1,
                    "chains": {},
                    "pending": [],
                }
            )

            # (a) Retired binding with pending real outbox
            bid_a = "retired-pending-outbox"
            state_a = root / _binding_state_filename(bid_a)
            state_a.write_text(json.dumps({"pending_fill_publications": []}), encoding="utf-8")
            outbox_a = state_a.with_name(f"{state_a.name}.lifecycle-outbox.json")
            outbox_a_bytes = _make_pending_bytes("real-a")
            outbox_a.write_bytes(outbox_a_bytes)
            a_corrupt = root / f"{outbox_a.name}.11111111.tmp"
            a_corrupt.write_text("{truncated", encoding="utf-8")
            os.utime(a_corrupt, ns=(old_ns, old_ns))
            a_empty = root / f"{outbox_a.name}.22222222.tmp"
            a_empty.write_text(empty_outbox, encoding="utf-8")
            os.utime(a_empty, ns=(old_ns, old_ns))
            a_diff_pending = root / f"{outbox_a.name}.33333333.tmp"
            a_diff_pending.write_bytes(_make_pending_bytes("diff-pending-a"))
            os.utime(a_diff_pending, ns=(old_ns, old_ns))
            a_recent_corrupt = root / f"{outbox_a.name}.44444444.tmp"
            a_recent_corrupt.write_text("{truncated", encoding="utf-8")
            os.utime(a_recent_corrupt, ns=(recent_ns, recent_ns))

            # (b) Retired binding with pending_fill_publications in real state
            bid_b = "retired-pending-state"
            state_b = root / _binding_state_filename(bid_b)
            state_b_text = json.dumps({"pending_fill_publications": [{"fill_id": "f-1"}]})
            state_b.write_text(state_b_text, encoding="utf-8")
            outbox_b = state_b.with_name(f"{state_b.name}.lifecycle-outbox.json")
            outbox_b.write_text(empty_outbox, encoding="utf-8")
            b_corrupt = root / f"{outbox_b.name}.55555555.tmp"
            b_corrupt.write_text("{truncated", encoding="utf-8")
            os.utime(b_corrupt, ns=(old_ns, old_ns))

            # (c) Retired binding with corrupt/unverifiable real state
            bid_c = "retired-unverifiable-state"
            state_c = root / _binding_state_filename(bid_c)
            state_c.write_text("{truncated", encoding="utf-8")
            outbox_c = state_c.with_name(f"{state_c.name}.lifecycle-outbox.json")
            outbox_c.write_text(empty_outbox, encoding="utf-8")
            c_corrupt = root / f"{outbox_c.name}.66666666.tmp"
            c_corrupt.write_text("{truncated", encoding="utf-8")
            os.utime(c_corrupt, ns=(old_ns, old_ns))

            # (d) Paused binding with identical >48h corrupt temp must remain untouched
            bid_paused = "paused-must-keep"
            state_p = root / _binding_state_filename(bid_paused)
            state_p.write_text(json.dumps({"pending_fill_publications": []}), encoding="utf-8")
            outbox_p = state_p.with_name(f"{state_p.name}.lifecycle-outbox.json")
            outbox_p.write_text(empty_outbox, encoding="utf-8")
            p_corrupt = root / f"{outbox_p.name}.77777777.tmp"
            p_corrupt.write_text("{truncated", encoding="utf-8")
            os.utime(p_corrupt, ns=(old_ns, old_ns))

            excluded = [
                _make_binding(bid_a, status="retired"),
                _make_binding(bid_b, status="retired"),
                _make_binding(bid_c, status="retired"),
                _make_binding(bid_paused, status="paused"),
            ]
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {b["binding_id"] for b in excluded}, excluded),
            ):
                recon.reconcile_once()

            # Safe >48h corrupt / empty-pending temps reclaimed for retired bindings
            for gone in (a_corrupt, a_empty, b_corrupt, c_corrupt):
                self.assertFalse(gone.exists(), gone)
            # Real files, recent/differing temps, and paused binding temp preserved untouched
            for keep in (
                state_a,
                outbox_a,
                a_diff_pending,
                a_recent_corrupt,
                state_b,
                outbox_b,
                state_c,
                outbox_c,
                state_p,
                outbox_p,
                p_corrupt,
            ):
                self.assertTrue(keep.exists(), keep)
            self.assertEqual(outbox_a.read_bytes(), outbox_a_bytes)
            self.assertEqual(state_b.read_text(encoding="utf-8"), state_b_text)
            self.assertEqual(state_c.read_text(encoding="utf-8"), "{truncated")

    def test_reconcile_once_reclaims_byte_identical_retired_outbox_temp_and_keeps_differing_pending(
        self,
    ) -> None:
        import paper_fleet_reconciler as pfr_mod
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        now_ns = time.time_ns()
        recent_ns = now_ns - 3600 * 10**9
        old_ns = now_ns - 48 * 3600 * 10**9

        def _make_pending_bytes(note: str) -> bytes:
            with tempfile.TemporaryDirectory() as sd:
                seed_path = Path(sd) / "seed-lifecycle-outbox.json"
                outbox = LifecycleTelemetryOutbox(seed_path)
                env = mint_trade_envelope(
                    {"tenant_id": "default", "environment": "paper"},
                    producer="paper_runtime",
                    now="2026-12-29T00:00:00Z",
                )
                outbox.admit(
                    payload={
                        "event_id": env["event_id"],
                        "aggregate_type": "trade_journey",
                        "aggregate_id": env["journey_id"],
                        "sequence_no": 1,
                        "causal_parent_id": env["causation_event_id"],
                        "correlation_envelope": env,
                        "note": note,
                    },
                    journey_id=env["journey_id"],
                    checkpoint={
                        "sequence_no": 1,
                        "event_id": env["event_id"],
                        "correlation_envelope": env,
                    },
                )
                return seed_path.read_bytes()

        # 1. Byte-identical >48h removed, differing >48h kept, recent byte-identical kept, unreadable kept.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-identical-outbox"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            real_bytes = _make_pending_bytes("exact-payload")
            diff_bytes = _make_pending_bytes("other-payload")
            outbox.write_bytes(real_bytes)

            tmp_ident_old = root / f"{outbox.name}.aaaaaaaa.tmp"
            tmp_ident_old.write_bytes(real_bytes)
            os.utime(tmp_ident_old, ns=(old_ns, old_ns))

            tmp_diff_old = root / f"{outbox.name}.bbbbbbbb.tmp"
            tmp_diff_old.write_bytes(diff_bytes)
            os.utime(tmp_diff_old, ns=(old_ns, old_ns))

            tmp_ident_recent = root / f"{outbox.name}.cccccccc.tmp"
            tmp_ident_recent.write_bytes(real_bytes)
            os.utime(tmp_ident_recent, ns=(recent_ns, recent_ns))

            # Unreadable (lone surrogate) byte-identical temp on a separate retired binding stays kept.
            bid_u = "retired-unreadable-ident"
            outbox_u = root / f"{_binding_state_filename(bid_u)}.lifecycle-outbox.json"
            lone_bytes = b'{"schema_version":"paper_lifecycle_telemetry_outbox.v1","note":"\\ud800","pending":[]}'
            outbox_u.write_bytes(lone_bytes)
            tmp_u = root / f"{outbox_u.name}.dddddddd.tmp"
            tmp_u.write_bytes(lone_bytes)
            os.utime(tmp_u, ns=(old_ns, old_ns))

            excluded = [
                _make_binding(bid, status="retired"),
                _make_binding(bid_u, status="retired"),
            ]
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid, bid_u}, excluded),
            ):
                recon.reconcile_once()

            self.assertFalse(tmp_ident_old.exists())
            self.assertTrue(outbox.exists())
            self.assertEqual(outbox.read_bytes(), real_bytes)
            self.assertTrue(tmp_diff_old.exists())
            self.assertTrue(tmp_ident_recent.exists())
            self.assertTrue(outbox_u.exists())
            self.assertTrue(tmp_u.exists())

        # 2. Cache invalidation on real outbox update: differing temp kept/cached across rounds 1-2,
        #    then re-evaluated and removed once target matches temp byte-for-byte on round 3.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-outbox-cache-invalidation"
            outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            v1_bytes = _make_pending_bytes("v1")
            v2_bytes = _make_pending_bytes("v2-now-matching")
            outbox.write_bytes(v1_bytes)
            tmp = root / f"{outbox.name}.eeeeeeee.tmp"
            tmp.write_bytes(v2_bytes)
            os.utime(tmp, ns=(old_ns, old_ns))

            excluded = [_make_binding(bid, status="retired")]
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            real_inspect = pfr_mod.inspect_json_object_file
            inspect_calls: List[str] = []

            def _counting_inspect(path, *args, **kwargs):
                inspect_calls.append(str(path))
                return real_inspect(path, *args, **kwargs)

            with patch.object(pfr_mod, "inspect_json_object_file", side_effect=_counting_inspect), \
                 patch.object(recon, "_fetch_fleet_state", return_value=([], {bid}, excluded)):
                recon.reconcile_once()
                recon.reconcile_once()
                self.assertTrue(tmp.exists())
                self.assertEqual(len(inspect_calls), 1)
                # Direct same-fence call hits cache when target is unchanged.
                recon._sweep_safe_retired_temp_siblings(outbox, now_ns=now_ns, expected_fence=1)
                self.assertTrue(tmp.exists())
                self.assertEqual(len(inspect_calls), 1)
                # Update real outbox to match tmp byte-for-byte; cache key includes target_sig
                # so the very next same-fence sweep re-evaluates and removes the identical temp.
                outbox.write_bytes(v2_bytes)
                recon._sweep_safe_retired_temp_siblings(outbox, now_ns=now_ns, expected_fence=1)
                self.assertEqual(len(inspect_calls), 2)
                self.assertFalse(tmp.exists())
                self.assertEqual(outbox.read_bytes(), v2_bytes)

    def test_retired_17416364b_outbox_temp_identical_removed_and_differing_or_unreadable_kept(
        self,
    ) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        target_size = 17_416_364

        def _exact_outbox_bytes(marker: bytes, *, note: bytes = b"") -> bytes:
            prefix = (
                b'{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                b'"note":"' + note + b'","pending":[{"event_id":"evt-'
                + marker
                + b'","pad":"'
            )
            suffix = b'"}]}'
            pad_len = target_size - len(prefix) - len(suffix)
            self.assertGreater(pad_len, 0)
            payload = prefix + (b"a" * pad_len) + suffix
            self.assertEqual(len(payload), target_size)
            return payload

        old_ns = time.time_ns() - 90_000 * 1_000_000_000
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            bid_ident = "retired-17mb-ident"
            outbox_ident = root / f"{_binding_state_filename(bid_ident)}.lifecycle-outbox.json"
            ident_bytes = _exact_outbox_bytes(b"ident")
            outbox_ident.write_bytes(ident_bytes)
            tmp_ident = root / f"{outbox_ident.name}.11111111.tmp"
            tmp_ident.write_bytes(ident_bytes)
            os.utime(tmp_ident, ns=(old_ns, old_ns))

            bid_diff = "retired-17mb-diff"
            outbox_diff = root / f"{_binding_state_filename(bid_diff)}.lifecycle-outbox.json"
            diff_real_bytes = _exact_outbox_bytes(b"real1")
            diff_tmp_bytes = _exact_outbox_bytes(b"diff1")
            outbox_diff.write_bytes(diff_real_bytes)
            tmp_diff = root / f"{outbox_diff.name}.22222222.tmp"
            tmp_diff.write_bytes(diff_tmp_bytes)
            os.utime(tmp_diff, ns=(old_ns, old_ns))

            bid_unreadable = "retired-17mb-unreadable"
            outbox_unreadable = (
                root / f"{_binding_state_filename(bid_unreadable)}.lifecycle-outbox.json"
            )
            unreadable_bytes = _exact_outbox_bytes(b"lone1", note=b"\\ud800")
            outbox_unreadable.write_bytes(unreadable_bytes)
            tmp_unreadable = root / f"{outbox_unreadable.name}.33333333.tmp"
            tmp_unreadable.write_bytes(unreadable_bytes)
            os.utime(tmp_unreadable, ns=(old_ns, old_ns))

            excluded = [
                _make_binding(bid_ident, status="retired"),
                _make_binding(bid_diff, status="retired"),
                _make_binding(bid_unreadable, status="retired"),
            ]
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid_ident, bid_diff, bid_unreadable}, excluded),
            ):
                recon.reconcile_once()

            self.assertFalse(tmp_ident.exists())
            self.assertTrue(outbox_ident.exists())
            self.assertEqual(outbox_ident.read_bytes(), ident_bytes)

            self.assertTrue(tmp_diff.exists())
            self.assertTrue(outbox_diff.exists())
            self.assertEqual(tmp_diff.read_bytes(), diff_tmp_bytes)
            self.assertEqual(outbox_diff.read_bytes(), diff_real_bytes)

            self.assertTrue(tmp_unreadable.exists())
            self.assertTrue(outbox_unreadable.exists())
            self.assertEqual(tmp_unreadable.read_bytes(), unreadable_bytes)
            self.assertEqual(outbox_unreadable.read_bytes(), unreadable_bytes)

    def test_reconcile_once_preserves_unknown_schema_and_unverifiable_pending_outbox_with_controls(
        self,
    ) -> None:
        from paper_fleet_reconciler import (
            PaperFleetReconciler,
            _binding_state_filename,
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        old_ns = time.time_ns() - 48 * 3600 * 10**9

        def _make_pending_bytes(note: str) -> bytes:
            with tempfile.TemporaryDirectory() as sd:
                seed_path = Path(sd) / "seed-lifecycle-outbox.json"
                outbox = LifecycleTelemetryOutbox(seed_path)
                env = mint_trade_envelope(
                    {"tenant_id": "default", "environment": "paper"},
                    producer="paper_runtime",
                    now="2026-12-29T00:00:00Z",
                )
                outbox.admit(
                    payload={
                        "event_id": env["event_id"],
                        "aggregate_type": "trade_journey",
                        "aggregate_id": env["journey_id"],
                        "sequence_no": 1,
                        "causal_parent_id": env["causation_event_id"],
                        "correlation_envelope": env,
                        "note": note,
                    },
                    journey_id=env["journey_id"],
                    checkpoint={
                        "sequence_no": 1,
                        "event_id": env["event_id"],
                        "correlation_envelope": env,
                    },
                )
                return seed_path.read_bytes()

        # Cases 1-4 must fail closed: keep BOTH real outbox and 48h byte-identical .tmp.
        unverified_cases = [
            ("unknown-schema", json.dumps({"schema_version": "unknown", "unsent": [{"id": 42}]}).encode("utf-8")),
            ("v1-missing-pending", json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "unsent": [{"id": 42}]}).encode("utf-8")),
            ("v1-dict-pending", json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": {"id": 42}}).encode("utf-8")),
            ("v1-int-pending", json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": 0}).encode("utf-8")),
            ("schemaless-unsent", json.dumps({"unsent": [{"id": 42}]}).encode("utf-8")),
            ("schemaless-extra-key", json.dumps({"pending": [], "unsent": [{"id": 42}]}).encode("utf-8")),
        ]
        pending_v1_bytes = _make_pending_bytes("known-pending")
        empty_v1_bytes = json.dumps(
            {
                "schema_version": "paper_lifecycle_telemetry_outbox.v1",
                "next_admission_no": 1,
                "chains": {},
                "pending": [],
            }
        ).encode("utf-8")
        unknown_state_bytes = json.dumps(
            {"schema_version": "unknown", "unsent_fills": [{"id": 99}]}
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            excluded: List[Dict[str, Any]] = []
            unverified_paths: List[tuple[str, Path, Path, bytes]] = []
            for name, payload in unverified_cases:
                bid = f"retired-{name}"
                outbox = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
                tmp = root / f"{outbox.name}.aaaaaaaa.tmp"
                outbox.write_bytes(payload)
                tmp.write_bytes(payload)
                os.utime(tmp, ns=(old_ns, old_ns))
                excluded.append(_make_binding(bid, status="retired"))
                unverified_paths.append((bid, outbox, tmp, payload))

            # Case 5 control: known-schema non-empty pending -> .tmp removed, real kept.
            bid_pending = "retired-known-pending"
            outbox_pending = root / f"{_binding_state_filename(bid_pending)}.lifecycle-outbox.json"
            tmp_pending = root / f"{outbox_pending.name}.bbbbbbbb.tmp"
            outbox_pending.write_bytes(pending_v1_bytes)
            tmp_pending.write_bytes(pending_v1_bytes)
            os.utime(tmp_pending, ns=(old_ns, old_ns))
            excluded.append(_make_binding(bid_pending, status="retired"))

            # Case 6 control: known-schema empty pending -> both .tmp and real removed.
            bid_empty = "retired-known-empty"
            outbox_empty = root / f"{_binding_state_filename(bid_empty)}.lifecycle-outbox.json"
            tmp_empty = root / f"{outbox_empty.name}.cccccccc.tmp"
            outbox_empty.write_bytes(empty_v1_bytes)
            tmp_empty.write_bytes(empty_v1_bytes)
            os.utime(tmp_empty, ns=(old_ns, old_ns))
            excluded.append(_make_binding(bid_empty, status="retired"))

            # Case 7 defense-in-depth: adopted retired state with unknown schema kept.
            bid_state = "retired-unknown-state"
            state_binding = _make_binding(bid_state, status="retired")
            state_path = root / _binding_state_filename(bid_state)
            state_tmp = root / f"{state_path.name}.dddddddd.tmp"
            state_path.write_bytes(unknown_state_bytes)
            state_tmp.write_bytes(unknown_state_bytes)
            os.utime(state_tmp, ns=(old_ns, old_ns))
            account_path = root / paper_account_state_filename(state_binding)
            account_path.write_text(json.dumps({
                "schema_version": "paper_performance_ledger.v1",
                "paper_account": paper_account_identity(state_binding),
                "binding_lineage": [bid_state],
            }), encoding="utf-8")
            excluded.append(state_binding)

            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], set(), excluded),
            ):
                recon.reconcile_once()

            for bid, outbox, tmp, payload in unverified_paths:
                self.assertTrue(outbox.exists(), f"{bid} real outbox deleted")
                self.assertTrue(tmp.exists(), f"{bid} temp outbox deleted")
                self.assertEqual(outbox.read_bytes(), payload, bid)
                self.assertEqual(tmp.read_bytes(), payload, bid)

            self.assertFalse(tmp_pending.exists())
            self.assertTrue(outbox_pending.exists())
            self.assertEqual(outbox_pending.read_bytes(), pending_v1_bytes)

            self.assertFalse(tmp_empty.exists())
            self.assertFalse(outbox_empty.exists())

            self.assertTrue(state_path.exists())
            self.assertEqual(state_path.read_bytes(), unknown_state_bytes)

    def test_retirement_keeps_legacy_ledger_until_successor_adopts(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            reconciler = PaperFleetReconciler(performance_state_root=d)
            binding = _make_binding("old", status="retired")
            state = root / _binding_state_filename("old")
            state.write_text(json.dumps({"cash": 98765, "pending_fill_publications": []}))
            outbox = state.with_name(state.name + ".lifecycle-outbox.json")
            outbox.write_text(json.dumps({"pending": []}))
            reconciler._cleanup_retired_state_files([binding], desired_ids={"new"}, active_ids=set())
            self.assertTrue(state.exists())
            self.assertFalse(outbox.exists())

    def test_binding_id_cannot_escape_performance_state_root(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        state_root = Path("/data/runtime/paper-performance")
        recon = PaperFleetReconciler(
            performance_state_root=str(state_root),
            poll_interval_seconds=999,
        )
        hostile_ids = ("../../shared/binding", "..\\..\\shared\\binding")
        state_paths = {
            Path(
                recon._build_worker_env(_make_binding(binding_id))[
                    "PANTHEON_PERFORMANCE_STATE_PATH"
                ]
            )
            for binding_id in hostile_ids
        }

        # A binding id, even a hostile one, never creates a second book for
        # the same account. Outbox filenames remain independently path-safe.
        self.assertEqual(len(state_paths), 1)
        for state_path in state_paths:
            self.assertEqual(state_path.parent, state_root)
            self.assertNotIn("..", state_path.name)


class TestPaperPerformanceComposeWiring(unittest.TestCase):
    def test_fleet_and_static_runtimes_use_canonical_mark_source_and_state_volume(self) -> None:
        import yaml

        compose_path = REPO_ROOT / "docker-compose.yml"
        services = yaml.safe_load(compose_path.read_text(encoding="utf-8"))["services"]

        fleet = services["paper-fleet-reconciler"]
        fleet_env = fleet["environment"]
        self.assertEqual(
            fleet_env["PANTHEON_SOURCE_INGEST_URL"],
            "http://source-ingest:8097",
        )
        self.assertEqual(
            fleet_env["PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS"],
            "${PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS:-172800}",
        )
        self.assertEqual(
            fleet_env["PANTHEON_PERFORMANCE_STATE_ROOT"],
            "/data/runtime/paper-performance",
        )
        self.assertIn("runtime-data:/data/runtime", fleet["volumes"])
        self.assertEqual(
            fleet["depends_on"]["source-ingest"]["condition"],
            "service_healthy",
        )

        self.assertNotIn("pantheon-paper-runtime", services)
        self.assertIn("root", fleet["profiles"])


class TestPaperFleetReconcilerPortAllocation(unittest.TestCase):
    def test_ports_are_sequential_and_non_overlapping(self) -> None:
        wrapper = _InstrumentedReconciler(
            worker_base_port=9400,
            poll_interval_seconds=999,
        )
        wrapper.set_bindings([
            _make_binding("b-1"),
            _make_binding("b-2"),
            _make_binding("b-3"),
        ])
        wrapper.recon.reconcile_once()
        ports = [s["port"] for s in wrapper.spawned]
        self.assertEqual(sorted(ports), list(range(9400, 9403)))

    def test_freed_port_can_be_reused(self) -> None:
        wrapper = _InstrumentedReconciler(
            worker_base_port=9500,
            poll_interval_seconds=999,
        )
        wrapper.set_bindings([_make_binding("b-1")])
        wrapper.recon.reconcile_once()
        first_port = wrapper.spawned[0]["port"]

        # Remove binding → port freed
        wrapper.set_bindings([])
        wrapper.recon.reconcile_once()

        # Add a new binding → should reuse the freed port
        wrapper.set_bindings([_make_binding("b-2")])
        wrapper.recon.reconcile_once()
        second_port = wrapper.spawned[1]["port"]
        self.assertEqual(first_port, second_port)


class TestPaperFleetReconcilerSnapshot(unittest.TestCase):
    def test_snapshot_fields(self) -> None:
        wrapper = _InstrumentedReconciler(
            runtime_manager_url="http://rm:8081",
            worker_base_port=9600,
            poll_interval_seconds=15,
        )
        wrapper.set_bindings([_make_binding("b-001", runtime_id="rt-x", capital_pool_id="cp-x")])
        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["reconciler"], "paper_fleet_reconciler")
        self.assertIn("started_at", snap)
        self.assertIn("last_reconcile_at", snap)
        self.assertEqual(snap["cycle_count"], 1)
        self.assertEqual(snap["poll_interval_seconds"], 15)
        self.assertEqual(snap["runtime_manager_url"], "http://rm:8081")
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["running_count"], 1)

        worker = snap["workers"][0]
        self.assertEqual(worker["binding_id"], "b-001")
        self.assertEqual(worker["runtime_id"], "rt-x")
        self.assertEqual(worker["capital_pool_id"], "cp-x")
        self.assertEqual(worker["status"], "running")
        self.assertIsNotNone(worker["pid"])
        self.assertEqual(worker["restart_count"], 0)


class TestPaperFleetReconcilerFiltersPaperOnly(unittest.TestCase):
    def test_non_paper_bindings_are_ignored(self) -> None:
        # The fleet desired-state endpoint already scopes to paper (stage=paper).
        # Verify that the reconciler only starts workers for bindings returned in
        # the desired list — non-paper bindings in the excluded list are stopped,
        # not started.
        from paper_fleet_reconciler import PaperFleetReconciler

        class _TestFetch(PaperFleetReconciler):
            def _fetch_fleet_state(self):
                # Simulate the runtime-manager returning only the paper binding
                # in the desired list (canary/live filtered out by the endpoint).
                return (
                    [_make_binding("b-paper", deployment_mode="paper")],
                    set(),
                )

            def _spawn(self, binding_id, port, env):  # noqa: ANN001
                proc = _FakeProcess()
                return proc

        recon = _TestFetch(
            worker_base_port=9750,
            poll_interval_seconds=999,
            leader_store=_unit_leader_store(),
        )
        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["workers"][0]["binding_id"], "b-paper")


class TestPaperFleetReconcilerDegradedFetch(unittest.TestCase):
    """Fetch-failure safety: a runtime-manager outage must not evict live workers."""

    def _make_fail_reconciler(self):
        from paper_fleet_reconciler import PaperFleetReconciler

        state = {"bindings": [], "fail": False}
        spawned = []
        pid_counter = [300]

        class _R(PaperFleetReconciler):
            def _fetch_fleet_state(inner_self):
                if state["fail"]:
                    with inner_self._lock:
                        inner_self._last_error = (
                            "fleet desired state fetch failed: URLError: simulated"
                        )
                    return None
                return (list(state["bindings"]), set())

            def _spawn(inner_self, binding_id, port, env):
                pid = pid_counter[0]; pid_counter[0] += 1
                proc = _FakeProcess(pid=pid)
                spawned.append({"binding_id": binding_id, "pid": pid, "proc": proc})
                return proc

        recon = _R(
            poll_interval_seconds=999,
            worker_base_port=9800,
            max_restarts=2,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
            leader_store=_unit_leader_store(),
        )
        return recon, state, spawned

    def test_fetch_error_preserves_existing_workers(self) -> None:
        recon, state, spawned = self._make_fail_reconciler()
        state["bindings"] = [_make_binding("b-001")]
        recon.reconcile_once()
        self.assertEqual(recon.snapshot()["worker_count"], 1)

        state["fail"] = True
        recon.reconcile_once()

        snap = recon.snapshot()
        self.assertEqual(snap["worker_count"], 1, "fetch error must not evict live workers")
        self.assertEqual(snap["running_count"], 1)

    def test_fetch_error_preserves_last_error(self) -> None:
        recon, state, _spawned = self._make_fail_reconciler()
        state["fail"] = True
        snap = recon.reconcile_once()
        self.assertIsNotNone(snap["last_error"])
        self.assertIn("fetch failed", snap["last_error"])


class TestPaperFleetReconcilerRestartBackoff(unittest.TestCase):
    def test_restart_backoff_delays_second_restart(self) -> None:
        """restart_count=1 restart must not fire immediately when backoff>0."""
        wrapper = _InstrumentedReconciler(
            worker_base_port=9900,
            max_restarts=3,
            restart_backoff_seconds=60.0,  # large so the test window never crosses it
            drain_timeout_seconds=1,
            poll_interval_seconds=999,
        )
        wrapper.set_bindings([_make_binding("b-001")])

        # Cycle 1: start worker (restart_count=0)
        wrapper.recon.reconcile_once()
        self.assertEqual(len(wrapper.spawned), 1)

        # Kill first worker; restart_count=0 → backoff=0*60=0 → immediate restart
        wrapper.spawned[0]["proc"]._returncode = 1
        wrapper.recon.reconcile_once()
        self.assertEqual(len(wrapper.spawned), 2, "first restart should be immediate (backoff=0*60=0)")

        # Kill second worker; restart_count=1 → backoff=1*60=60s → must NOT restart yet
        wrapper.spawned[1]["proc"]._returncode = 1
        wrapper.recon.reconcile_once()
        self.assertEqual(len(wrapper.spawned), 2, "second restart must wait for backoff to elapse")


class TestPaperFleetReconcilerSignalQueueIsolation(unittest.TestCase):
    """Each spawned worker must receive a binding-scoped PANTHEON_SIGNAL_QUEUE_KEY."""

    def _make_recon(self) -> "PaperFleetReconciler":
        from paper_fleet_reconciler import PaperFleetReconciler
        return PaperFleetReconciler(
            runtime_manager_url="http://rm:8081",
            runtime_manager_token="tok",
            poll_interval_seconds=999,
        )

    def test_env_contains_binding_scoped_queue_key(self) -> None:
        recon = self._make_recon()
        binding = _make_binding("b-iso-001")
        env = recon._build_worker_env(binding)
        self.assertIn("PANTHEON_SIGNAL_QUEUE_KEY", env)
        self.assertEqual(env["PANTHEON_SIGNAL_QUEUE_KEY"], "pantheon:signals:pending:b-iso-001")

    def test_two_bindings_get_different_queue_keys(self) -> None:
        recon = self._make_recon()
        env_a = recon._build_worker_env(_make_binding("b-alpha"))
        env_b = recon._build_worker_env(_make_binding("b-beta"))
        self.assertNotEqual(
            env_a["PANTHEON_SIGNAL_QUEUE_KEY"],
            env_b["PANTHEON_SIGNAL_QUEUE_KEY"],
        )

    def test_queue_key_embeds_binding_id(self) -> None:
        recon = self._make_recon()
        env = recon._build_worker_env(_make_binding("binding-xyz-99"))
        self.assertIn("binding-xyz-99", env["PANTHEON_SIGNAL_QUEUE_KEY"])

    def test_spawned_workers_receive_distinct_queue_keys(self) -> None:
        """Integration: reconcile with two bindings, confirm each spawn got a unique key."""
        from paper_fleet_reconciler import PaperFleetReconciler

        captured_envs: dict[str, str] = {}

        class _R(PaperFleetReconciler):
            def _fetch_fleet_state(self):
                return (
                    [
                        _make_binding("b-iso-a", runtime_id="rt-a"),
                        _make_binding("b-iso-b", runtime_id="rt-b"),
                    ],
                    set(),
                )

            def _spawn(self, binding_id, port, env):
                captured_envs[binding_id] = env.get("PANTHEON_SIGNAL_QUEUE_KEY", "")
                return _FakeProcess()

        recon = _R(
            worker_base_port=9950,
            poll_interval_seconds=999,
            leader_store=_unit_leader_store(),
        )
        recon.reconcile_once()

        self.assertEqual(len(captured_envs), 2)
        self.assertEqual(captured_envs["b-iso-a"], "pantheon:signals:pending:b-iso-a")
        self.assertEqual(captured_envs["b-iso-b"], "pantheon:signals:pending:b-iso-b")
        self.assertNotEqual(captured_envs["b-iso-a"], captured_envs["b-iso-b"])


class TestPaperFleetMinimumFunctionalClosure(unittest.TestCase):
    """One active paper binding must reach a durable paper-runtime readback."""

    def test_binding_starts_worker_and_duplicate_replay_keeps_one_fill(self) -> None:
        """L12-MIN-CAP: fleet → fill/position → telemetry stays paper-only."""
        from services.execution.lean_runtime.paper_runtime import PaperRuntimeService
        from services.execution.lean_runtime.pending_signal_store import (
            InMemoryPendingSignalStore,
        )
        from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
        from services.execution.lean_runtime.signal_producer import (
            build_decision_signals,
        )
        from services.trade_journey.correlation_envelope import propagate_envelope
        from paper_fleet_reconciler import PaperFleetReconciler

        binding = _make_binding(
            "binding-l12-min-cap",
            runtime_id="runtime-l12-min-cap",
            capital_pool_id="pool-l12-paper",
            plan_id="plan-l12-min-dep",
            metadata={"persona_id": "persona-l12-paper"},
        )
        [signal] = build_decision_signals(
            {
                "decision_id": "decision-l12-min-cap",
                "signal_id": "signal-l12-min-cap",
                "strategy_id": "strategy-l12-paper",
                "timestamp": datetime.now(timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "tenant_id": "tenant-l12",
                "environment": "paper",
                "symbol": "AAPL.US",
                "action": "BUY",
                "direction": "LONG",
                "quantity": 2,
                "quantity_type": "SHARES",
                "run_id": "run-l12-min-cap",
                "metadata": {"capital_pool_id": binding["capital_pool_id"]},
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        store = InMemoryPendingSignalStore([signal])

        class _RuntimeManagerClient:
            def list_all(self):
                return [dict(binding)]

            def list_by_pool(self, pool_id):
                return [dict(binding)]

        class _TelemetryCapture:
            enabled = True

            def __init__(self) -> None:
                self.events: List[Dict[str, Any]] = []

            def build_event(
                self,
                event_type: str,
                metrics: Dict[str, Any],
                metadata: Optional[Dict[str, Any]] = None,
                *,
                event_id: Optional[str] = None,
                created_at: Optional[str] = None,
            ) -> Dict[str, Any]:
                event_metadata = dict(metadata or {})
                envelope = event_metadata.get("correlation_envelope")
                sequence_no = event_metadata.get("sequence_no")
                causal_parent_id = event_metadata.get("causal_parent_id")
                payload: Dict[str, Any] = {
                    "event_id": event_id,
                    "event_type": event_type,
                    "created_at": created_at,
                    "metrics": dict(metrics),
                    "metadata": event_metadata,
                }
                if (
                    isinstance(envelope, dict)
                    and isinstance(sequence_no, int)
                    and event_id
                    and created_at
                    and causal_parent_id
                ):
                    outgoing_envelope = propagate_envelope(
                        envelope,
                        producer="execution.paper_runtime",
                        event_id=event_id,
                        event_time=created_at,
                    )
                    payload.update(
                        {
                            "aggregate_type": "trade_journey",
                            "aggregate_id": outgoing_envelope["journey_id"],
                            "sequence_no": sequence_no,
                            "causal_parent_id": causal_parent_id,
                            "correlation_envelope": outgoing_envelope,
                        }
                    )
                return payload

            def emit_payload(self, payload: Dict[str, Any]) -> bool:
                self.events.append(json.loads(json.dumps(dict(payload))))
                return True

            def emit(
                self,
                event_type: str,
                metrics: Dict[str, Any],
                metadata: Optional[Dict[str, Any]] = None,
            ) -> bool:
                self.events.append(
                    {
                        "event_type": event_type,
                        "metrics": dict(metrics),
                        "metadata": dict(metadata or {}),
                    }
                )
                return True

            def emit_heartbeat(self, metadata: Optional[Dict[str, Any]] = None) -> bool:
                return self.emit("heartbeat", {"heartbeat": 1}, metadata)

            def snapshot(self) -> Dict[str, Any]:
                return {
                    "enabled": True,
                    "url": "memory://l12-telemetry",
                    "sent": len(self.events),
                    "failed": 0,
                    "last_error": None,
                }

        telemetry = _TelemetryCapture()
        captured_envs: List[Dict[str, str]] = []
        runtime_snapshots: List[Dict[str, Any]] = []

        with tempfile.TemporaryDirectory() as tempdir:
            state_root = Path(tempdir) / "paper-performance"
            lifecycle_path = Path(tempdir) / "lifecycle-outbox.json"
            test_case = self

            class _RuntimeWorkerReconciler(PaperFleetReconciler):
                def _fetch_fleet_state(self):
                    return ([dict(binding)], set())

                def _spawn(self, binding_id, port, env):  # noqa: ANN001
                    test_case.assertEqual(binding_id, binding["binding_id"])
                    worker_env = dict(env)
                    worker_env['PANTHEON_TELEMETRY_URL'] = 'http://telemetry.test'
                    captured_envs.append(worker_env)
                    from io import BytesIO
                    from services.execution.lean_runtime.paper_runtime import paper_account_identity
                    history = {'complete': True, 'initial_cash': None, 'unfunded': True, 'events': [],
                               'paper_account': paper_account_identity(binding),
                               'binding_lineage': [binding_id], 'bindings': [dict(binding)]}
                    with patch.dict(os.environ, worker_env, clear=False), patch('urllib.request.urlopen',
                            side_effect=lambda *a, **kw: BytesIO(json.dumps(history).encode())):
                        service = PaperRuntimeService(
                            store=store,
                            identity=RuntimeIdentity.from_env(worker_env),
                            runtime_manager_client=_RuntimeManagerClient(),
                            telemetry_emitter=telemetry,
                            lifecycle_outbox_path=lifecycle_path,
                            poll_interval_seconds=3600,
                            capital_pool_reader=lambda pool_id: {
                                "pool_id": pool_id,
                                "budget": 100_000.0,
                                "risk_policy": {
                                    "risk_policy_id": "rp-test",
                                    "status": "active",
                                    "gross_limit": 10.0,
                                    "net_limit": 10.0,
                                    "max_leverage": 10.0,
                                },
                            },
                        )
                        service.drain_once()
                        # A single fully delivered run is flushed immediately;
                        # this is the normal rebalance completion boundary.
                        service._consumer.flush_rebalance(
                            signal["run_id"], service._algo
                        )
                        store.enqueue(dict(signal))
                        runtime_snapshots.append(service.drain_once())
                    return _FakeProcess(pid=1701)

            reconciler = _RuntimeWorkerReconciler(
                runtime_manager_url="http://runtime-manager.test",
                runtime_manager_token="runtime-control-token",
                worker_base_port=9130,
                poll_interval_seconds=999,
                performance_state_root=str(state_root),
                leader_store=_unit_leader_store(),
                extra_env={
                    "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                    "PANTHEON_WORKSPACE_REF": "workspace-l12-paper",
                    "PANTHEON_AUTH_PROFILE_REF": "auth-profile-l12-paper",
                    "PANTHEON_SESSION_ID": "session-l12-paper",
                    "PANTHEON_TRACE_ID": str(uuid.uuid4()),
                    "PANTHEON_REQUEST_ID": "request-l12-paper",
                },
            )
            fleet_snapshot = reconciler.reconcile_once()

            self.assertEqual(fleet_snapshot["worker_count"], 1)
            self.assertEqual(fleet_snapshot["running_count"], 1)
            self.assertEqual(len(captured_envs), 1)
            worker_env = captured_envs[0]
            self.assertEqual(
                worker_env["PANTHEON_SIGNAL_QUEUE_KEY"],
                "pantheon:signals:pending:binding-l12-min-cap",
            )
            self.assertEqual(
                worker_env["PANTHEON_RUNTIME_BINDING_ID"], binding["binding_id"]
            )

            self.assertEqual(len(runtime_snapshots), 1)
            runtime_snapshot = runtime_snapshots[0]
            self.assertEqual(runtime_snapshot["status"], "ok")
            positions = runtime_snapshot["paper_state"]["positions"]
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0]["quantity"], 2.0)
            self.assertEqual(runtime_snapshot["paper_state"]["execution_event_count"], 2)
            recent_event_types = [
                event["event_type"]
                for event in runtime_snapshot["paper_state"]["recent_order_events"]
            ]
            self.assertEqual(
                recent_event_types,
                ["paper_fill_simulated", "paper_order_simulated"],
            )
            duplicate_event = runtime_snapshot["paper_state"]["recent_order_events"][-1]
            self.assertEqual(
                duplicate_event["metadata"]["noop_reason"], "duplicate_signal_id"
            )
            self.assertEqual(
                duplicate_event["metadata"]["duplicate_signal_id"],
                signal["signal_id"],
            )

            ledger_path = Path(worker_env["PANTHEON_PERFORMANCE_STATE_PATH"])
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger["binding_id"], binding["binding_id"])
            self.assertEqual(ledger["fill_count"], 1)
            self.assertEqual(ledger["holdings"]["AAPL"], 2.0)

        telemetry_types = [event["event_type"] for event in telemetry.events]
        self.assertIn("paper_fill_simulated", telemetry_types)
        self.assertIn("position_snapshot", telemetry_types)
        fill_event = next(
            event for event in telemetry.events
            if event["event_type"] == "paper_fill_simulated"
        )
        self.assertFalse(fill_event["metadata"]["is_real_order"])
        self.assertFalse(fill_event["metadata"]["is_real_capital"])


class TestPaperFleetReconcilerMonitoringSessions(unittest.TestCase):
    def test_runtime_summary_request_uses_telemetry_service_token(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {
                "summaries": [
                    {
                        "runtime_id": "rt-authenticated",
                        "state": "active",
                    }
                ]
            }
        ).encode("utf-8")

        recon = PaperFleetReconciler(
            telemetry_api_url="http://telemetry.test",
            telemetry_service_token="telemetry-service-secret",
            telemetry_tenant_id="tenant-paper",
            leader_store=_unit_leader_store(),
        )
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            summaries = recon._fetch_runtime_summaries()

        self.assertIn("rt-authenticated", summaries or {})
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer telemetry-service-secret",
        )
        self.assertEqual(request.get_header("X-tenant-id"), "tenant-paper")
        self.assertIsNone(recon.snapshot()["monitoring_last_error"])

    def test_worker_start_opens_monitoring_session(self) -> None:
        wrapper = _InstrumentedReconciler(
            worker_base_port=9960,
            poll_interval_seconds=999,
            drain_timeout_seconds=1,
        )
        wrapper.set_bindings([_make_binding("b-mon-001", runtime_id="rt-mon-001")])

        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["monitoring_session_count"], 1)
        self.assertEqual(snap["active_monitoring_session_count"], 1)
        session = snap["monitoring_sessions"][0]
        worker = snap["workers"][0]
        self.assertEqual(session["session_type"], "paper_runtime_monitoring")
        self.assertEqual(session["binding_id"], "b-mon-001")
        self.assertEqual(session["runtime_id"], "rt-mon-001")
        self.assertIsNone(session["ended_at"])
        self.assertTrue(session["active"])
        self.assertEqual(worker["monitoring_session_id"], session["session_id"])

    def test_stale_heartbeat_ends_session_and_restarts_worker(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        spawned: List[Dict[str, Any]] = []

        class _R(PaperFleetReconciler):
            def _fetch_fleet_state(self):
                return ([_make_binding("b-stale-001", runtime_id="rt-stale-001")], set())

            def _fetch_runtime_summaries(self):
                return {
                    "rt-stale-001": {
                        "runtime_id": "rt-stale-001",
                        "runtime_binding_id": "b-stale-001",
                        "last_heartbeat_at": "2000-01-01T00:00:00Z",
                        "state": "active",
                    }
                }

            def _spawn(self, binding_id, port, env):  # noqa: ANN001
                proc = _FakeProcess(pid=700 + len(spawned))
                spawned.append({"binding_id": binding_id, "proc": proc})
                return proc

        recon = _R(
            worker_base_port=9970,
            poll_interval_seconds=999,
            restart_backoff_seconds=0,
            monitoring_heartbeat_stale_after_seconds=1,
            drain_timeout_seconds=1,
            leader_store=_unit_leader_store(),
        )

        first = recon.reconcile_once()
        self.assertEqual(first["active_monitoring_session_count"], 1)
        self.assertEqual(len(spawned), 1)

        second = recon.reconcile_once()
        self.assertEqual(len(spawned), 2)
        self.assertTrue(spawned[0]["proc"].terminated or spawned[0]["proc"].killed)
        ended = [
            session
            for session in second["monitoring_sessions"]
            if session.get("ended_reason") == "stale_heartbeat"
        ]
        active = [session for session in second["monitoring_sessions"] if session.get("active")]
        self.assertEqual(len(ended), 1)
        self.assertEqual(len(active), 1)
        self.assertIsNotNone(ended[0]["ended_at"])
        self.assertEqual(ended[0]["staleness"]["reason"], "stale_heartbeat")
        self.assertNotEqual(ended[0]["session_id"], active[0]["session_id"])

    def test_stale_persisted_zombie_session_is_closed_on_restart(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "paper_runtime_monitoring_sessions.json"
            store_path.write_text(
                json.dumps(
                    {
                        "monitoring_sessions": [
                            {
                                "session_id": "prmon-old",
                                "id": "prmon-old",
                                "session_type": "paper_runtime_monitoring",
                                "binding_id": "b-zombie-001",
                                "runtime_binding_id": "b-zombie-001",
                                "runtime_id": "rt-zombie-001",
                                "deployment_stage": "paper",
                                "status": "running",
                                "started_at": "2000-01-01T00:00:00Z",
                                "ended_at": None,
                                "last_heartbeat_at": "2000-01-01T00:00:00Z",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            spawned: List[Dict[str, Any]] = []

            class _R(PaperFleetReconciler):
                def _fetch_fleet_state(self):
                    return ([_make_binding("b-zombie-001", runtime_id="rt-zombie-001")], set())

                def _fetch_runtime_summaries(self):
                    return {
                        "rt-zombie-001": {
                            "runtime_id": "rt-zombie-001",
                            "runtime_binding_id": "b-zombie-001",
                            "last_heartbeat_at": "2000-01-01T00:00:00Z",
                            "state": "active",
                        }
                    }

                def _spawn(self, binding_id, port, env):  # noqa: ANN001
                    proc = _FakeProcess(pid=800 + len(spawned))
                    spawned.append({"binding_id": binding_id, "proc": proc})
                    return proc

            recon = _R(
                worker_base_port=9980,
                poll_interval_seconds=999,
                monitoring_session_store_path=str(store_path),
                monitoring_heartbeat_stale_after_seconds=1,
                drain_timeout_seconds=1,
                leader_store=_unit_leader_store(),
            )

            snap = recon.reconcile_once()

            old = next(session for session in snap["monitoring_sessions"] if session["session_id"] == "prmon-old")
            active = [session for session in snap["monitoring_sessions"] if session.get("active")]
            self.assertEqual(old["ended_reason"], "stale_heartbeat")
            self.assertIsNotNone(old["ended_at"])
            self.assertEqual(len(active), 1)
            self.assertNotEqual(active[0]["session_id"], "prmon-old")
            persisted = json.loads(store_path.read_text(encoding="utf-8"))
            persisted_old = next(
                session
                for session in persisted["monitoring_sessions"]
                if session["session_id"] == "prmon-old"
            )
            self.assertIsNotNone(persisted_old["ended_at"])

    def test_staleness_marker_does_not_count_as_live_session_on_restart(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "paper_runtime_monitoring_sessions.json"
            store_path.write_text(
                json.dumps(
                    {
                        "monitoring_sessions": [
                            {
                                "session_id": "prmon-stale-marker",
                                "id": "prmon-stale-marker",
                                "session_type": "paper_runtime_monitoring",
                                "binding_id": "b-marker-001",
                                "runtime_binding_id": "b-marker-001",
                                "runtime_id": "rt-marker-001",
                                "deployment_stage": "paper",
                                "status": "running",
                                "active": True,
                                "started_at": "2026-06-09T00:00:00Z",
                                "ended_at": None,
                                "last_heartbeat_at": "2026-06-09T00:00:00Z",
                                "staleness": {
                                    "status": "stale",
                                    "reason": "stale_heartbeat",
                                    "last_known_at": "2026-06-09T00:00:00Z",
                                    "age_seconds": 600,
                                    "threshold_seconds": 90,
                                },
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            spawned: List[Dict[str, Any]] = []

            class _R(PaperFleetReconciler):
                def _fetch_fleet_state(self):
                    return ([_make_binding("b-marker-001", runtime_id="rt-marker-001")], set())

                def _fetch_runtime_summaries(self):
                    return None

                def _spawn(self, binding_id, port, env):  # noqa: ANN001
                    proc = _FakeProcess(pid=900 + len(spawned))
                    spawned.append({"binding_id": binding_id, "proc": proc})
                    return proc

            recon = _R(
                worker_base_port=9990,
                poll_interval_seconds=999,
                monitoring_session_store_path=str(store_path),
                monitoring_heartbeat_stale_after_seconds=90,
                drain_timeout_seconds=1,
                leader_store=_unit_leader_store(),
            )

            snap = recon.reconcile_once()

            old = next(
                session
                for session in snap["monitoring_sessions"]
                if session["session_id"] == "prmon-stale-marker"
            )
            active = [session for session in snap["monitoring_sessions"] if session.get("active")]
            self.assertEqual(len(spawned), 1)
            self.assertFalse(old["active"])
            self.assertEqual(old["ended_reason"], "stale_heartbeat")
            self.assertEqual(old["terminal_reason"], "stale_heartbeat")
            self.assertIsNotNone(old["ended_at"])
            self.assertEqual(len(active), 1)
            self.assertNotEqual(active[0]["session_id"], "prmon-stale-marker")


class TestPaperFleetReconcilerExcludedBindings(unittest.TestCase):
    """Excluded bindings (paused/retired) must stop their workers immediately."""

    def _make_wrapper(self) -> "_InstrumentedReconciler":
        return _InstrumentedReconciler(
            worker_base_port=9010,
            poll_interval_seconds=999,
            max_restarts=3,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
        )

    def test_paused_binding_stops_worker(self) -> None:
        wrapper = self._make_wrapper()
        wrapper.set_bindings([_make_binding("b-pause")])
        wrapper.recon.reconcile_once()
        self.assertEqual(wrapper.recon.snapshot()["worker_count"], 1)

        # Binding transitions to paused: removed from desired, added to excluded
        wrapper.set_bindings([])
        wrapper.set_excluded({"b-pause"})
        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["worker_count"], 0)
        proc = wrapper.spawned[0]["proc"]
        self.assertTrue(proc.terminated or proc.killed)

    def test_retired_binding_stops_worker(self) -> None:
        wrapper = self._make_wrapper()
        wrapper.set_bindings([_make_binding("b-retire")])
        wrapper.recon.reconcile_once()

        wrapper.set_bindings([])
        wrapper.set_excluded({"b-retire"})
        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["worker_count"], 0)
        proc = wrapper.spawned[0]["proc"]
        self.assertTrue(proc.terminated or proc.killed)

    def test_excluded_binding_not_restarted_when_dead(self) -> None:
        wrapper = self._make_wrapper()
        wrapper.set_bindings([_make_binding("b-excl")])
        wrapper.recon.reconcile_once()

        # Kill the worker process
        wrapper.spawned[0]["proc"]._returncode = 1

        # Now exclude the binding (simulates paused/retired)
        wrapper.set_bindings([])
        wrapper.set_excluded({"b-excl"})
        snap = wrapper.recon.reconcile_once()

        # Worker should be gone, not restarted
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(wrapper.spawned), 1, "excluded dead binding must not spawn a replacement")

    def test_desired_and_excluded_disjoint(self) -> None:
        """Two bindings: one desired (active), one excluded (paused). Only active gets a worker."""
        wrapper = self._make_wrapper()
        # Start with both bindings active
        wrapper.set_bindings([_make_binding("b-keep"), _make_binding("b-pause")])
        wrapper.recon.reconcile_once()
        self.assertEqual(wrapper.recon.snapshot()["worker_count"], 2)

        # b-pause moves to excluded (paused), b-keep stays desired
        wrapper.set_bindings([_make_binding("b-keep")])
        wrapper.set_excluded({"b-pause"})
        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["workers"][0]["binding_id"], "b-keep")

    def test_fetch_failure_preserves_excluded_worker(self) -> None:
        """When fleet state fetch returns None, workers for excluded bindings are preserved."""
        from paper_fleet_reconciler import PaperFleetReconciler

        spawned = []

        class _R(PaperFleetReconciler):
            def __init__(inner_self, **kw):
                super().__init__(**kw)
                inner_self._should_fail = False

            def _fetch_fleet_state(inner_self):
                if inner_self._should_fail:
                    with inner_self._lock:
                        inner_self._last_error = "fleet desired state fetch failed: URLError: simulated"
                    return None
                return ([_make_binding("b-excl-safe")], set())

            def _spawn(inner_self, binding_id, port, env):
                proc = _FakeProcess(pid=500 + len(spawned))
                spawned.append({"binding_id": binding_id, "proc": proc})
                return proc

        recon = _R(
            worker_base_port=9050,
            poll_interval_seconds=999,
            drain_timeout_seconds=1,
            leader_store=_unit_leader_store(),
        )
        recon.reconcile_once()
        self.assertEqual(recon.snapshot()["worker_count"], 1)

        recon._should_fail = True
        recon.reconcile_once()

        snap = recon.snapshot()
        self.assertEqual(snap["worker_count"], 1, "fetch failure must not stop running workers")


class TestPaperFleetReconcilerAcceptanceCriteria(unittest.TestCase):
    """Explicit coverage of the LOOP-AUTO-RT-002 acceptance criteria."""

    def test_stack_restart_recreates_workers_for_all_active_bindings(self) -> None:
        """AC-1: fresh reconciler with N active bindings starts N workers."""
        wrapper = _InstrumentedReconciler(
            worker_base_port=9060,
            poll_interval_seconds=999,
            drain_timeout_seconds=1,
        )
        wrapper.set_bindings([
            _make_binding("b-ac1-a", runtime_id="rt-a"),
            _make_binding("b-ac1-b", runtime_id="rt-b"),
            _make_binding("b-ac1-c", runtime_id="rt-c"),
        ])
        snap = wrapper.recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 3)
        self.assertEqual(snap["running_count"], 3)
        started_ids = {s["binding_id"] for s in wrapper.spawned}
        self.assertEqual(started_ids, {"b-ac1-a", "b-ac1-b", "b-ac1-c"})

    def test_killing_one_worker_restarts_only_that_worker(self) -> None:
        """AC-2: killing worker for b-kill restarts only that one; b-ok is untouched."""
        wrapper = _InstrumentedReconciler(
            worker_base_port=9070,
            poll_interval_seconds=999,
            max_restarts=3,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
        )
        wrapper.set_bindings([
            _make_binding("b-ok"),
            _make_binding("b-kill", runtime_id="rt-kill"),
        ])
        wrapper.recon.reconcile_once()
        self.assertEqual(len(wrapper.spawned), 2)

        # Simulate kill -9 (SIGKILL, exit 137) on one worker
        kill_spawn = next(s for s in wrapper.spawned if s["binding_id"] == "b-kill")
        kill_spawn["proc"]._returncode = 137

        # First reconcile detects the dead worker; second reconcile restarts it
        wrapper.recon.reconcile_once()
        wrapper.recon.reconcile_once()

        self.assertEqual(len(wrapper.spawned), 3, "exactly one restart spawned")
        restarted = wrapper.spawned[2]
        self.assertEqual(restarted["binding_id"], "b-kill")
        # b-ok was never touched
        ok_spawn = next(s for s in wrapper.spawned if s["binding_id"] == "b-ok")
        self.assertFalse(ok_spawn["proc"].terminated)
        self.assertFalse(ok_spawn["proc"].killed)

    def test_paused_binding_stops_its_worker(self) -> None:
        """AC-3: when a binding transitions to paused, its worker is stopped."""
        wrapper = _InstrumentedReconciler(
            worker_base_port=9080,
            poll_interval_seconds=999,
            drain_timeout_seconds=1,
        )
        wrapper.set_bindings([_make_binding("b-ac3")])
        wrapper.recon.reconcile_once()
        self.assertEqual(wrapper.recon.snapshot()["worker_count"], 1)

        # Simulate pause: binding removed from desired list and added to excluded set
        wrapper.set_bindings([])
        wrapper.set_excluded({"b-ac3"})
        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["worker_count"], 0)
        proc = wrapper.spawned[0]["proc"]
        self.assertTrue(proc.terminated or proc.killed, "paused binding must stop its worker")

    def test_retired_binding_stops_its_worker(self) -> None:
        """AC-3 (retire path): retired binding → worker stopped."""
        wrapper = _InstrumentedReconciler(
            worker_base_port=9090,
            poll_interval_seconds=999,
            drain_timeout_seconds=1,
        )
        wrapper.set_bindings([_make_binding("b-ac3-retire")])
        wrapper.recon.reconcile_once()

        # Simulate retire: binding disappears from desired, appears in excluded
        wrapper.set_bindings([])
        wrapper.set_excluded({"b-ac3-retire"})
        snap = wrapper.recon.reconcile_once()

        self.assertEqual(snap["worker_count"], 0)
        proc = wrapper.spawned[0]["proc"]
        self.assertTrue(proc.terminated or proc.killed, "retired binding must stop its worker")


class TestLeaderLease(unittest.TestCase):

    def test_two_reconcilers_leader_lease_convergence(self) -> None:
        """Requirement (d): Two concurrent reconcilers converge to a single leader owner."""
        shared_store = _unit_leader_store()
        w1 = _InstrumentedReconciler(
            worker_base_port=9100,
            leader_store=shared_store,
        )
        w2 = _InstrumentedReconciler(
            worker_base_port=9200,
            leader_store=shared_store,
        )

        binding = _make_binding("b-lease")
        w1.set_bindings([binding])
        w2.set_bindings([binding])

        # w1 runs first and acquires lease
        s1 = w1.recon.reconcile_once()
        self.assertTrue(w1.recon.is_leader)
        self.assertEqual(len(w1.spawned), 1)
        self.assertGreater(s1["fence_token"], 0)

        # w2 runs and yields to w1
        s2 = w2.recon.reconcile_once()
        self.assertFalse(w2.recon.is_leader)
        self.assertEqual(len(w2.spawned), 0)
        self.assertIsNone(s2["fence_token"])

    def test_missing_leader_store_fails_closed(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        reconciler = PaperFleetReconciler()
        self.assertFalse(reconciler.try_acquire_lease())
        self.assertFalse(reconciler.is_leader)
        self.assertIn("not configured", reconciler.snapshot()["last_error"])

    def test_blocked_spawn_expiry_terminates_stale_leader_child(self) -> None:
        from paper_fleet_reconciler import (
            InMemoryFencedLeaderStore,
            PaperFleetReconciler,
        )

        shared_store = InMemoryFencedLeaderStore()
        spawn_entered = threading.Event()
        release_spawn = threading.Event()
        stale_process = _FakeProcess(pid=1201)
        successor_process = _FakeProcess(pid=1202)

        class _BlockedReconciler(PaperFleetReconciler):
            def _fetch_fleet_state(self):
                return ([_make_binding("b-blocked-spawn")], set())

            def _spawn(self, binding_id, port, env):  # noqa: ANN001
                spawn_entered.set()
                release_spawn.wait(timeout=5)
                return stale_process

        class _SuccessorReconciler(PaperFleetReconciler):
            def _fetch_fleet_state(self):
                return ([_make_binding("b-blocked-spawn")], set())

            def _spawn(self, binding_id, port, env):  # noqa: ANN001
                return successor_process

        stale = _BlockedReconciler(
            leader_store=shared_store,
            leader_lease_ttl_seconds=0.1,
            reconciler_id="reconciler-stale",
            drain_timeout_seconds=0.1,
        )
        successor = _SuccessorReconciler(
            leader_store=shared_store,
            leader_lease_ttl_seconds=0.1,
            reconciler_id="reconciler-successor",
            drain_timeout_seconds=0.1,
        )
        stale_result: dict[str, Any] = {}

        def _run_stale() -> None:
            stale_result["snapshot"] = stale.reconcile_once()

        stale_thread = threading.Thread(target=_run_stale)
        stale_thread.start()
        self.assertTrue(spawn_entered.wait(timeout=2))
        stale_token = stale._fence_token

        time.sleep(0.15)
        successor_snapshot = successor.reconcile_once()
        self.assertGreater(successor._fence_token, stale_token)
        self.assertEqual(successor_snapshot["worker_count"], 1)

        release_spawn.set()
        stale_thread.join(timeout=2)
        self.assertFalse(stale_thread.is_alive())
        self.assertFalse(stale.is_leader)
        self.assertEqual(stale_result["snapshot"]["worker_count"], 0)
        self.assertTrue(stale_process.terminated or stale_process.killed)
        self.assertFalse(successor_process.terminated)
        self.assertIn("fence expired", stale.snapshot()["last_error"])


class TestRedisFencedLeaderLease(_RealRedisDockerTestCase):
    def _store(self):
        from paper_fleet_reconciler import RedisFencedLeaderStore

        return RedisFencedLeaderStore(
            self.redis,
            lease_key="pantheon:test:l12-cap:leader",
        )

    def test_two_real_reconciler_processes_converge_and_stale_token_is_fenced(self):
        context = multiprocessing.get_context("spawn")
        result_queue = context.Queue()
        contenders = [
            context.Process(
                target=_redis_lease_process,
                args=(
                    self.redis_url,
                    f"reconciler-process-{index}",
                    0.4,
                    result_queue,
                ),
            )
            for index in (1, 2)
        ]
        for process in contenders:
            process.start()
        for process in contenders:
            process.join(timeout=10)
            self.assertEqual(process.exitcode, 0)

        first_round = [result_queue.get(timeout=2) for _ in contenders]
        leaders = [item for item in first_round if item["acquired"]]
        followers = [item for item in first_round if not item["acquired"]]
        self.assertEqual(len(leaders), 1)
        self.assertEqual(len(followers), 1)
        first_token = leaders[0]["token"]

        time.sleep(0.45)
        successor = context.Process(
            target=_redis_lease_process,
            args=(
                self.redis_url,
                "reconciler-process-successor",
                0.4,
                result_queue,
            ),
        )
        successor.start()
        successor.join(timeout=10)
        self.assertEqual(successor.exitcode, 0)
        successor_result = result_queue.get(timeout=2)
        self.assertTrue(successor_result["acquired"])
        self.assertGreater(successor_result["token"], first_token)

        stale_renewal = self._store().acquire_or_renew(
            leaders[0]["reconciler_id"],
            first_token,
            0.4,
        )
        self.assertFalse(stale_renewal.acquired)
        self.assertEqual(stale_renewal.token, successor_result["token"])
        self.assertFalse(
            self._store().validate(
                leaders[0]["reconciler_id"],
                first_token,
            )
        )

    def test_production_builder_uses_shared_redis_fenced_backend(self) -> None:
        import paper_fleet_reconciler

        with patch.dict(
            "os.environ",
            {
                "RECONCILER_LEADER_REDIS_URL": self.redis_url,
                "RECONCILER_LEADER_LEASE_PATH": "",
            },
            clear=False,
        ):
            store = paper_fleet_reconciler._build_production_leader_store()
        self.assertEqual(store.kind, "redis_fenced_leader_store")


class TestPaperFleetStaleSessionAdmissionAndResume(unittest.TestCase):
    """
    SD-PAPER-01: Bounded paper session on manual Source data.
    Tests pause and resume lifecycle transitions driven by market snapshot freshness.
    """

    def setUp(self) -> None:
        self.transitions: List[Dict[str, Any]] = []

    def _make_store_and_recon(
        self,
        bindings: List[Dict[str, Any]],
        *,
        source_snapshot: Optional[Dict[str, Any]] = None,
        market_input_bootstrap_grace_seconds: Optional[float] = None,
    ) -> Tuple[Any, Any]:
        from services.runtime_manager.runtime_binding import RuntimeBinding, RuntimeBindingStore
        from services.paper_fleet_reconciler.paper_fleet_reconciler import PaperFleetReconciler

        store = RuntimeBindingStore()
        known = {
            "binding_id",
            "runtime_id",
            "capital_pool_id",
            "artifact_id",
            "artifact_version",
            "plan_id",
            "persona_capital_binding_id",
            "deployment_mode",
            "status",
            "effective_at",
            "retired_at",
            "rollback_parent",
            "metadata",
        }
        for b_dict in bindings:
            meta = dict(b_dict.get("metadata") or {})
            for k, v in b_dict.items():
                if k not in known:
                    meta[k] = v
            clean_dict = {k: v for k, v in b_dict.items() if k in known}
            clean_dict["metadata"] = meta
            clean_dict.setdefault("effective_at", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
            rb = RuntimeBinding(**clean_dict)
            store.create(rb, single_runtime_enforced=False)

        transitions = self.transitions

        class _MockReconciler(PaperFleetReconciler):
            def _spawn(inner_self, binding_id: str, port: int, env: Any) -> _FakeProcess:
                proc = _FakeProcess(pid=100)
                return proc

            def _resolve_market_snapshot(inner_self, binding: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if source_snapshot is not None:
                    return source_snapshot
                return super()._resolve_market_snapshot(binding)

            def _transition_binding(
                inner_self,
                binding_id: str,
                new_status: str,
                *,
                metadata_patch: Optional[Dict[str, Any]] = None,
            ) -> bool:
                transitions.append({
                    "binding_id": binding_id,
                    "new_status": new_status,
                    "metadata_patch": metadata_patch,
                })
                return super()._transition_binding(
                    binding_id,
                    new_status,
                    metadata_patch=metadata_patch,
                )

        recon = _MockReconciler(
            store=store,
            leader_store=_unit_leader_store(),
            poll_interval_seconds=999,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
            market_input_bootstrap_grace_seconds=market_input_bootstrap_grace_seconds,
        )
        return store, recon

    def test_fresh_snapshot_retains_and_starts_active_worker(self) -> None:
        now = datetime.now(timezone.utc)
        fresh_snap = {
            "snapshot_id": "snap-fresh-001",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/us-price/AAPL",
            "lineage": {"source": "manual_test"},
            "closes": [150.0, 152.0, 153.5],
        }
        b = _make_binding(
            "b-fresh-001",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            market_input=fresh_snap,
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=fresh_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["running_count"], 1)
        self.assertEqual(len(self.transitions), 0)

        # Second cycle retains worker
        snap2 = recon.reconcile_once()
        self.assertEqual(snap2["worker_count"], 1)
        self.assertEqual(snap2["running_count"], 1)
        self.assertEqual(len(self.transitions), 0)

    def test_stale_snapshot_transitions_active_to_pending_pause_to_paused_and_stops_worker(self) -> None:
        now = datetime.now(timezone.utc)
        stale_snap = {
            "snapshot_id": "snap-stale-001",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=100000)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/us-price/AAPL",
            "lineage": {"source": "manual_test"},
            "closes": [150.0, 152.0],
        }
        b = _make_binding(
            "b-stale-001",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            market_input=stale_snap,
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=stale_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(snap["running_count"], 0)

        # Verified status transitions: active -> pending_pause -> paused
        self.assertEqual(len(self.transitions), 2)
        self.assertEqual(self.transitions[0]["new_status"], "pending_pause")
        self.assertEqual(self.transitions[1]["new_status"], "paused")

        # Verified structured metadata
        saved = store.get("b-stale-001")
        self.assertIsNotNone(saved)
        self.assertEqual(saved.status, "paused")
        adm = saved.metadata.get("session_admission")
        self.assertIsNotNone(adm)
        self.assertEqual(adm["reason_code"], "market_input_stale")
        self.assertEqual(adm["source_snapshot_id"], "snap-stale-001")
        self.assertEqual(adm["max_age_seconds"], 86400)
        self.assertIsNone(adm["resume_snapshot_id"])
        self.assertIsNone(adm["resumed_at"])

    def test_repeated_stale_reconciles_are_idempotent(self) -> None:
        now = datetime.now(timezone.utc)
        stale_snap = {
            "snapshot_id": "snap-stale-001",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=100000)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual_test"},
            "closes": [150.0, 152.0],
        }
        b = _make_binding(
            "b-stale-idemp",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            market_input=stale_snap,
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-stale-001",
                    "source_event_time": stale_snap["event_time"],
                    "observed_at": now.isoformat(),
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=stale_snap)

        # Run 3 consecutive reconcile cycles
        for _ in range(3):
            snap = recon.reconcile_once()
            self.assertEqual(snap["worker_count"], 0)
            self.assertEqual(snap["running_count"], 0)

        # Zero new transitions performed
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-stale-idemp").status, "paused")

    def _paused_resume_fixture(self, binding_id: str) -> Tuple[Any, Any]:
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=100000)).isoformat().replace("+00:00", "Z")
        new_snap = {
            "snapshot_id": "snap-fresh-002",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=120)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/us-price/AAPL",
            "lineage": {"source": "manual_pull"},
            "closes": [155.0, 156.0, 157.0],
        }
        b = _make_binding(
            binding_id,
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-old-001",
                    "source_event_time": old_time,
                    "observed_at": old_time,
                    "max_age_seconds": 86400,
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        return self._make_store_and_recon([b], source_snapshot=new_snap)

    def test_owner_rejected_reactivation_does_not_plan_or_start_worker(self) -> None:
        store, recon = self._paused_resume_fixture("b-owner-reject-001")
        real_transition = store.transition_status

        def owner_failed_after_stale_read(binding_id, status, **kwargs):
            # Legitimate owner failure lands after the reconciler's paused read.
            real_transition(binding_id, "failed")
            return real_transition(binding_id, status, **kwargs)

        with patch.object(store, "transition_status", side_effect=owner_failed_after_stale_read):
            snap = recon.reconcile_once()
        self.assertEqual(len(self.transitions), 1)
        self.assertEqual(store.get("b-owner-reject-001").status, "failed")
        self.assertEqual(snap["worker_count"], 0)
        self.assertNotIn("b-owner-reject-001", recon._workers)

    def test_remote_transition_denied_is_not_treated_as_reactivated(self) -> None:
        store, recon = self._paused_resume_fixture("b-remote-reject-001")
        recon._url = "http://runtime.invalid"
        recon._store = None
        import urllib.error
        denied = urllib.error.HTTPError("http://runtime.invalid", 409, "Conflict", {}, None)
        with patch("urllib.request.urlopen", side_effect=denied):
            self.assertFalse(recon._transition_binding("b-remote-reject-001", "active"))

    def test_new_admitted_snapshot_resumes_paused_binding_once(self) -> None:
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=100000)).isoformat().replace("+00:00", "Z")
        new_time = (now - timedelta(seconds=120)).isoformat().replace("+00:00", "Z")

        new_snap = {
            "snapshot_id": "snap-fresh-002",
            "symbol": "AAPL.US",
            "event_time": new_time,
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/us-price/AAPL",
            "lineage": {"source": "manual_pull"},
            "closes": [155.0, 156.0, 157.0],
        }

        b = _make_binding(
            "b-resume-001",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-old-001",
                    "source_event_time": old_time,
                    "observed_at": old_time,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-pause-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=new_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["running_count"], 1)

        # Transition paused -> active recorded
        self.assertEqual(len(self.transitions), 1)
        self.assertEqual(self.transitions[0]["new_status"], "active")

        # Resume metadata recorded
        saved = store.get("b-resume-001")
        self.assertEqual(saved.status, "active")
        adm = saved.metadata["session_admission"]
        self.assertEqual(adm["source_snapshot_id"], "snap-old-001")
        self.assertEqual(adm["resume_snapshot_id"], "snap-fresh-002")
        self.assertIsNotNone(adm["resumed_at"])

        # After automatic recovery, an actual operator pause must remain paused
        # even when Source admits another newer snapshot.
        from services.control_plane.internal import internal_api
        owner = SimpleNamespace(
            get=lambda binding_id: store.get(binding_id).to_dict(),
            transition=lambda binding_id, status, **kwargs: store.transition_status(binding_id, status, **kwargs).to_dict(),
        )
        with tempfile.TemporaryDirectory() as command_dir, patch.object(internal_api, "_runtime_manager_client", owner), patch.object(internal_api, "_COMMAND_STATE_FILE", str(Path(command_dir) / "commands.json")):
            response = internal_api.app.test_client().post(
                "/api/internal/v1/runtimes/b-resume-001/pause",
                headers={"Authorization": "Bearer internal-test-token:admin:mfa", "X-MFA-Token": "123456"},
                json={"pause_action": "pause", "reason": "unit operator pause after recovery"},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(store.get("b-resume-001").metadata["session_admission"]["reason_code"], "operator_requested_pause")
        new_snap.update(snapshot_id="snap-fresh-003", event_time=now.isoformat().replace("+00:00", "Z"))
        after_pause = recon.reconcile_once()
        self.assertEqual(store.get("b-resume-001").status, "paused")
        self.assertEqual(after_pause["worker_count"], 0)
        self.assertEqual(len(self.transitions), 1)  # no second automatic resume

    def test_same_stale_snapshot_cannot_resume(self) -> None:
        now = datetime.now(timezone.utc)
        snap_time = (now - timedelta(seconds=120)).isoformat().replace("+00:00", "Z")
        same_snap = {
            "snapshot_id": "snap-same-001",
            "symbol": "AAPL.US",
            "event_time": snap_time,
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        b = _make_binding(
            "b-same-snap",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-same-001",
                    "source_event_time": snap_time,
                    "observed_at": snap_time,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=same_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-same-snap").status, "paused")

    def test_older_or_same_timestamp_snapshot_cannot_resume(self) -> None:
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=5000)).isoformat().replace("+00:00", "Z")
        older_time = (now - timedelta(seconds=10000)).isoformat().replace("+00:00", "Z")

        older_snap = {
            "snapshot_id": "snap-diff-id-001",
            "symbol": "AAPL.US",
            "event_time": older_time,
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        b = _make_binding(
            "b-older-snap",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-orig-001",
                    "source_event_time": old_time,
                    "observed_at": old_time,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=older_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-older-snap").status, "paused")

    _CAL_NOW = "2026-10-23T07:05:00Z"
    _CAL_PAUSE_OBSERVED = "2026-10-23T05:30:07Z"
    _CAL_EVENT = "2026-10-22T05:30:00Z"

    def _tw_snapshot(self, *, observed_at: str, event_time: str, evidence: Any, run: str = "run1") -> Dict[str, Any]:
        from services.source_ingestion.requirement_state import (
            LatestMarketSnapshot,
            MarketSnapshotPoint,
        )

        def pt(ev: str, close: float) -> MarketSnapshotPoint:
            return MarketSnapshotPoint(
                event_time=ev,
                close=close,
                source_id=f"tw-official:tw_price_daily:TWSE:2330:{ev}",
                connector_id="tw-twse-tpex-official-market",
                content_ref=f"tw-official://{run}/{ev}",
                ingest_run_id=run,
                market="TWSE",
            )

        prev = (
            datetime.fromisoformat(event_time.replace("Z", "+00:00")) - timedelta(days=1)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        snap = LatestMarketSnapshot(
            symbol="2330.TWSE",
            points=(pt(prev, 950.0), pt(event_time, 955.0)),
            observed_at=observed_at,
            market="TWSE",
        )
        out = snap.to_public_dict(requested_symbol="2330.TW")
        if evidence is not None:
            out["calendar_evidence"] = evidence
        return out

    def _calendar_correction_binding(self, binding_id: str, snapshot_id: str, *, reason: str = "market_input_stale") -> Dict[str, Any]:
        return _make_binding(
            binding_id,
            status="paused",
            symbol="2330.TW",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": reason,
                    "source_snapshot_id": snapshot_id,
                    "source_event_time": self._CAL_EVENT,
                    "observed_at": self._CAL_PAUSE_OBSERVED,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-pause-cal",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )

    def _calendar_correction_run(self, binding_id: str, snapshot: Dict[str, Any], paused_snapshot_id: str, *, reason: str = "market_input_stale"):
        b = self._calendar_correction_binding(binding_id, paused_snapshot_id, reason=reason)
        store, recon = self._make_store_and_recon([b], source_snapshot=snapshot)
        with patch("services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now", return_value=self._CAL_NOW):
            result = recon.reconcile_once()
        return store, result

    def _v1_v2_evidence(self):
        from services.source_ingestion.connectors import taiwan_official as tw

        v1 = {
            **json.loads(json.dumps(tw._TWSE_2026_SCHEDULE_CALENDAR_PAYLOAD)),
            "fetched_at": tw.TWSE_2026_SCHEDULE_CALENDAR_FETCHED_AT,
            "checksum": tw.TWSE_2026_SCHEDULE_CALENDAR_SHA256,
        }
        v2 = tw.governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-10-22")
        return v1, v2

    def test_official_calendar_correction_resumes_same_event_time_snapshot_via_store(self) -> None:
        v1, v2 = self._v1_v2_evidence()
        paused = self._tw_snapshot(observed_at="2026-10-23T05:00:00Z", event_time=self._CAL_EVENT, evidence=v1)
        corrected = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time=self._CAL_EVENT, evidence=v2, run="run2")
        self.assertNotEqual(paused["snapshot_id"], corrected["snapshot_id"])
        # Baseline: retained v1 snapshot is still rejected as stale by the unchanged admission.
        _, base = self._calendar_correction_run("b-cal-base", paused, paused["snapshot_id"])
        self.assertEqual(base["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)

        store, snap = self._calendar_correction_run("b-cal-ok", corrected, paused["snapshot_id"])
        self.assertEqual(snap["running_count"], 1)
        self.assertEqual([t["new_status"] for t in self.transitions[-1:]], ["active"])
        saved = store.get("b-cal-ok")
        self.assertEqual(saved.status, "active")
        adm = saved.metadata["session_admission"]
        self.assertEqual(adm["source_snapshot_id"], paused["snapshot_id"])
        self.assertEqual(adm["source_event_time"], self._CAL_EVENT)
        self.assertEqual(adm["resume_snapshot_id"], corrected["snapshot_id"])

    def test_calendar_correction_resume_rejects_unproven_same_event_time_snapshots(self) -> None:
        v1, v2 = self._v1_v2_evidence()
        paused = self._tw_snapshot(observed_at="2026-10-23T05:00:00Z", event_time=self._CAL_EVENT, evidence=v1)
        # Same snapshot (unchanged identity) even with v2 evidence.
        same = self._tw_snapshot(observed_at="2026-10-23T05:00:00Z", event_time=self._CAL_EVENT, evidence=v2)
        same["snapshot_id"] = paused["snapshot_id"]
        # Distinct same-time snapshot without any calendar evidence.
        no_cal = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time=self._CAL_EVENT, evidence=None, run="run2")
        # Untrusted calendar: tampered v2 payload fails the governed pin.
        tampered = json.loads(json.dumps(v2))
        tampered["holidays"] = list(tampered["holidays"]) + ["2026-10-22"]
        bad_cal = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time=self._CAL_EVENT, evidence=tampered, run="run2")
        # Governed calendar fetched before the pause was decided is not a correction of it.
        early_v2 = json.loads(json.dumps(v2))
        early_v2["fetched_at"] = "2026-10-23T05:00:00Z"
        early_cal = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time=self._CAL_EVENT, evidence=early_v2, run="run2")
        for name, snapshot in (("same", same), ("no_cal", no_cal), ("bad_cal", bad_cal), ("early_cal", early_cal)):
            with self.subTest(name):
                self.transitions.clear()
                store, snap = self._calendar_correction_run(f"b-cal-{name}", snapshot, paused["snapshot_id"])
                self.assertEqual(snap["worker_count"], 0)
                self.assertEqual(len(self.transitions), 0)
                self.assertEqual(store.get(f"b-cal-{name}").status, "paused")

    def test_calendar_correction_resume_rejects_older_event_and_ordinary_same_time_data(self) -> None:
        _, v2 = self._v1_v2_evidence()
        # Older event_time never resumes, even with the corrected governed calendar.
        older = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time="2026-10-21T05:30:00Z", evidence=v2)
        self.transitions.clear()
        store, snap = self._calendar_correction_run("b-cal-older", older, "mss-" + "0" * 24)
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(store.get("b-cal-older").status, "paused")
        # Ordinary non-calendar same-time data (US feed) stays paused.
        now = datetime.now(timezone.utc)
        t = (now - timedelta(seconds=120)).isoformat().replace("+00:00", "Z")
        us = {
            "snapshot_id": "snap-us-new",
            "symbol": "AAPL.US",
            "event_time": t,
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        b = _make_binding(
            "b-cal-us",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={"session_admission": {"reason_code": "market_input_stale", "source_snapshot_id": "snap-us-old", "source_event_time": t, "observed_at": t, "max_age_seconds": 86400, "pause_command_ref": "c", "resume_snapshot_id": None, "resumed_at": None}},
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=us)
        self.transitions.clear()
        self.assertEqual(recon.reconcile_once()["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-cal-us").status, "paused")

    def test_calendar_correction_requires_tw_snapshot_and_calendar_that_removes_cause(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import _is_official_calendar_correction

        v1, v2 = self._v1_v2_evidence()
        adm = self._calendar_correction_binding("b-x", "mss-x")["metadata"]["session_admission"]
        corrected = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time=self._CAL_EVENT, evidence=v2, run="run2")
        self.assertTrue(_is_official_calendar_correction(adm, corrected))
        # Non-Taiwan snapshot carrying a valid corrected Taiwan calendar.
        aapl = {**corrected, "symbol": "AAPL.US"}
        self.assertFalse(_is_official_calendar_correction(adm, aapl))
        # Unchanged v1 calendar re-fetched after the pause: validates, but does not close Oct 23.
        refetched = json.loads(json.dumps(v1))
        refetched["fetched_at"] = "2026-10-23T07:00:00Z"
        stale_cal = {**corrected, "calendar_evidence": refetched}
        self.assertFalse(_is_official_calendar_correction(adm, stale_cal))
        # Pause stored without usable event time cannot be proven overturned.
        self.assertFalse(_is_official_calendar_correction({**adm, "source_event_time": None}, corrected))

    def test_calendar_correction_resume_never_resumes_operator_pause(self) -> None:
        _, v2 = self._v1_v2_evidence()
        corrected = self._tw_snapshot(observed_at="2026-10-23T07:01:00Z", event_time=self._CAL_EVENT, evidence=v2, run="run2")
        self.transitions.clear()
        store, snap = self._calendar_correction_run(
            "b-cal-op", corrected, "mss-" + "1" * 24, reason="operator_requested_pause"
        )
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-cal-op").status, "paused")

    def test_invalid_or_future_or_wrong_scope_snapshot_cannot_resume(self) -> None:
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=50000)).isoformat().replace("+00:00", "Z")

        # Any future snapshot is rejected; use a large offset here and cover
        # the one-second boundary in the shared admission tests.
        future_snap = {
            "snapshot_id": "snap-future-001",
            "symbol": "AAPL.US",
            "event_time": (now + timedelta(seconds=1000)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        b = _make_binding(
            "b-invalid-resume",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-orig-001",
                    "source_event_time": old_time,
                    "observed_at": old_time,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=future_snap)
        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)

        # Malformed closes snapshot
        malformed_snap = {
            "snapshot_id": "snap-malformed-001",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": ["not_a_number"],
        }
        store2, recon2 = self._make_store_and_recon([b], source_snapshot=malformed_snap)
        snap2 = recon2.reconcile_once()
        self.assertEqual(snap2["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)

        # Wrong symbol snapshot
        wrong_sym_snap = {
            "snapshot_id": "snap-wrong-001",
            "symbol": "MSFT.US",
            "event_time": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        store3, recon3 = self._make_store_and_recon([b], source_snapshot=wrong_sym_snap)
        snap3 = recon3.reconcile_once()
        self.assertEqual(snap3["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)

    def test_restart_while_paused_stays_paused_starts_no_worker(self) -> None:
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=100000)).isoformat().replace("+00:00", "Z")
        stale_snap = {
            "snapshot_id": "snap-stale-001",
            "symbol": "AAPL.US",
            "event_time": old_time,
            "observed_at": old_time,
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        b = _make_binding(
            "b-restart-paused",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_stale",
                    "source_snapshot_id": "snap-stale-001",
                    "source_event_time": old_time,
                    "observed_at": old_time,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon1 = self._make_store_and_recon([b], source_snapshot=stale_snap)
        recon1.reconcile_once()

        # Simulate fresh process restart by creating a new reconciler instance against the same store
        from paper_fleet_reconciler import PaperFleetReconciler
        recon2 = PaperFleetReconciler(
            store=store,
            poll_interval_seconds=999,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
        )
        snap = recon2.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(snap["running_count"], 0)
        self.assertEqual(store.get("b-restart-paused").status, "paused")

    def test_missing_market_input_defers_pause_within_grace_period(self) -> None:
        """Never-ingested first-run: a binding whose connector has not yet
        produced any snapshot is deferred, not paused, while still inside the
        market-input bootstrap grace window."""
        now = datetime.now(timezone.utc)
        b = _make_binding(
            "b-missing-grace",
            symbol="AAPL.US",
            effective_at=now.isoformat().replace("+00:00", "Z"),
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
        )
        store, recon = self._make_store_and_recon(
            [b], market_input_bootstrap_grace_seconds=120.0,
        )

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-missing-grace").status, "active")

    def test_missing_market_input_transitions_active_to_paused_with_reason_code(self) -> None:
        """Outside the grace window, a never-provisioned connector's binding
        pauses with the specific market_input_missing reason, not a generic
        market_input_stale label."""
        now = datetime.now(timezone.utc)
        old_effective = (now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
        b = _make_binding(
            "b-missing-paused",
            symbol="AAPL.US",
            effective_at=old_effective,
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
        )
        store, recon = self._make_store_and_recon(
            [b], market_input_bootstrap_grace_seconds=0.0,
        )

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(self.transitions[0]["new_status"], "pending_pause")
        self.assertEqual(self.transitions[1]["new_status"], "paused")

        saved = store.get("b-missing-paused")
        self.assertEqual(saved.status, "paused")
        adm = saved.metadata.get("session_admission")
        self.assertIsNotNone(adm)
        self.assertEqual(adm["reason_code"], "market_input_missing")
        self.assertIsNone(adm["source_snapshot_id"])
        self.assertIsNone(adm["resume_snapshot_id"])
        self.assertIsNone(adm["resumed_at"])

    def test_missing_market_input_paused_binding_resumes_on_first_admitted_snapshot(self) -> None:
        """Regression for the market_input_missing resume gap: a binding
        paused because its connector had never produced any snapshot (no
        prior source_snapshot_id/source_event_time to compare against) must
        still auto-resume once the connector delivers its first admissible
        snapshot -- not stay paused forever because the resume check only
        recognized market_input_stale."""
        now = datetime.now(timezone.utc)
        first_ever_snap = {
            "snapshot_id": "snap-first-ever-001",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/us-price/AAPL",
            "lineage": {"source": "dev-paper-us-equity-simulation"},
            "closes": [150.0, 151.0],
        }
        b = _make_binding(
            "b-missing-resume",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_missing",
                    "source_snapshot_id": None,
                    "source_event_time": None,
                    "observed_at": (now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z"),
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-missing-001",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=first_ever_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(snap["running_count"], 1)

        self.assertEqual(len(self.transitions), 1)
        self.assertEqual(self.transitions[0]["new_status"], "active")

        saved = store.get("b-missing-resume")
        self.assertEqual(saved.status, "active")
        adm = saved.metadata["session_admission"]
        self.assertEqual(adm["reason_code"], "market_input_missing")
        self.assertEqual(adm["resume_snapshot_id"], "snap-first-ever-001")
        self.assertIsNotNone(adm["resumed_at"])

    def test_operator_pause_is_never_auto_resumed(self) -> None:
        now = datetime.now(timezone.utc)
        fresh_snap = {
            "snapshot_id": "snap-fresh-001",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ref",
            "lineage": {"source": "manual"},
            "closes": [150.0, 151.0],
        }
        # Operator pause has no session_admission or non-stale reason
        b1 = _make_binding(
            "b-op-pause-1",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={"operator_note": "manual audit pause"},
        )
        b2 = _make_binding(
            "b-op-pause-2",
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "operator_requested_pause",
                    "source_snapshot_id": "snap-001",
                }
            },
        )
        store, recon = self._make_store_and_recon([b1, b2], source_snapshot=fresh_snap)

        snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(len(self.transitions), 0)
        self.assertEqual(store.get("b-op-pause-1").status, "paused")
        self.assertEqual(store.get("b-op-pause-2").status, "paused")

    def _paused_market_input_binding_with_newer_snapshot(self, binding_id: str):
        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(seconds=100000)).isoformat().replace("+00:00", "Z")
        new_snap = {
            "snapshot_id": "snap-fresh-sm",
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=120)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/us-price/AAPL",
            "lineage": {"source": "manual_pull"},
            "closes": [155.0, 156.0, 157.0],
        }
        b = _make_binding(
            binding_id,
            status="paused",
            symbol="AAPL.US",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            metadata={
                "session_admission": {
                    "reason_code": "market_input_missing",
                    "source_snapshot_id": "snap-old-sm",
                    "source_event_time": old_time,
                    "observed_at": old_time,
                    "max_age_seconds": 86400,
                    "pause_command_ref": "cmd-pause-sm",
                    "resume_snapshot_id": None,
                    "resumed_at": None,
                }
            },
        )
        return b, new_snap

    def _inject_safe_mode(self, recon, safe_mode: str) -> None:
        real = recon._fetch_fleet_state

        def _fetch():
            fleet = real()
            for eb in fleet[2]:
                eb["safe_mode"] = safe_mode
            return fleet

        recon._fetch_fleet_state = _fetch

    def test_paused_pool_safe_mode_blocks_resume_request_and_logs_once(self) -> None:
        b, new_snap = self._paused_market_input_binding_with_newer_snapshot("b-sm-paused")
        store, recon = self._make_store_and_recon([b], source_snapshot=new_snap)
        self._inject_safe_mode(recon, "paused")

        with self.assertLogs("services.paper_fleet_reconciler.paper_fleet_reconciler", level="INFO") as logs:
            recon.reconcile_once()
            recon.reconcile_once()
        self.assertEqual(self.transitions, [])
        self.assertEqual(store.get("b-sm-paused").status, "paused")
        skips = [m for m in logs.output if "skipping resume" in m]
        self.assertEqual(len(skips), 1)

    def test_normal_restored_pool_safe_mode_keeps_resume(self) -> None:
        b, new_snap = self._paused_market_input_binding_with_newer_snapshot("b-sm-ok")
        store, recon = self._make_store_and_recon([b], source_snapshot=new_snap)
        self._inject_safe_mode(recon, "normal_restored")
        recon.reconcile_once()
        self.assertEqual([t["new_status"] for t in self.transitions], ["active"])

    def test_missing_safe_mode_keeps_resume(self) -> None:
        b, new_snap = self._paused_market_input_binding_with_newer_snapshot("b-sm-none")
        store, recon = self._make_store_and_recon([b], source_snapshot=new_snap)
        recon.reconcile_once()
        self.assertEqual([t["new_status"] for t in self.transitions], ["active"])

class TestPaperFleetSourceSnapshotReadUnavailable(unittest.TestCase):
    """A Source snapshot read failure is 'unavailable', not 'missing'."""

    POLICY = {"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2}

    def setUp(self) -> None:
        self.transitions: List[Dict[str, Any]] = []

    def _snap(self, age_seconds: int = 60, snapshot_id: str = "snap-1") -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        return {
            "snapshot_id": snapshot_id,
            "symbol": "AAPL.US",
            "event_time": (now - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z"),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "source_ref": "source-ingest://normalized/tw-price/2330",
            "lineage": {"source": "test"},
            "closes": [150.0, 151.0],
        }

    def _recon(self, binding: Dict[str, Any]) -> Tuple[Any, Any]:
        helper = TestPaperFleetStaleSessionAdmissionAndResume
        helper.transitions = self.transitions
        store, recon = helper._make_store_and_recon(
            self, [binding], market_input_bootstrap_grace_seconds=0.0
        )
        recon._source_ingest_url = "http://source-ingest:8097"
        # Exercise the real resolver (the helper only overrides it when a
        # snapshot is injected, so super() is used here).
        return store, recon

    def _binding(self, binding_id: str, **kw: Any) -> Dict[str, Any]:
        old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
        return _make_binding(
            binding_id, symbol="AAPL.US", effective_at=old,
            market_data_policy=self.POLICY, **kw
        )

    def _unavailable(self, symbol: str = "AAPL.US") -> Any:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import SourceSnapshotUnavailable
        return SourceSnapshotUnavailable(symbol, TimeoutError("timed out"))

    def test_timeout_with_fresh_cache_keeps_active_without_terminate(self) -> None:
        store, recon = self._recon(self._binding("b-unavail-keep"))
        with patch.object(recon, "_fetch_source_snapshot", return_value=self._snap()):
            self.assertEqual(recon.reconcile_once()["worker_count"], 1)
        with patch.object(recon, "_fetch_source_snapshot", side_effect=self._unavailable()), \
                patch.object(recon, "_terminate_worker") as term:
            snap = recon.reconcile_once()
        term.assert_not_called()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(store.get("b-unavail-keep").status, "active")
        self.assertEqual(self.transitions, [])
        self.assertEqual(snap["market_input_unavailable_counts"], {"AAPL.US": 1})
        self.assertIn("market input unavailable", snap["last_error"] or "")
        self.assertIn("TimeoutError", snap["last_error"] or "")

    def test_timeout_without_cache_pauses(self) -> None:
        store, recon = self._recon(self._binding("b-unavail-nocache"))
        with patch.object(recon, "_fetch_source_snapshot", side_effect=self._unavailable()):
            snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(store.get("b-unavail-nocache").status, "paused")

    def test_timeout_with_cache_aged_past_admission_pauses(self) -> None:
        store, recon = self._recon(self._binding("b-unavail-aged"))
        recon._source_snapshot_cache["AAPL.US"] = self._snap(age_seconds=100000)
        with patch.object(recon, "_fetch_source_snapshot", side_effect=self._unavailable()):
            recon.reconcile_once()
        saved = store.get("b-unavail-aged")
        self.assertEqual(saved.status, "paused")
        self.assertEqual(saved.metadata["session_admission"]["reason_code"], "market_input_stale")

    def test_successful_response_without_snapshot_still_market_input_missing(self) -> None:
        store, recon = self._recon(self._binding("b-unavail-missing"))
        recon._source_snapshot_cache["AAPL.US"] = self._snap()
        with patch.object(recon, "_fetch_source_snapshot", return_value=None):
            recon.reconcile_once()
        saved = store.get("b-unavail-missing")
        self.assertEqual(saved.status, "paused")
        self.assertEqual(saved.metadata["session_admission"]["reason_code"], "market_input_missing")

    def test_real_http_404_pauses_market_input_missing_even_with_cache(self) -> None:
        import io
        import urllib.error
        store, recon = self._recon(self._binding("b-unavail-404"))
        recon._source_snapshot_cache["AAPL.US"] = self._snap()
        err = urllib.error.HTTPError(
            "http://x", 404, "not found", {}, io.BytesIO(b'{"detail":"market_snapshot_not_found"}')
        )
        with patch("urllib.request.urlopen", side_effect=err):
            recon.reconcile_once()
        saved = store.get("b-unavail-404")
        self.assertEqual(saved.status, "paused")
        self.assertEqual(saved.metadata["session_admission"]["reason_code"], "market_input_missing")

    def test_http_5xx_is_unavailable(self) -> None:
        import io
        import urllib.error
        from services.paper_fleet_reconciler.paper_fleet_reconciler import SourceSnapshotUnavailable
        _, recon = self._recon(self._binding("b-unavail-503"))
        err = urllib.error.HTTPError("http://x", 503, "busy", {}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(SourceSnapshotUnavailable):
                recon._fetch_source_snapshot("AAPL.US")

    def test_paused_binding_with_timeout_stays_paused(self) -> None:
        now = datetime.now(timezone.utc)
        b = self._binding(
            "b-unavail-paused",
            status="paused",
            metadata={"session_admission": {
                "reason_code": "market_input_missing",
                "source_snapshot_id": None,
                "source_event_time": None,
                "observed_at": (now - timedelta(seconds=600)).isoformat().replace("+00:00", "Z"),
                "max_age_seconds": 86400,
                "pause_command_ref": "cmd-1",
                "resume_snapshot_id": None,
                "resumed_at": None,
            }},
        )
        store, recon = self._recon(b)
        recon._source_snapshot_cache["AAPL.US"] = self._snap()
        with patch.object(recon, "_fetch_source_snapshot", side_effect=self._unavailable()):
            snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(store.get("b-unavail-paused").status, "paused")
        self.assertEqual(self.transitions, [])

    def test_transport_errors_classified_unavailable_and_success_resets_count(self) -> None:
        from services.paper_fleet_reconciler.paper_fleet_reconciler import SourceSnapshotUnavailable
        _, recon = self._recon(self._binding("b-unavail-classify"))
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(SourceSnapshotUnavailable):
                recon._fetch_source_snapshot("AAPL.US")
        binding = self._binding("b-x")
        with patch.object(recon, "_fetch_source_snapshot", side_effect=self._unavailable()):
            recon._resolve_market_snapshot(binding)
            recon._resolve_market_snapshot(binding)
        self.assertEqual(recon._source_unavailable_counts["AAPL.US"], 2)
        with patch.object(recon, "_fetch_source_snapshot", return_value=self._snap()):
            recon._resolve_market_snapshot(binding)
        self.assertNotIn("AAPL.US", recon._source_unavailable_counts)


class TestPaperFleetTaiwanSessionFreshness(unittest.TestCase):
    """Governed Taiwan (Asia/Taipei) market-session freshness at the fleet
    reconciler's admission defense (services.execution.market_snapshot_admission),
    replacing the flat 24h age gate for TWSE/TPEx official closes."""

    def setUp(self) -> None:
        self.transitions: List[Dict[str, Any]] = []

    def _make_store_and_recon(
        self,
        bindings: List[Dict[str, Any]],
        *,
        source_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Any, Any]:
        from services.runtime_manager.runtime_binding import RuntimeBinding, RuntimeBindingStore
        from services.paper_fleet_reconciler.paper_fleet_reconciler import PaperFleetReconciler

        store = RuntimeBindingStore()
        known = {
            "binding_id", "runtime_id", "capital_pool_id", "artifact_id",
            "artifact_version", "plan_id", "persona_capital_binding_id",
            "deployment_mode", "status", "effective_at", "retired_at",
            "rollback_parent", "metadata",
        }
        for b_dict in bindings:
            meta = dict(b_dict.get("metadata") or {})
            for k, v in b_dict.items():
                if k not in known:
                    meta[k] = v
            clean_dict = {k: v for k, v in b_dict.items() if k in known}
            clean_dict["metadata"] = meta
            clean_dict.setdefault("effective_at", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
            rb = RuntimeBinding(**clean_dict)
            store.create(rb, single_runtime_enforced=False)

        transitions = self.transitions

        class _MockReconciler(PaperFleetReconciler):
            def _spawn(inner_self, binding_id: str, port: int, env: Any) -> _FakeProcess:
                return _FakeProcess(pid=100)

            def _resolve_market_snapshot(inner_self, binding: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if source_snapshot is not None:
                    return source_snapshot
                return super()._resolve_market_snapshot(binding)

            def _transition_binding(
                inner_self,
                binding_id: str,
                new_status: str,
                *,
                metadata_patch: Optional[Dict[str, Any]] = None,
            ) -> bool:
                transitions.append({
                    "binding_id": binding_id,
                    "new_status": new_status,
                    "metadata_patch": metadata_patch,
                })
                return super()._transition_binding(
                    binding_id,
                    new_status,
                    metadata_patch=metadata_patch,
                )

        recon = _MockReconciler(
            store=store,
            leader_store=_unit_leader_store(),
            poll_interval_seconds=999,
            restart_backoff_seconds=0,
            drain_timeout_seconds=1,
        )
        return store, recon

    @staticmethod
    def _tw_snapshot(event_time: str, observed_at: str) -> Dict[str, Any]:
        return {
            "snapshot_id": "snap-tw-fleet-001",
            "symbol": "2330.TWSE",
            "event_time": event_time,
            "observed_at": observed_at,
            "source_ref": "source-ingest://normalized/tw-price/2330",
            "lineage": {
                "source_ids": ["tw-official:tw_price_daily:TWSE:2330:checksummed"],
                "connector_ids": ["tw-twse-tpex-official-market"],
            },
            "closes": [950.0, 955.0],
        }

    @staticmethod
    def _twse_lny_calendar_evidence() -> Dict[str, Any]:
        return {
            "market": "TW",
            "venue": "TWSE",
            "timezone": "Asia/Taipei",
            "authority": "Taiwan Stock Exchange 115 年市場開休市日期",
            "source_url": "https://www.twse.com.tw/holidaySchedule/holidaySchedule?response=json&queryYear=115",
            "fetched_at": "2026-02-23T05:00:00Z",
            "version": "twse-2026-lny-v1",
            "checksum": "55b2e23b9bd30af666a99c98da2dbbfad568dcd655631b1c6347d12ee8381596",
            "coverage_start": "2026-02-11",
            "coverage_end": "2026-02-23",
            "holidays": {
                "2026-02-12": {"name": "市場無交易，僅辦理結算交割作業"},
                "2026-02-13": {"name": "市場無交易，僅辦理結算交割作業"},
                "2026-02-16": {"name": "農曆除夕及春節"},
                "2026-02-17": {"name": "農曆除夕及春節"},
                "2026-02-18": {"name": "農曆除夕及春節"},
                "2026-02-19": {"name": "農曆除夕及春節"},
                "2026-02-20": {"name": "農曆除夕及春節"},
            },
            "trading_days": ["2026-02-11", "2026-02-23"],
        }

    @classmethod
    def _tw_source_projection_holiday_snapshot(cls) -> Dict[str, Any]:
        """Build the public Source snapshot from the real official adapter."""
        from services.source_ingestion.connectors.taiwan_official import (
            TaiwanOfficialMarketDatasetAdapter,
        )
        from services.source_ingestion.requirement_state import LatestMarketSnapshotStore

        records = TaiwanOfficialMarketDatasetAdapter(max_records=10).records_from_payload(
            "tw_price_daily",
            "TWSE",
            [
                {"Date": "1150210", "Code": "2330", "ClosingPrice": "950.00"},
                {"Date": "1150211", "Code": "2330", "ClosingPrice": "955.00"},
            ],
            trace_id="trace-fleet-governed-calendar",
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            snapshot_store = LatestMarketSnapshotStore(Path(tmp_dir) / "snapshots.jsonl")
            snapshot_store.append_normalized_records(
                records,
                ingest_run_id="ingest-twse-lny-calendar",
                observed_at="2026-02-23T02:00:00Z",
            )
            return snapshot_store.get("2330.TWSE").to_public_dict()

    @patch(
        "services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now",
        return_value="2026-02-23T03:00:00Z",
    )
    def test_tw_source_projection_holiday_snapshot_retains_active_worker(self, _mock_now) -> None:
        snap = self._tw_source_projection_holiday_snapshot()
        binding = _make_binding(
            "b-tw-source-projection-holiday",
            symbol="2330.TWSE",
            market_data_policy={
                "owner": "source-ingest",
                "contract": "latest_stored_normalized",
                "max_age_seconds": 86400,
                "minimum_closes": 2,
            },
            market_input=snap,
        )
        _store, reconciler = self._make_store_and_recon([binding], source_snapshot=snap)

        result = reconciler.reconcile_once()
        self.assertEqual(result["worker_count"], 1)
        self.assertEqual(result["running_count"], 1)
        self.assertEqual(self.transitions, [])

    @patch(
        "services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now",
        return_value="2026-08-29T12:00:00Z",
    )
    def test_tw_friday_close_retains_active_worker_on_saturday(self, _mock_now) -> None:
        snap = self._tw_snapshot("2026-08-28T05:30:00Z", "2026-08-29T11:00:00Z")
        b = _make_binding(
            "b-tw-weekend-001",
            symbol="2330.TWSE",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            market_input=snap,
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=snap)

        result = recon.reconcile_once()
        self.assertEqual(result["worker_count"], 1)
        self.assertEqual(result["running_count"], 1)
        self.assertEqual(len(self.transitions), 0)

    @patch(
        "services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now",
        return_value="2026-08-31T01:00:00Z",
    )
    def test_tw_same_day_close_paused_before_own_session_completes(self, _mock_now) -> None:
        snap = self._tw_snapshot("2026-08-31T00:00:00Z", "2026-08-31T01:00:00Z")
        binding = _make_binding(
            "b-tw-pre-close",
            symbol="2330.TWSE",
            market_data_policy={
                "owner": "source-ingest",
                "contract": "latest_stored_normalized",
                "max_age_seconds": 86400,
                "minimum_closes": 2,
            },
            market_input=snap,
        )
        store, reconciler = self._make_store_and_recon([binding], source_snapshot=snap)

        result = reconciler.reconcile_once()
        self.assertEqual(result["worker_count"], 0)
        self.assertEqual(self.transitions[-1]["new_status"], "paused")
        admission = store.get("b-tw-pre-close").metadata["session_admission"]
        self.assertEqual(admission["reason_code"], "market_input_invalid")

    @patch(
        "services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now",
        return_value="2026-08-31T06:00:00Z",
    )
    def test_tw_same_day_close_paused_for_premature_refresh_receipt(self, _mock_now) -> None:
        snap = self._tw_snapshot("2026-08-31T00:00:00Z", "2026-08-31T01:00:00Z")
        binding = _make_binding(
            "b-tw-premature-receipt",
            symbol="2330.TWSE",
            market_data_policy={
                "owner": "source-ingest",
                "contract": "latest_stored_normalized",
                "max_age_seconds": 86400,
                "minimum_closes": 2,
            },
            market_input=snap,
        )
        store, reconciler = self._make_store_and_recon([binding], source_snapshot=snap)

        result = reconciler.reconcile_once()
        self.assertEqual(result["worker_count"], 0)
        self.assertEqual(self.transitions[-1]["new_status"], "paused")
        admission = store.get("b-tw-premature-receipt").metadata["session_admission"]
        self.assertEqual(admission["reason_code"], "market_input_invalid")

    @patch(
        "services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now",
        return_value="2026-02-23T06:00:00Z",
    )
    def test_tw_prior_close_paused_once_reopening_session_closes(self, _mock_now) -> None:
        snap = self._tw_snapshot("2026-02-11T05:30:00Z", "2026-02-23T05:45:00Z")
        snap["calendar_evidence"] = self._twse_lny_calendar_evidence()
        b = _make_binding(
            "b-tw-monday-stale-001",
            symbol="2330.TWSE",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            market_input=snap,
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=snap)

        result = recon.reconcile_once()
        self.assertEqual(result["worker_count"], 0)
        self.assertEqual(len(self.transitions), 2)
        self.assertEqual(self.transitions[1]["new_status"], "paused")
        saved = store.get("b-tw-monday-stale-001")
        adm = saved.metadata.get("session_admission")
        self.assertEqual(adm["reason_code"], "market_input_stale")

    @patch(
        "services.paper_fleet_reconciler.paper_fleet_reconciler._iso_now",
        return_value="2026-08-31T06:00:00Z",
    )
    def test_tw_friday_close_paused_without_calendar_evidence(self, _mock_now) -> None:
        snap = self._tw_snapshot("2026-08-28T05:30:00Z", "2026-08-31T05:45:00Z")
        b = _make_binding(
            "b-tw-monday-unverifiable-001",
            symbol="2330.TWSE",
            market_data_policy={"owner": "source-ingest", "contract": "latest_stored_normalized", "max_age_seconds": 86400, "minimum_closes": 2},
            market_input=snap,
        )
        store, recon = self._make_store_and_recon([b], source_snapshot=snap)

        result = recon.reconcile_once()
        self.assertEqual(result["worker_count"], 0)
        self.assertEqual(len(self.transitions), 2)
        self.assertEqual(self.transitions[1]["new_status"], "paused")
        saved = store.get("b-tw-monday-unverifiable-001")
        adm = saved.metadata.get("session_admission")
        self.assertEqual(adm["reason_code"], "market_input_calendar_unverifiable")


class TestPaperFleetPoolAdmissionCoversEverySymbol(TestPaperFleetSourceSnapshotReadUnavailable):
    """The pause/resume gate judges every symbol a multi-underlying envelope needs."""

    def _pool_binding(self, binding_id: str) -> Dict[str, Any]:
        old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
        return _make_binding(
            binding_id, effective_at=old, market_data_policy=self.POLICY,
            symbols=["AAPL.US", "MSFT.US"],
        )

    def _by_symbol(self, ages: Dict[str, int]):
        common_bar = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        def fetch(symbol: str) -> Dict[str, Any]:
            snap = self._snap(age_seconds=ages[symbol], snapshot_id=f"snap-{symbol}")
            snap["symbol"] = symbol
            # One common bar for every symbol at the same age.
            snap["event_time"] = common_bar if ages[symbol] == 60 else snap["event_time"]
            return snap
        return fetch

    def test_one_stale_symbol_pauses_whole_pool(self) -> None:
        store, recon = self._recon(self._pool_binding("b-pool-stale"))
        with patch.object(recon, "_fetch_source_snapshot",
                          side_effect=self._by_symbol({"AAPL.US": 60, "MSFT.US": 10 * 86400})):
            snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 0)
        self.assertEqual(store.get("b-pool-stale").status, "paused")

    def test_every_symbol_fresh_keeps_pool_active(self) -> None:
        store, recon = self._recon(self._pool_binding("b-pool-ok"))
        with patch.object(recon, "_fetch_source_snapshot",
                          side_effect=self._by_symbol({"AAPL.US": 60, "MSFT.US": 60})):
            snap = recon.reconcile_once()
        self.assertEqual(snap["worker_count"], 1)
        self.assertEqual(store.get("b-pool-ok").status, "active")

    def test_missing_symbol_snapshot_pauses_whole_pool(self) -> None:
        store, recon = self._recon(self._pool_binding("b-pool-missing"))
        fetch = self._by_symbol({"AAPL.US": 60, "MSFT.US": 60})
        with patch.object(recon, "_fetch_source_snapshot",
                          side_effect=lambda s: None if s == "MSFT.US" else fetch(s)):
            recon.reconcile_once()
        self.assertEqual(store.get("b-pool-missing").status, "paused")


class TestPublishedFleetSnapshot(unittest.TestCase):
    def test_http_reads_finish_while_another_thread_holds_cycle_lock(self) -> None:
        from paper_fleet_reconciler import _Handler

        wrapper = _InstrumentedReconciler()
        recon = wrapper.recon
        wrapper.set_bindings([_make_binding()])
        recon.reconcile_once()
        locked = threading.Event()
        release = threading.Event()

        def hold_cycle_lock() -> None:
            with recon._lock:
                # An unfinished update must stay invisible until publication.
                recon._last_error = "unpublished cycle update"
                recon._workers.clear()
                locked.set()
                release.wait(timeout=10)

        holder = threading.Thread(target=hold_cycle_lock)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        serving = threading.Thread(target=server.serve_forever)
        expected = recon.snapshot()
        with patch("paper_fleet_reconciler.get_reconciler", return_value=recon):
            holder.start()
            serving.start()
            try:
                self.assertTrue(locked.wait(timeout=2))
                for path in ("/api/fleet/state", "/healthz", "/readyz", "/", "/livez"):
                    with self.subTest(path=path):
                        with urlopen(f"http://127.0.0.1:{server.server_port}{path}", timeout=2) as response:
                            self.assertEqual(response.status, 200)
                            payload = json.load(response)
                        self.assertTrue(holder.is_alive())
                        self.assertFalse(release.is_set())
                        if path == "/api/fleet/state":
                            self.assertEqual(payload, expected)
                        elif path != "/livez":
                            self.assertEqual(payload["workers"], expected["workers"])
                            self.assertIsNone(payload["last_error"])
                            self.assertTrue(payload["ready"])
            finally:
                release.set()
                holder.join(timeout=2)
                server.shutdown()
                serving.join(timeout=2)
                server.server_close()
        self.assertFalse(holder.is_alive())
        self.assertFalse(serving.is_alive())

    def test_slow_spawn_publishes_session_before_cycle_finishes(self) -> None:
        from paper_fleet_reconciler import _Handler

        wrapper = _InstrumentedReconciler()
        recon = wrapper.recon
        wrapper.set_bindings([_make_binding()])
        spawning = threading.Event()
        release = threading.Event()
        result: Dict[str, Any] = {}

        def slow_spawn(*args: Any) -> _FakeProcess:
            spawning.set()
            release.wait(timeout=10)
            return _FakeProcess()

        def run_cycle() -> None:
            try:
                result["snapshot"] = recon.reconcile_once()
            except Exception as exc:
                result["error"] = exc

        cycle = threading.Thread(target=run_cycle)
        with patch.object(recon, "_spawn", side_effect=slow_spawn):
            cycle.start()
            try:
                self.assertTrue(spawning.wait(timeout=2))
                snap = recon.snapshot()
                self.assertEqual(snap["active_monitoring_session_count"], 1)
                self.assertEqual(snap["worker_count"], 0)
                handler = _Handler.__new__(_Handler)
                handler.path = "/readyz"
                handler._write_json = MagicMock()
                with patch("paper_fleet_reconciler.get_reconciler", return_value=recon):
                    handler.do_GET()
                code, body = handler._write_json.call_args.args
                self.assertEqual(code, 503)
                self.assertFalse(body["ready"])
                self.assertTrue(body["live"])
                self.assertTrue(cycle.is_alive())
            finally:
                release.set()
                cycle.join(timeout=2)
        self.assertFalse(cycle.is_alive())
        self.assertNotIn("error", result)
        self.assertEqual(recon.snapshot(), result["snapshot"])
        self.assertEqual(recon.snapshot()["running_count"], 1)
        self.assertTrue(recon.is_ready())

    def test_published_and_returned_snapshots_do_not_alias_mutable_state(self) -> None:
        wrapper = _InstrumentedReconciler()
        recon = wrapper.recon
        wrapper.set_bindings([_make_binding()])
        recon.reconcile_once()
        sid = next(iter(recon._monitoring_sessions))
        with recon._lock:
            recon._monitoring_sessions[sid]["staleness"] = {"detail": {"value": "published"}}
            recon._publish_snapshot()
            self.assertEqual(recon.snapshot(), recon._snapshot())
            self.assertEqual(
                recon.snapshot(include_ended_monitoring_sessions=False),
                recon._snapshot(include_ended_monitoring_sessions=False),
            )
            recon._monitoring_sessions[sid]["staleness"]["detail"]["value"] = "in progress"
        snap = recon.snapshot()
        self.assertEqual(snap["monitoring_sessions"][0]["staleness"]["detail"]["value"], "published")
        snap["monitoring_sessions"][0]["staleness"]["detail"]["value"] = "reader mutation"
        snap["workers"].clear()
        self.assertEqual(recon.snapshot()["worker_count"], 1)
        self.assertEqual(recon.snapshot()["monitoring_sessions"][0]["staleness"]["detail"]["value"], "published")

    def test_error_and_stop_are_published_and_health_stays_fail_closed(self) -> None:
        from paper_fleet_reconciler import _Handler

        wrapper = _InstrumentedReconciler()
        recon = wrapper.recon
        recon.reconcile_once()
        with patch.object(recon, "_fetch_fleet_state", side_effect=RuntimeError("owner failed")):
            with self.assertLogs("paper_fleet_reconciler", level="ERROR"):
                with patch.object(recon._shutdown, "wait", side_effect=lambda _: recon._shutdown.set()):
                    recon._run_loop()
        self.assertIn("owner failed", recon.snapshot()["last_error"])
        self.assertTrue(recon.is_ready())
        handler = _Handler.__new__(_Handler)
        handler._write_json = MagicMock()
        with patch("paper_fleet_reconciler.get_reconciler", return_value=recon):
            for path in ("/healthz", "/readyz", "/"):
                handler.path = path
                handler.do_GET()
                code, body = handler._write_json.call_args.args
                self.assertEqual(code, 503)
                self.assertFalse(body["ready"])
                self.assertTrue(body["live"])
        recon.stop()
        self.assertFalse(recon.snapshot()["is_leader"])

    def test_cycle_exception_still_publishes_latest_state(self) -> None:
        wrapper = _InstrumentedReconciler()
        recon = wrapper.recon

        def failed_fetch() -> None:
            recon._last_error = "fetch failed before cycle lock"
            raise RuntimeError("owner failed")

        with patch.object(recon, "_fetch_fleet_state", side_effect=failed_fetch):
            with self.assertRaisesRegex(RuntimeError, "owner failed"):
                recon.reconcile_once()
        self.assertEqual(recon.snapshot()["last_error"], "fetch failed before cycle lock")

    def test_disconnected_reply_logs_once_without_traceback(self) -> None:
        from paper_fleet_reconciler import _Handler

        for phase in ("end_headers", "write"):
            for error in (BrokenPipeError, ConnectionResetError):
                with self.subTest(phase=phase, error=error):
                    handler = _Handler.__new__(_Handler)
                    handler.path = "/api/fleet/state"
                    handler.send_response = MagicMock()
                    handler.send_header = MagicMock()
                    handler.end_headers = MagicMock()
                    handler.wfile = MagicMock()
                    target = handler.end_headers if phase == "end_headers" else handler.wfile.write
                    target.side_effect = error("client disconnected")
                    with self.assertLogs("paper_fleet_reconciler", level="DEBUG") as logs:
                        handler._write_json(200, {"worker_count": 0})
                    self.assertEqual(len(logs.records), 1)
                    self.assertEqual(logs.records[0].levelname, "DEBUG")
                    self.assertIsNone(logs.records[0].exc_info)


class TestPaperFleetReadyzAndMonitoringSessionBounds(unittest.TestCase):
    def test_readyz_filters_ended_sessions_and_reports_running_only(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _Handler

        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "monitoring_sessions.json"
            recon = PaperFleetReconciler(
                monitoring_session_store_path=str(store_path),
                leader_store=_unit_leader_store(),
            )

            # Set up 69 ended and 17 running sessions (reproducing hosted measurement)
            sessions = {}
            for i in range(69):
                sid = f"prmon-ended-{i:03d}"
                sessions[sid] = {
                    "session_id": sid,
                    "id": sid,
                    "binding_id": f"b-ended-{i % 17}",
                    "status": "ended",
                    "ended_at": f"2026-10-07T{i % 24:02d}:00:00Z",
                    "started_at": f"2026-10-06T{i % 24:02d}:00:00Z",
                    "ended_reason": "superseded_by_restart",
                }
            for i in range(17):
                sid = f"prmon-running-{i:03d}"
                sessions[sid] = {
                    "session_id": sid,
                    "id": sid,
                    "binding_id": f"b-running-{i}",
                    "status": "running",
                    "ended_at": None,
                    "started_at": f"2026-10-08T00:{i:02d}:00Z",
                    "ended_reason": None,
                }
            recon._monitoring_sessions = sessions
            recon._cycle_count = 1
            recon._publish_snapshot()

            # Full internal snapshot includes all 86
            full_snap = recon.snapshot(include_ended_monitoring_sessions=True)
            self.assertEqual(len(full_snap["monitoring_sessions"]), 86)
            self.assertEqual(full_snap["monitoring_session_count"], 86)
            self.assertEqual(full_snap["active_monitoring_session_count"], 17)
            self.assertEqual(full_snap["ended_monitoring_session_count"], 69)

            # readyz snapshot filters ended sessions to only the 17 running ones
            readyz_snap = recon.snapshot(include_ended_monitoring_sessions=False)
            self.assertEqual(len(readyz_snap["monitoring_sessions"]), 17)
            self.assertEqual(readyz_snap["monitoring_session_count"], 17)
            self.assertEqual(readyz_snap["active_monitoring_session_count"], 17)
            self.assertEqual(readyz_snap["ended_monitoring_session_count"], 69)
            self.assertTrue(all(s.get("active") is True for s in readyz_snap["monitoring_sessions"]))
            self.assertTrue(all(s.get("status") == "running" for s in readyz_snap["monitoring_sessions"]))

            # Verify HTTP _Handler on /readyz returns only 17 running sessions
            handler = _Handler.__new__(_Handler)
            handler.path = "/readyz"
            written = {}

            def fake_write_json(code: int, body: Dict[str, Any]) -> None:
                written["code"] = code
                written["body"] = body

            handler._write_json = fake_write_json

            with patch("paper_fleet_reconciler.get_reconciler", return_value=recon):
                handler.do_GET()

            self.assertEqual(written["code"], 200)
            payload = written["body"]
            self.assertTrue(payload.get("ready"))
            self.assertTrue(payload.get("live"))
            self.assertEqual(len(payload["monitoring_sessions"]), 17)
            self.assertEqual(payload["monitoring_session_count"], 17)
            self.assertEqual(payload["active_monitoring_session_count"], 17)
            self.assertEqual(payload["ended_monitoring_session_count"], 69)

            # Persistence capping (AC 3): persisting state caps ended sessions so they do not accumulate without bound
            recon._persist_monitoring_sessions()
            persisted = json.loads(store_path.read_text(encoding="utf-8"))
            persisted_sessions = persisted["monitoring_sessions"]
            # Active (17) + capped ended (at most 20) <= 37
            self.assertLessEqual(len(persisted_sessions), 37)
            ended_persisted = [s for s in persisted_sessions if s.get("status") == "ended"]
            self.assertLessEqual(len(ended_persisted), 20)


class _FakeLoopWriter:
    def __init__(self) -> None:
        self.calls: List[tuple] = []

    async def record_success(self, **kwargs: Any) -> None:
        self.calls.append(("record_success", kwargs))

    async def record_failure(self, **kwargs: Any) -> None:
        self.calls.append(("record_failure", kwargs))

    async def record_heartbeat(self, **kwargs: Any) -> None:
        self.calls.append(("record_heartbeat", kwargs))


def _loop_reconciler(writer, state, spawned, **kwargs):
    from paper_fleet_reconciler import PaperFleetReconciler

    class _R(PaperFleetReconciler):
        def _fetch_fleet_state(inner_self):
            if state.get("fail"):
                with inner_self._lock:
                    inner_self._last_error = "fleet desired state fetch failed: simulated"
                return None
            return (list(state["bindings"]), set())

        def _spawn(inner_self, binding_id, port, env):
            proc = _FakeProcess(pid=500 + len(spawned))
            spawned.append(proc)
            return proc

    kwargs.setdefault("poll_interval_seconds", 1)
    return _R(
        worker_base_port=9900,
        restart_backoff_seconds=0,
        drain_timeout_seconds=1,
        leader_store=_unit_leader_store(),
        loop_writer=writer,
        **kwargs,
    )


class TestLoop9ControllerWriter(unittest.TestCase):
    def test_idle_cycle_is_admissible_after_projection(self) -> None:
        import importlib

        import jsonschema

        writer = _FakeLoopWriter()
        recon = _loop_reconciler(writer, {"bindings": []}, [])
        recon.reconcile_once()

        self.assertEqual([c[0] for c in writer.calls], ["record_success"])
        kwargs = writer.calls[0][1]
        schema = json.loads(
            (REPO_ROOT / "schemas/loop-controller-record.schema.json").read_text()
        )
        jsonschema.validate(kwargs["desired_state"], schema["properties"]["desired_state"])
        jsonschema.validate(
            kwargs["downstream_actual_state"],
            schema["properties"]["downstream_actual_state"],
        )
        self.assertTrue(
            kwargs["evidence_refs"][0].startswith(
                f"paper-fleet://reconcile-cycles/{recon._reconciler_id}/"
            )
        )

        loop_control = importlib.import_module("services.loop-control")
        inventory = importlib.import_module("services.control-plane.bff.loop_inventory")
        now = datetime.now(timezone.utc)
        row = {
            "loop_id": kwargs["loop_id"],
            "controller_id": "c1",
            "controller_name": "paper-fleet-reconciler",
            "last_heartbeat_at": now,
            "last_success_at": now,
            "lease_token": "tok",
            "lease_expires_at": now + timedelta(seconds=recon._loop_lease_seconds),
            "desired_state": kwargs["desired_state"],
            "downstream_actual_state": kwargs["downstream_actual_state"],
            "evidence_refs": kwargs["evidence_refs"],
        }
        projected = loop_control.project_controller_record_to_bff(row, now=now)
        self.assertTrue(
            inventory._runtime_controller_record_qualified(
                projected, "controller_store", "paper-fleet-reconciler"
            )
        )

    def test_unconverged_binding_is_downstream_degraded_not_failure(self) -> None:
        writer = _FakeLoopWriter()
        spawned: list = []
        recon = _loop_reconciler(writer, {"bindings": [_make_binding("b-1")]}, spawned)
        spawned_proc_before = len(spawned)
        recon.reconcile_once()
        self.assertGreater(len(spawned), spawned_proc_before)
        kind, kwargs = writer.calls[-1]
        self.assertEqual(kind, "record_success")
        self.assertEqual(kwargs["downstream_actual_state"]["status"], "ready")

        # Worker dies: desired binding no longer has exactly one running worker.
        from paper_fleet_reconciler import build_loop_truth

        truth = build_loop_truth(
            desired_binding_ids=["b-1", "b-2"],
            workers=[{"binding_id": "b-1", "status": "running"}],
            reconciler_id="r",
            cycle_count=3,
            checked_at="2026-10-09T00:00:00Z",
        )
        self.assertEqual(truth["downstream_actual_state"]["status"], "degraded")
        self.assertEqual(truth["backlog"], 1)
        dup = build_loop_truth(
            desired_binding_ids=["b-1"],
            workers=[
                {"binding_id": "b-1", "status": "running"},
                {"binding_id": "b-1", "status": "running"},
            ],
            reconciler_id="r",
            cycle_count=3,
            checked_at="2026-10-09T00:00:00Z",
        )
        self.assertEqual(dup["downstream_actual_state"]["status"], "degraded")

    def test_failed_fetch_is_recorded_as_controller_failure(self) -> None:
        writer = _FakeLoopWriter()
        recon = _loop_reconciler(writer, {"bindings": [], "fail": True}, [])
        recon.reconcile_once()
        kind, kwargs = writer.calls[0]
        self.assertEqual(kind, "record_failure")
        self.assertIn("fetch failed", kwargs["reason"])
        self.assertIsNone(kwargs["desired_state"])
        self.assertTrue(kwargs["evidence_refs"])

    def test_writes_throttled_with_one_second_poll(self) -> None:
        writer = _FakeLoopWriter()
        recon = _loop_reconciler(writer, {"bindings": []}, [])
        for _ in range(5):
            recon.reconcile_once()
        self.assertEqual(len(writer.calls), 1)
        recon._loop_write_interval = 0.0
        recon.reconcile_once()
        self.assertEqual(len(writer.calls), 2)

    def test_follower_never_writes(self) -> None:
        writer = _FakeLoopWriter()
        store = _unit_leader_store()
        leader = _loop_reconciler(None, {"bindings": []}, [], reconciler_id="leader")
        leader._leader_store = store
        self.assertTrue(leader.try_acquire_lease())
        follower = _loop_reconciler(writer, {"bindings": []}, [], reconciler_id="follower")
        follower._leader_store = store
        follower.reconcile_once()
        follower.reconcile_once()
        self.assertEqual(writer.calls, [])

    def test_lease_is_configured_and_covers_write_gap(self) -> None:
        with patch.dict(os.environ, {"RECONCILER_LOOP_WRITE_INTERVAL_SECONDS": "300"}):
            recon = _loop_reconciler(_FakeLoopWriter(), {"bindings": []}, [])
        self.assertGreater(recon._loop_lease_seconds, 300)
        with patch.dict(os.environ, {}, clear=False):
            default = _loop_reconciler(_FakeLoopWriter(), {"bindings": []}, [])
        self.assertEqual(default._loop_lease_seconds, 120)

    def test_writer_disabled_without_dsn(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "RECONCILER_LOOP_CONTROLLER_DSN"}
        with patch.dict(os.environ, env, clear=True):
            recon = _loop_reconciler(None, {"bindings": []}, [])
        self.assertIsNone(recon._loop_writer)
        recon.reconcile_once()

    def test_writer_built_from_dsn_env_without_injected_writer(self) -> None:
        import paper_fleet_reconciler as reconciler_module
        from paper_fleet_reconciler import PaperFleetReconciler

        built: List[Dict[str, Any]] = []

        class _Writer:
            def __init__(self, dsn: str, **kwargs: Any) -> None:
                built.append({"dsn": dsn, **kwargs})

        fake_loop_control = SimpleNamespace(LoopControllerWriter=_Writer)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PANTHEON_CONTROLLER_")}
        env["RECONCILER_LOOP_CONTROLLER_DSN"] = "postgresql://loop9.invalid/pantheon"
        with patch.dict(os.environ, env, clear=True), patch.object(
            reconciler_module.importlib, "import_module", return_value=fake_loop_control
        ):
            recon = PaperFleetReconciler(poll_interval_seconds=999, reconciler_id="recon-dsn")

        self.assertIsNotNone(recon._loop_writer)
        self.assertEqual(len(built), 1)
        self.assertTrue(built[0]["controller_id"].startswith("recon-dsn:"))

    def test_worker_env_excludes_controller_settings(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        with patch.dict(
            os.environ,
            {
                "RECONCILER_LOOP_CONTROLLER_DSN": "postgresql://secret",
                "PANTHEON_CONTROLLER_ID": "x",
                "PANTHEON_CONTROLLER_LEASE_SECONDS": "5",
            },
        ):
            recon = PaperFleetReconciler(
                poll_interval_seconds=999,
                extra_env={"PANTHEON_CONTROLLER_NAME": "leak"},
                loop_writer=_FakeLoopWriter(),
            )
            env = recon._build_worker_env(_make_binding("b-env"))
        self.assertNotIn("RECONCILER_LOOP_CONTROLLER_DSN", env)
        self.assertFalse([k for k in env if k.startswith("PANTHEON_CONTROLLER_")])


class TestPaperFleetReconcilerDynamicBearerAuth(unittest.TestCase):
    """PAPER-RUNTIME-MANAGER-DYNAMIC-BEARER-20261125: dynamic HS256 JWT minting and token_file re-reads."""

    def test_reconciler_mints_fresh_hs256_tokens_across_clock_advances_past_ttl(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler
        from services.runtime_auth_inbound import AuthError, validate_request_auth

        secret = "reconciler-dynamic-bearer-test-secret-2026!"
        issuer = "pantheon-dev-control-plane"
        audience = "pantheon-runtime-manager"
        strict_env = {
            "PANTHEON_RUNTIME_AUTH_MODE": "strict",
            "PANTHEON_RUNTIME_JWT_SECRET": secret,
            "PANTHEON_RUNTIME_JWT_ISSUER": issuer,
            "PANTHEON_RUNTIME_JWT_AUDIENCE": audience,
        }
        clock_now = [1_700_400_000.0]
        captured_auth_headers: List[str] = []

        def _fake_urlopen(req, timeout=10):
            auth_hdr = req.get_header("Authorization") or ""
            captured_auth_headers.append(auth_hdr)
            validate_request_auth(
                authorization=auth_hdr,
                required_roles=("operator",),
                env=strict_env,
                allow_shared_secret=True,
            )

            class _Resp:
                status = 200

                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *_):
                    return False

                def read(self_inner):
                    if "/transition" in req.full_url:
                        return json.dumps({"binding_id": "b-001", "status": "paused"}).encode("utf-8")
                    return json.dumps(
                        {"bindings": [_make_binding("b-001")], "excluded": []}
                    ).encode("utf-8")

            return _Resp()

        reconciler_env = {
            **strict_env,
            "PANTHEON_RUNTIME_MANAGER_URL": "http://rm:8081",
            "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
            "PANTHEON_RUNTIME_MANAGER_ACTOR_ID": "paper-fleet-reconciler",
            "PANTHEON_RUNTIME_MANAGER_ROLES": "operator",
            "PANTHEON_TENANT_ID": "tenant-dev",
            "PANTHEON_RUNTIME_MANAGER_JWT_TTL_SECONDS": "30",
        }
        with patch.dict(os.environ, reconciler_env, clear=False), patch(
            "time.time", side_effect=lambda: clock_now[0]
        ), patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            recon = PaperFleetReconciler(
                runtime_manager_url="http://rm:8081",
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            state_t0 = recon._fetch_fleet_state()
            self.assertIsNotNone(state_t0)
            self.assertEqual(len(state_t0[0]), 1)
            first_hdr = captured_auth_headers[-1]

            # Advance clock past initial 30s TTL; first header is now expired.
            clock_now[0] = 1_700_400_045.0
            with self.assertRaises(AuthError) as expired:
                validate_request_auth(
                    authorization=first_hdr,
                    required_roles=("operator",),
                    env=strict_env,
                    allow_shared_secret=True,
                )
            self.assertEqual(expired.exception.code, "AUTH_JWT_EXPIRED")

            # Both _fetch_fleet_state and _transition_binding mint fresh tokens and pass strict auth.
            state_t1 = recon._fetch_fleet_state()
            self.assertIsNotNone(state_t1)
            second_hdr = captured_auth_headers[-1]
            self.assertNotEqual(second_hdr, first_hdr)

            clock_now[0] = 1_700_400_120.0
            self.assertTrue(recon._transition_binding("b-001", "paused"))
            third_hdr = captured_auth_headers[-1]
            self.assertNotEqual(third_hdr, second_hdr)
            ctx = validate_request_auth(
                authorization=third_hdr,
                required_roles=("operator",),
                env=strict_env,
                allow_shared_secret=True,
            )
            self.assertEqual(ctx.actor_id, "paper-fleet-reconciler")

    def test_reconciler_rereads_rotated_token_file_across_clock_advances(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler
        from services.runtime_auth_inbound import (
            AuthError,
            encode_jwt_hs256,
            validate_request_auth,
        )

        secret = "reconciler-token-file-rotation-secret-2026!"
        strict_env = {
            "PANTHEON_RUNTIME_AUTH_MODE": "strict",
            "PANTHEON_RUNTIME_JWT_SECRET": secret,
        }
        clock_now = [1_700_450_000.0]

        def _mint(sub: str, issued: int) -> str:
            return encode_jwt_hs256(
                {
                    "sub": sub,
                    "roles": ["operator"],
                    "iat": issued,
                    "nbf": issued - 5,
                    "exp": issued + 30,
                },
                secret=secret,
            )

        captured_actors: List[str] = []

        def _fake_urlopen(req, timeout=10):
            ctx = validate_request_auth(
                authorization=req.get_header("Authorization") or "",
                required_roles=("operator",),
                env=strict_env,
                allow_shared_secret=True,
            )
            captured_actors.append(ctx.actor_id)

            class _Resp:
                status = 200

                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *_):
                    return False

                def read(self_inner):
                    return json.dumps({"bindings": [], "excluded": []}).encode("utf-8")

            return _Resp()

        with tempfile.TemporaryDirectory() as tmp_dir:
            token_file = Path(tmp_dir) / "rm.token"
            tok1 = _mint("reconciler-file-v1", int(clock_now[0]))
            token_file.write_text(tok1, encoding="utf-8")

            with patch.dict(
                os.environ,
                {
                    "PANTHEON_RUNTIME_MANAGER_URL": "http://rm:8081",
                    "PANTHEON_RUNTIME_MANAGER_TOKEN_FILE": str(token_file),
                },
                clear=False,
            ), patch("time.time", side_effect=lambda: clock_now[0]), patch(
                "urllib.request.urlopen", side_effect=_fake_urlopen
            ):
                recon = PaperFleetReconciler(
                    runtime_manager_url="http://rm:8081",
                    poll_interval_seconds=999,
                    leader_store=_unit_leader_store(),
                )
                self.assertIsNotNone(recon._fetch_fleet_state())
                self.assertEqual(captured_actors, ["reconciler-file-v1"])

                clock_now[0] = 1_700_450_045.0
                with self.assertRaises(AuthError):
                    validate_request_auth(
                        authorization=f"Bearer {tok1}",
                        required_roles=("operator",),
                        env=strict_env,
                        allow_shared_secret=True,
                    )
                tok2 = _mint("reconciler-file-v2", int(clock_now[0]))
                token_file.write_text(tok2, encoding="utf-8")

                self.assertIsNotNone(recon._fetch_fleet_state())
                self.assertEqual(captured_actors, ["reconciler-file-v1", "reconciler-file-v2"])

    def test_reconciler_token_property_setter_supports_uninitialized_new_instances(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler

        recon = PaperFleetReconciler.__new__(PaperFleetReconciler)
        recon._extra_env = {}
        recon._reconciler_id = "rec-test"
        recon._fence_token = 1
        recon._url = None
        recon._token = None
        recon._source_ingest_url = None
        recon._performance_mark_max_age_seconds = 60
        recon._performance_state_root = Path("/tmp")

        self.assertEqual(recon._token, "")
        self.assertEqual(recon._runtime_manager_headers(), {})
        env = recon._build_worker_env(_make_binding('b-test'))
        self.assertEqual(env["PANTHEON_RUNTIME_BINDING_ID"], "b-test")

        recon._token = "custom-static-token"
        self.assertEqual(recon._token, "custom-static-token")
        self.assertEqual(
            recon._runtime_manager_headers(),
            {"Authorization": "Bearer custom-static-token"},
        )


class TestPaperOutboxTempReconciliation(unittest.TestCase):
    """Deterministic tests for fail-closed paper outbox temp reconciliation."""

    @staticmethod
    def _make_event_record(
        *,
        note: str = "ev",
        now: str = "2026-10-15T00:00:00Z",
        prior: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], str, Dict[str, Any]]:
        from services.trade_journey.correlation_envelope import (
            mint_trade_envelope,
            propagate_envelope,
        )

        if prior is None:
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now=now,
            )
            seq = 1
        else:
            parent_env = prior["payload"]["correlation_envelope"]
            env = propagate_envelope(
                parent_env,
                producer="paper_runtime",
                event_id=str(uuid.uuid4()),
                event_time=now,
            )
            seq = int(prior["sequence_no"]) + 1
        payload = {
            "event_id": env["event_id"],
            "aggregate_type": "trade_journey",
            "aggregate_id": env["journey_id"],
            "sequence_no": seq,
            "causal_parent_id": env["causation_event_id"],
            "correlation_envelope": env,
            "note": note,
        }
        checkpoint = {
            "sequence_no": seq,
            "event_id": env["event_id"],
            "correlation_envelope": env,
        }
        return (payload, env["journey_id"], checkpoint)

    def _seed_outbox(self, path: Path, items: List[tuple[Dict[str, Any], str, Dict[str, Any]]]) -> Dict[str, Any]:
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        outbox = LifecycleTelemetryOutbox(path)
        for payload, jid, checkpoint in items:
            outbox.admit(payload=payload, journey_id=jid, checkpoint=checkpoint)
        return json.loads(path.read_text(encoding="utf-8"))

    def test_automatic_reconcile_still_keeps_differing_pending_temp(self) -> None:
        from paper_fleet_reconciler import PaperFleetReconciler, _binding_state_filename

        old_ns = time.time_ns() - 6_523_020 * 10**9
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bid = "retired-diff-auto-keep"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"

            ev1 = self._make_event_record(note="base-event")
            self._seed_outbox(target, [ev1])
            ev1_rec = json.loads(target.read_text(encoding="utf-8"))["pending"][0]
            ev2 = self._make_event_record(note="unapplied-event", prior=ev1_rec)
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))

            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()

            self.assertTrue(temp.exists())
            self.assertTrue(target.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)

    def test_merge_unapplied_event_then_drain_allows_reconciler_cleanup(self) -> None:
        from paper_fleet_reconciler import (
            PaperFleetReconciler,
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
            plan_paper_outbox_temp_reconciliation,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            receipt_path = Path(rd) / "reconcile.receipt.json"
            bid = "retired-merge-drain"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.11223344.tmp"

            ev1 = self._make_event_record(note="base-event")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="temp-only-event", prior=target_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))

            desired_state = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet_state = {"workers": []}

            plan = plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired_state,
                fleet_state=fleet_state,
            )
            self.assertTrue(plan["eligible_for_apply"])
            self.assertEqual(plan["action"], "merge_and_unlink")
            self.assertEqual(plan["event_summary"]["merged_count"], 1)
            self.assertEqual(plan["event_summary"]["already_in_target_count"], 1)

            result = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth-2026-12-30T06:22:37Z",
                now_ns=now_ns,
                desired_state=desired_state,
                fleet_state=fleet_state,
            )
            self.assertEqual(result["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertTrue(receipt_path.exists())

            loaded = LifecycleTelemetryOutbox(target)
            pending_ids = [r["event_id"] for r in loaded.pending()]
            self.assertEqual(pending_ids, [ev1[0]["event_id"], ev2[0]["event_id"]])

            # Pending target must survive reconciler cleanup until events drain.
            recon = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
                leader_store=_unit_leader_store(),
            )
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertTrue(target.exists())

            # Once drained, reconciler cleans up the retired outbox normally.
            loaded.acknowledge_many(pending_ids)
            with patch.object(
                recon,
                "_fetch_fleet_state",
                return_value=([], {bid}, [_make_binding(bid, status="retired")]),
            ):
                recon.reconcile_once()
            self.assertFalse(target.exists())

    def test_live_paused_active_worker_and_unverified_remain_protected_even_with_proof(self) -> None:
        from paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "protected-binding-1"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.aabbccdd.tmp"
            ev1 = self._make_event_record(note="base")
            self._seed_outbox(target, [ev1])
            self._seed_outbox(temp, [ev1])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_bytes = temp.read_bytes()

            proof = {
                "binding_id": bid,
                "status": "retired",
                "source": "operator_audit",
                "verified_at": "2026-12-30T06:22:37Z",
            }
            cases = [
                ("protected_live_binding", {"bindings": [_make_binding(bid, status="active")], "excluded": []}, {"workers": []}, proof),
                ("protected_paused_binding", {"bindings": [], "excluded": [_make_binding(bid, status="paused")]}, {"workers": []}, proof),
                ("protected_active_worker", {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}, {"workers": [{"binding_id": bid, "status": "running"}]}, proof),
                ("protected_non_retired_binding", {"bindings": [], "excluded": [_make_binding(bid, status="draining")]}, {"workers": []}, proof),
                ("unverified_binding_status", {"bindings": [], "excluded": []}, {"workers": []}, None),
            ]
            for idx, (expected_reason, desired, fleet, rproof) in enumerate(cases):
                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / f"receipt-{idx}.json",
                    operator_authorization="op-auth-2026-12-30T06:22:37Z",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    retirement_proof=rproof,
                )
                self.assertEqual(res["status"], "blocked", expected_reason)
                self.assertIn(expected_reason, res["blocking_reasons"])
                self.assertTrue(temp.exists())
                self.assertEqual(temp.read_bytes(), orig_bytes)
                self.assertFalse((Path(rd) / f"receipt-{idx}.json").exists())

    def test_lock_contention_and_toctou_hooks_fail_closed_without_creating_lock(self) -> None:
        import fcntl

        from paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-lock-toctou"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.55667788.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # 1. Directory atomic_write_guard contention fails closed and creates no .lock file.
            dir_fd = os.open(root, os.O_RDONLY)
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "dir-lock.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
                os.close(dir_fd)
            self.assertEqual(res["status"], "blocked")
            self.assertIn("directory_lock_contended", res["blocking_reasons"])
            self.assertFalse(target.with_name(f".{target.name}.lock").exists())
            self.assertFalse(target.with_name(f"{target.name}.lock").exists())

            # 2. Existing target .lock contention fails closed.
            lock_path = target.with_name(f"{target.name}.lock")
            lock_path.write_text("", encoding="utf-8")
            lfd = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res_lock = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "file-lock.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)
            self.assertEqual(res_lock["status"], "blocked")
            self.assertIn("target_lock_contended", res_lock["blocking_reasons"])
            lock_path.unlink()

            # 3. _before_lock_hook drift aborts before modifying target or temp.
            def _mutate_target() -> None:
                target.write_bytes(orig_target + b" ")

            res_before_lock = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=Path(rd) / "before-lock.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_lock_hook=_mutate_target,
            )
            self.assertEqual(res_before_lock["status"], "blocked")
            self.assertIn("stat_changed_before_apply", res_before_lock["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            target.write_bytes(orig_target)

            # 4. _before_unlink_hook drift keeps temp and leaves pending_unlink receipt.
            def _touch_temp() -> None:
                os.utime(temp, ns=(old_ns + 1_000_000_000, old_ns + 1_000_000_000))

            unlink_receipt = Path(rd) / "before-unlink.json"
            res_before_unlink = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=unlink_receipt,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_touch_temp,
            )
            self.assertEqual(res_before_unlink["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_before_unlink["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(unlink_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_before_unlink_target_revert_fails_closed_on_apply_and_resume(self) -> None:
        import hashlib

        from paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-target-revert"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.1234abcd.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="second-event", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}
            receipt_path = Path(rd) / "revert.receipt.json"

            # 1. Initial apply: hook rewrites target back to pre-merge valid content.
            def _revert_target() -> None:
                target.write_bytes(orig_target)

            res_apply = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_revert_target,
            )
            self.assertEqual(res_apply["status"], "blocked")
            self.assertIn("target_changed_before_unlink", res_apply["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            self.assertEqual(len(LifecycleTelemetryOutbox(temp).pending()), 2)

            # 2. Subsequent resume while target is still reverted fails closed with resume_target_mismatch.
            res_mismatch = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_mismatch["status"], "blocked")
            self.assertIn("resume_target_mismatch", res_mismatch["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Resume pending_unlink with target matching target_after, then hook reverts target before unlink.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            receipt_obj = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt_obj["target_after"] = {
                "bytes": len(merged_bytes),
                "sha256": hashlib.sha256(merged_bytes).hexdigest(),
                "pending_count": 2,
            }
            receipt_path.write_text(json.dumps(receipt_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            target.write_bytes(merged_bytes)

            res_resume = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=receipt_path,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_revert_target,
            )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("target_changed_before_unlink", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_json_type_exact_payload_and_envelope_comparison(self) -> None:
        from copy import deepcopy

        from paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
            plan_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-type-exact"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.dead0001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            temp_state = self._seed_outbox(temp, [ev1])
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            for label, t_val, tmp_val in (
                ("bool_vs_int", True, 1),
                ("false_vs_zero", False, 0),
                ("int_vs_float", 1, 1.0),
                ("nested_bool_vs_int", {"a": [True]}, {"a": [1]}),
            ):
                t_mod = deepcopy(target_state)
                p_mod = deepcopy(temp_state)
                t_mod["pending"][0]["payload"]["flag"] = t_val
                p_mod["pending"][0]["payload"]["flag"] = tmp_val
                target.write_text(json.dumps(t_mod, sort_keys=True), encoding="utf-8")
                temp.write_text(json.dumps(p_mod, sort_keys=True), encoding="utf-8")
                os.utime(temp, ns=(old_ns, old_ns))

                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / f"{label}.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn("event_payload_conflict", res["blocking_reasons"], label)
                self.assertTrue(temp.exists(), label)

            # correlation_envelope True vs 1 mismatch in applied-event proof (_verify_applied_event_result).
            from paper_fleet_reconciler import _json_exact_equal, _verify_applied_event_result

            self.assertFalse(_json_exact_equal({"flag": True}, {"flag": 1}))
            self.assertFalse(_json_exact_equal({"flag": False}, {"flag": 0}))
            self.assertFalse(_json_exact_equal({"flag": 1}, {"flag": 1.0}))
            self.assertTrue(_json_exact_equal({"flag": True, "n": [1, 2.0]}, {"flag": True, "n": [1, 2.0]}))

            temp_rec = deepcopy(temp_state["pending"][0])
            temp_rec["payload"]["correlation_envelope"]["ext_flag"] = True
            proof_event = deepcopy(temp_rec["payload"])
            proof_event["correlation_envelope"]["ext_flag"] = 1
            outcome, info, _source = _verify_applied_event_result(
                temp_rec,
                {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": proof_event,
                },
            )
            self.assertEqual(outcome, "mismatch")
            self.assertIn("correlation_envelope", info)

            # Also verify plan_paper_outbox_temp_reconciliation surfaces mismatch for valid outbox.
            target_acked = deepcopy(target_state)
            target_acked["pending"] = []
            target.write_text(json.dumps(target_acked, sort_keys=True), encoding="utf-8")
            temp.write_text(json.dumps(temp_state, sort_keys=True), encoding="utf-8")
            os.utime(temp, ns=(old_ns, old_ns))
            mismatched_event = deepcopy(temp_state["pending"][0]["payload"])
            mismatched_event["correlation_envelope"]["ext_flag"] = 1
            plan = plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": mismatched_event,
                },
            )
            self.assertEqual(plan["action"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", plan["blocking_reasons"])

    def test_staging_temp_filename_matches_existing_stale_temp_sweep(self) -> None:
        from paper_fleet_reconciler import (
            _RETIRED_BINDING_STORE_RE,
            _binding_state_filename,
        )
        from services.foundation.reliable_delivery import (
            _is_stale_temp_candidate,
            extract_stale_temp_target,
        )

        target_name = f"{_binding_state_filename('retired-sweep-name')}.lifecycle-outbox.json"
        staging_name = f".{target_name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        self.assertEqual(
            extract_stale_temp_target(staging_name, _RETIRED_BINDING_STORE_RE),
            target_name,
        )
        self.assertTrue(_is_stale_temp_candidate(target_name, staging_name))

        # Verify legacy .reconcile-<uuid>.tmp would NOT have matched existing sweep naming.
        legacy_bad = f".{target_name}.reconcile-{uuid.uuid4().hex}.tmp"
        self.assertIsNone(extract_stale_temp_target(legacy_bad, _RETIRED_BINDING_STORE_RE))

    def test_finding1_temp_and_lock_replaced_during_target_reread_preserved(self) -> None:
        from copy import deepcopy
        import hashlib

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f1-reread"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f1000001.tmp"
            ev1 = self._make_event_record(note="ev1")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            ev3 = self._make_event_record(note="ev3", prior=temp_state["pending"][1])
            three_event_state = deepcopy(temp_state)
            three_event_state["pending"].append(
                {
                    "admission_no": three_event_state["next_admission_no"],
                    "journey_id": ev3[1],
                    "event_id": ev3[0]["event_id"],
                    "sequence_no": ev3[2]["sequence_no"],
                    "payload": ev3[0],
                }
            )
            three_event_state["next_admission_no"] += 1
            three_event_state["chains"][ev3[1]] = ev3[2]
            three_event_bytes = json.dumps(three_event_state, sort_keys=True, allow_nan=False).encode("utf-8")
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}
            receipt_path = Path(rd) / "f1-apply.receipt.json"

            orig_parse = pfr.parse_strict_paper_outbox_file
            armed = {"on": False}

            def _swap_temp_on_target_parse(path: Path) -> Dict[str, Any]:
                if armed["on"] and Path(path) == target:
                    armed["on"] = False
                    temp.write_bytes(three_event_bytes)
                    os.utime(temp, ns=(old_ns, old_ns))
                return orig_parse(path)

            # 1. Initial apply: _verify_target_before_unlink calls parse_strict_paper_outbox_file(target);
            # swapping temp during that read must NOT delete the 3-event replacement.
            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_swap_temp_on_target_parse):
                def _arm_apply() -> None:
                    armed["on"] = True

                res_apply = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=_arm_apply,
                )
            self.assertEqual(res_apply["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_apply["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_bytes)
            self.assertEqual(len(LifecycleTelemetryOutbox(temp).pending()), 3)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 2. Resume pending_unlink: same swap during target reread must preserve 3-event replacement.
            temp_state_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(temp_state_bytes)
            os.utime(temp, ns=(old_ns, old_ns))
            target.write_bytes(temp_state_bytes)
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            rec["temp_before"]["bytes"] = len(temp_state_bytes)
            rec["temp_before"]["sha256"] = hashlib.sha256(temp_state_bytes).hexdigest()
            rec["target_after"] = {
                "bytes": len(temp_state_bytes),
                "sha256": hashlib.sha256(temp_state_bytes).hexdigest(),
                "pending_count": 2,
            }
            receipt_path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_swap_temp_on_target_parse):
                def _arm_resume() -> None:
                    armed["on"] = True

                res_resume = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=_arm_resume,
                )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("temp_changed_before_unlink", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), three_event_bytes)
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Creating a target .lock file during target reread must fail closed with target_lock_changed.
            temp.write_bytes(temp_state_bytes)
            os.utime(temp, ns=(old_ns, old_ns))
            lock_armed = {"on": False}
            lock_path = target.with_name(f"{target.name}.lock")

            def _create_lock_on_target_parse(path: Path) -> Dict[str, Any]:
                if lock_armed["on"] and Path(path) == target:
                    lock_armed["on"] = False
                    lock_path.write_text("", encoding="utf-8")
                return orig_parse(path)

            with patch.object(pfr, "parse_strict_paper_outbox_file", side_effect=_create_lock_on_target_parse):
                def _arm_lock() -> None:
                    lock_armed["on"] = True

                res_lock = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=receipt_path,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    _before_unlink_hook=_arm_lock,
                )
            self.assertEqual(res_lock["status"], "blocked")
            self.assertIn("target_lock_changed", res_lock["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(temp.read_bytes(), temp_state_bytes)

    def test_finding2_payload_sha256_nested_outer_and_type_validation(self) -> None:
        from paper_fleet_reconciler import _canonical_json_sha256, _verify_applied_event_result

        ev1 = self._make_event_record(note="digest-check")
        temp_rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": ev1[0]["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": ev1[0],
        }
        expected_sha = _canonical_json_sha256(ev1[0])
        zero_sha = "0" * 64

        nested_bad = {**ev1[0], "status": "applied", "payload_sha256": zero_sha}
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_bad})[0],
            "mismatch",
        )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": ev1[0], "payload_sha256": zero_sha})[0],
            "mismatch",
        )
        nested_good = {**ev1[0], "status": "applied", "payload_sha256": expected_sha}
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_good, "payload_sha256": zero_sha})[0],
            "mismatch",
        )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_bad, "payload_sha256": expected_sha})[0],
            "mismatch",
        )
        for bad_val in (None, 123, "", f"  {expected_sha}"):
            self.assertEqual(
                _verify_applied_event_result(temp_rec, {"status": "applied", "event": ev1[0], "payload_sha256": bad_val})[0],
                "error",
                repr(bad_val),
            )
            self.assertEqual(
                _verify_applied_event_result(temp_rec, {"status": "applied", "event": {**ev1[0], "payload_sha256": bad_val}})[0],
                "error",
                repr(bad_val),
            )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "event": "not-a-dict"})[0],
            "error",
        )
        self.assertEqual(
            _verify_applied_event_result(temp_rec, {"status": "applied", "source": "telemetry_http", "event": nested_good, "payload_sha256": expected_sha})[0],
            "already_applied_in_telemetry",
        )

    def test_finding3_protection_refresh_under_guard_blocks_apply_and_resume(self) -> None:
        import hashlib

        from paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f3-refresh"
            target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f3000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            retired_desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            empty_fleet = {"workers": []}

            cases = [
                ("protected_paused_binding", lambda: {"desired_state": {"bindings": [], "excluded": [_make_binding(bid, status="paused")]}, "fleet_state": empty_fleet}),
                ("protected_active_worker", lambda: {"desired_state": retired_desired, "fleet_state": {"workers": [{"binding_id": bid, "status": "running"}]}}),
                ("protected_live_binding", lambda: {"desired_state": {"bindings": [_make_binding(bid, status="active")], "excluded": []}, "fleet_state": empty_fleet}),
                ("protection_refresh_failed", lambda: {"errors": ["desired-state lookup failed"]}),
                ("protection_refresh_failed", lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
            ]
            for idx, (expected_reason, provider) in enumerate(cases):
                rpath = Path(rd) / f"f3-apply-{idx}.receipt.json"
                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rpath,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=empty_fleet,
                    protection_state_provider=provider,
                )
                self.assertEqual(res["status"], "blocked", expected_reason)
                self.assertIn(expected_reason, res["blocking_reasons"])
                self.assertEqual(target.read_bytes(), orig_target)
                self.assertEqual(temp.read_bytes(), orig_temp)
                self.assertFalse(rpath.exists())

            # Resume path also enforces fresh protection check under guard.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(merged_bytes)
            resume_receipt = Path(rd) / "f3-resume.receipt.json"
            resume_receipt.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                        "operator_authorization": "op-auth",
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "merge_and_unlink",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": 90_000,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": _binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                        "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                        "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 1,
                            "already_in_target_count": 1,
                            "already_applied_in_telemetry_count": 0,
                            "already_applied_by_proof_count": 0,
                            "merged_count": 1,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [ev1[0]["event_id"]],
                            "already_applied_event_ids": [],
                            "merged_event_ids": [ev2[0]["event_id"]],
                            "proof_refs": {},
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )
            res_resume = apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=resume_receipt,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=empty_fleet,
                protection_state_provider=cases[0][1],
            )
            self.assertEqual(res_resume["status"], "blocked")
            self.assertIn("protected_paused_binding", res_resume["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(resume_receipt.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_finding4_preserves_admitted_batches_on_tied_and_lower_next_admission_no(self) -> None:
        from paper_fleet_reconciler import (
            _binding_state_filename,
            apply_paper_outbox_temp_reconciliation,
        )
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            for label, extra_target_events in (("tied", 0), ("lower", 1)):
                bid = f"retired-f4-{label}"
                target = root / f"{_binding_state_filename(bid)}.lifecycle-outbox.json"
                temp = root / f"{target.name}.f4000001.tmp"

                ev_t = self._make_event_record(note=f"target-{label}")
                t_items = [ev_t]
                if extra_target_events:
                    ev_t2 = self._make_event_record(note=f"target2-{label}")
                    t_items.append(ev_t2)
                self._seed_outbox(target, t_items)

                ev_b = self._make_event_record(note=f"batch-{label}")
                batch_item = {"payload": ev_b[0], "journey_id": ev_b[1], "checkpoint": ev_b[2]}
                batch_id = f"fill-123-{label}"
                LifecycleTelemetryOutbox(temp).admit_many([batch_item], batch_id=batch_id)
                os.utime(temp, ns=(old_ns, old_ns))

                if label == "tied":
                    self.assertEqual(
                        json.loads(target.read_text(encoding="utf-8"))["next_admission_no"],
                        json.loads(temp.read_text(encoding="utf-8"))["next_admission_no"],
                    )
                else:
                    self.assertLess(
                        json.loads(temp.read_text(encoding="utf-8"))["next_admission_no"],
                        json.loads(target.read_text(encoding="utf-8"))["next_admission_no"],
                    )

                res = apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / f"f4-{label}.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state={"bindings": [], "excluded": [_make_binding(bid, status="retired")]},
                    fleet_state={"workers": []},
                )
                self.assertEqual(res["status"], "reconciled", label)
                self.assertFalse(temp.exists(), label)

                merged = json.loads(target.read_text(encoding="utf-8"))
                self.assertIn(batch_id, merged.get("admitted_batches", []), label)
                expected_count = len(t_items) + 1
                self.assertEqual(len(merged["pending"]), expected_count, label)

                # Replaying the exact admitted batch must be an idempotent no-op.
                LifecycleTelemetryOutbox(target).admit_many([batch_item], batch_id=batch_id)
                self.assertEqual(len(LifecycleTelemetryOutbox(target).pending()), expected_count, label)

    def test_finding5_no_clobber_receipt_and_conditional_finalize(self) -> None:
        import hashlib

        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f5-receipt"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f5000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}
            foreign_bytes = b'{"foreign":"do-not-overwrite"}\n'

            # 1. Foreign receipt created in _before_lock_hook during apply is never overwritten.
            r1 = Path(rd) / "r1" / "f5-apply-race.receipt.json"
            r1.parent.mkdir(parents=True, exist_ok=True)

            def _create_foreign_r1() -> None:
                r1.write_bytes(foreign_bytes)

            res1 = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r1,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_lock_hook=_create_foreign_r1,
            )
            self.assertEqual(res1["status"], "blocked")
            self.assertIn("receipt_path_conflict", res1["blocking_reasons"])
            self.assertEqual(r1.read_bytes(), foreign_bytes)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)

            # 2. Replacing pending receipt in _before_unlink_hook during apply preserves temp & foreign receipt.
            r2 = Path(rd) / "r2" / "f5-unlink-race.receipt.json"
            r2.parent.mkdir(parents=True, exist_ok=True)

            def _replace_r2() -> None:
                r2.write_bytes(foreign_bytes)

            res2 = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r2,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                _before_unlink_hook=_replace_r2,
            )
            self.assertEqual(res2["status"], "blocked")
            self.assertIn("receipt_changed_before_unlink", res2["blocking_reasons"])
            self.assertEqual(r2.read_bytes(), foreign_bytes)
            self.assertEqual(temp.read_bytes(), orig_temp)

            # 3. Replacing pending receipt in _before_lock_hook and _before_unlink_hook during resume.
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(merged_bytes)
            for idx, hook_name in enumerate(("_before_lock_hook", "_before_unlink_hook")):
                rr = Path(rd) / f"resume-{idx}" / f"f5-resume-{idx}.receipt.json"
                rr.parent.mkdir(parents=True, exist_ok=True)
                rr.write_text(
                    json.dumps(
                        {
                            "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                            "operator_authorization": "op-auth",
                            "reconciled_at": "2026-12-30T06:22:37Z",
                            "action": "merge_and_unlink",
                            "temp_path": str(temp),
                            "target_path": str(target),
                            "age_seconds": 90_000,
                            "binding_protection": {
                                "eligible": True,
                                "status": "verified_retired",
                                "binding_id": bid,
                                "state_filename": pfr._binding_state_filename(bid),
                            },
                            "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                            "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                            "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                            "event_summary": {
                                "temp_pending_count": 2,
                                "target_pending_count": 1,
                                "already_in_target_count": 1,
                                "already_applied_in_telemetry_count": 0,
                                "already_applied_by_proof_count": 0,
                                "merged_count": 1,
                                "blocked_count": 0,
                                "already_in_target_event_ids": [ev1[0]["event_id"]],
                                "already_applied_event_ids": [],
                                "merged_event_ids": [ev2[0]["event_id"]],
                                "proof_refs": {},
                            },
                            "unlink_status": "pending_unlink",
                            "unlinked_at": None,
                        }
                    ),
                    encoding="utf-8",
                )

                def _clobber(path: Path = rr) -> None:
                    path.write_bytes(foreign_bytes)

                res_r = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rr,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    **{hook_name: _clobber},
                )
                expected_code = "receipt_path_conflict" if hook_name == "_before_lock_hook" else "receipt_changed_before_unlink"
                self.assertEqual(res_r["status"], "blocked", hook_name)
                self.assertIn(expected_code, res_r["blocking_reasons"], hook_name)
                self.assertEqual(rr.read_bytes(), foreign_bytes, hook_name)
                self.assertEqual(temp.read_bytes(), orig_temp, hook_name)

            # 4. Conditional finalize refuses to overwrite a receipt replaced right after os.unlink(temp).
            rf = Path(rd) / "rf" / "f5-finalize-race.receipt.json"
            rf.parent.mkdir(parents=True, exist_ok=True)
            orig_unlink = os.unlink

            def _swap_receipt_after_temp_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
                orig_unlink(path, *args, **kwargs)
                if Path(path) == temp:
                    rf.write_bytes(foreign_bytes)

            with patch.object(pfr.os, "unlink", side_effect=_swap_receipt_after_temp_unlink):
                res_f = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rf,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_f["status"], "blocked")
            self.assertIn("receipt_finalize_failed", res_f["blocking_reasons"])
            self.assertEqual(rf.read_bytes(), foreign_bytes)
            self.assertFalse(temp.exists())

    def test_finding6_staging_collision_preserves_preexisting_sibling(self) -> None:
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        fixed_uuid = uuid.UUID("11111111-2222-3333-4444-555555555555")
        sentinel = b"preexisting-staging-sibling-do-not-delete"
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-f6-staging"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.f6000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            collision_path = root / f".{target.name}.{os.getpid()}.{fixed_uuid.hex}.tmp"
            collision_path.write_bytes(sentinel)

            with patch.object(pfr.uuid, "uuid4", return_value=fixed_uuid):
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "f6-collision.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res["status"], "blocked")
            self.assertIn("target_merge_write_failed", res["blocking_reasons"])
            self.assertTrue(collision_path.exists())
            self.assertEqual(collision_path.read_bytes(), sentinel)
            self.assertTrue(temp.exists())

            # When our invocation DOES create the staging file and fails on fsync, it cleans up its own file.
            collision_path.unlink()
            with (
                patch.object(pfr.uuid, "uuid4", return_value=fixed_uuid),
                patch.object(pfr.os, "fsync", side_effect=OSError("disk full")),
            ):
                res_fsync = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=Path(rd) / "f6-fsync.receipt.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_fsync["status"], "blocked")
            self.assertIn("target_merge_write_failed", res_fsync["blocking_reasons"])
            self.assertFalse(collision_path.exists())
            self.assertTrue(temp.exists())

    def test_r3_findings_1_to_4_unit_regressions(self) -> None:
        from copy import deepcopy
        import hashlib

        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-r3-all"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.r3000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # Finding 1: target lock created, temp drifted, and foreign receipt created during staging fsync.
            orig_fsync = os.fsync
            lock_path = target.with_name(f"{target.name}.lock")
            for mode, expected_reason in (
                ("lock", "target_lock_changed"),
                ("temp", "stat_changed_before_replace"),
                ("receipt", "receipt_path_conflict"),
            ):
                rpath = Path(rd) / f"r3-f1-{mode}" / f"r3-f1-{mode}.receipt.json"
                rpath.parent.mkdir(parents=True, exist_ok=True)
                armed = {"done": False}

                def _mutate_during_fsync(fd: int, _mode: str = mode, _rp: Path = rpath) -> None:
                    orig_fsync(fd)
                    if not armed["done"]:
                        armed["done"] = True
                        if _mode == "lock":
                            lock_path.write_text("", encoding="utf-8")
                        elif _mode == "temp":
                            temp.write_bytes(orig_temp + b"\n")
                            os.utime(temp, ns=(old_ns, old_ns))
                        elif _mode == "receipt":
                            _rp.write_text('{"foreign":true}\n', encoding="utf-8")

                with patch.object(pfr.os, "fsync", side_effect=_mutate_during_fsync):
                    res = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rpath,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=desired,
                        fleet_state=fleet,
                    )
                self.assertEqual(res["status"], "blocked", mode)
                self.assertIn(expected_reason, res["blocking_reasons"], mode)
                self.assertEqual(target.read_bytes(), orig_target, mode)
                if lock_path.exists():
                    lock_path.unlink()
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))

            # Finding 2: nested 'event' rejected in validator and not_found result.
            temp_rec = {
                "admission_no": 1,
                "journey_id": ev1[1],
                "event_id": ev1[0]["event_id"],
                "sequence_no": ev1[2]["sequence_no"],
                "payload": ev1[0],
            }
            self.assertFalse(
                pfr.validate_positive_applied_event_proof(
                    {"event_id": ev1[0]["event_id"], "status": "applied", "event": ev1[0]}
                )[0]
            )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec, {"status": "not_found", "event": ev1[0]}
                )[0],
                "error",
            )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec,
                    {
                        "event_id": ev1[0]["event_id"],
                        "status": "applied",
                        "event": {"event_id": ev1[0]["event_id"], "status": "applied", "event": ev1[0]},
                    },
                )[0],
                "error",
            )

            # Finding 3: metadata binding_id mismatch, snapshot null/missing/conflicting binding_id,
            # and resume pre-unlink protection flip.
            meta_bad_state = deepcopy(temp_state)
            meta_bad_state["pending"][1]["payload"]["metadata"] = {"runtime_binding_id": "rb-other-paused"}
            temp.write_bytes(json.dumps(meta_bad_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp, ns=(old_ns, old_ns))
            res_meta = pfr.plan_paper_outbox_temp_reconciliation(
                temp, target, now_ns=now_ns, desired_state=desired, fleet_state=fleet
            )
            self.assertIn("payload_binding_identity_mismatch", res_meta["blocking_reasons"])
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            self.assertEqual(
                pfr.classify_outbox_binding_protection(
                    target.name,
                    desired_state={"bindings": [{"binding_id": None, "status": "active"}], "excluded": []},
                    fleet_state=fleet,
                )["status"],
                "malformed_desired_state",
            )
            self.assertEqual(
                pfr.classify_outbox_binding_protection(
                    target.name,
                    desired_state={"bindings": [], "excluded": [_make_binding(bid, status="retired", runtime_binding_id="rb-wrong")]},
                    fleet_state=fleet,
                )["status"],
                "malformed_desired_state",
            )
            self.assertEqual(
                pfr.classify_outbox_binding_protection(
                    target.name,
                    desired_state=desired,
                    fleet_state={"workers": [{"binding_id": None, "status": "running"}]},
                )["status"],
                "malformed_fleet_state",
            )

            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            target.write_bytes(merged_bytes)
            r_resume = Path(rd) / "r3-f3-resume" / "r3-f3-resume.receipt.json"
            r_resume.parent.mkdir(parents=True, exist_ok=True)
            r_resume.write_text(
                json.dumps(
                    {
                        "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                        "operator_authorization": "op-auth",
                        "reconciled_at": "2026-12-30T06:22:37Z",
                        "action": "merge_and_unlink",
                        "temp_path": str(temp),
                        "target_path": str(target),
                        "age_seconds": 90_000,
                        "binding_protection": {
                            "eligible": True,
                            "status": "verified_retired",
                            "binding_id": bid,
                            "state_filename": pfr._binding_state_filename(bid),
                        },
                        "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                        "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                        "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                        "event_summary": {
                            "temp_pending_count": 2,
                            "target_pending_count": 1,
                            "already_in_target_count": 1,
                            "already_applied_in_telemetry_count": 0,
                            "already_applied_by_proof_count": 0,
                            "merged_count": 1,
                            "blocked_count": 0,
                            "already_in_target_event_ids": [ev1[0]["event_id"]],
                            "already_applied_event_ids": [],
                            "merged_event_ids": [ev2[0]["event_id"]],
                            "proof_refs": {},
                        },
                        "unlink_status": "pending_unlink",
                        "unlinked_at": None,
                    }
                ),
                encoding="utf-8",
            )
            prot_state = {"status": "retired"}

            def _provider() -> Dict[str, Any]:
                return {"desired_state": {"bindings": [], "excluded": [_make_binding(bid, status=prot_state["status"])]}, "fleet_state": fleet}

            res_res_flip = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_resume,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                protection_state_provider=_provider,
                _before_unlink_hook=lambda: prot_state.__setitem__("status", "paused"),
            )
            self.assertEqual(res_res_flip["status"], "blocked")
            self.assertIn("protected_paused_binding", res_res_flip["blocking_reasons"])
            self.assertTrue(temp.exists())
            self.assertEqual(json.loads(r_resume.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

    def test_r4_findings_1_to_3_unit_regressions(self) -> None:
        from copy import deepcopy
        import hashlib

        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 90_000 * 10**9
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            bid = "retired-r4-all"
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.r4000001.tmp"
            ev1 = self._make_event_record(note="base")
            target_state = self._seed_outbox(target, [ev1])
            orig_t1 = target.read_bytes()
            ev2 = self._make_event_record(note="extra", prior=target_state["pending"][0])
            # Add a unique target-only pending event on an independent journey BEFORE creating temp
            # (LifecycleTelemetryOutbox(target) sweeps stale temp siblings on init).
            unique_note = "target-unique-note-r4"
            ev_tgt = self._make_event_record(note=unique_note)
            target_with_unique = self._seed_outbox(target, [ev1, ev_tgt])
            temp_state = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            orig_target = target.read_bytes()
            orig_temp = temp.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # Finding 1: same-length os.pwrite 1-byte mutation during staging fsync aborts
            # before os.replace (merge) and before os.link / os.replace (receipt publish/finalize).
            orig_fsync = os.fsync

            def _make_pwrite_fsync(scan_dir: Path, needle: bytes):
                armed = {"done": False}

                def _fn(fd: int) -> None:
                    if not armed["done"]:
                        armed["done"] = True
                        st_info = os.fstat(fd)
                        for cand in scan_dir.iterdir():
                            try:
                                cst = os.lstat(cand)
                            except OSError:
                                continue
                            if (cst.st_dev, cst.st_ino) == (st_info.st_dev, st_info.st_ino):
                                pos = cand.read_bytes().find(needle)
                                self.assertGreaterEqual(pos, 0)
                                os.pwrite(fd, b"Q", pos)
                                break
                    orig_fsync(fd)

                return _fn

            r_merge = Path(rd) / "r4-f1-merge.receipt.json"
            with patch.object(pfr.os, "fsync", side_effect=_make_pwrite_fsync(root, unique_note.encode("utf-8"))):
                res_m = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_merge,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_m["status"], "blocked")
            self.assertIn("staging_changed_before_replace", res_m["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_merge.exists())

            sample_rec = {
                "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                "operator_authorization": "op-auth",
                "reconciled_at": "2026-12-30T06:22:37Z",
                "action": "unlink_only_all_accounted",
                "temp_path": str(temp),
                "target_path": str(target),
                "age_seconds": 90_000,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "state_filename": pfr._binding_state_filename(bid),
                },
                "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                "target_after": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest(), "pending_count": 2},
                "event_summary": {
                    "temp_pending_count": 2,
                    "target_pending_count": 2,
                    "already_in_target_count": 2,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 0,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [r["event_id"] for r in target_with_unique["pending"]],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [],
                    "proof_refs": {},
                },
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
            }
            r_pub = Path(rd) / "r4-f1-pub.receipt.json"
            with patch.object(pfr.os, "fsync", side_effect=_make_pwrite_fsync(Path(rd), b"op-auth")):
                ok_p, pub_code, _pub_err, _psig, _psha = pfr._publish_receipt_no_clobber(r_pub, sample_rec)
            self.assertFalse(ok_p)
            self.assertEqual(pub_code, "receipt_write_failed")
            self.assertFalse(r_pub.exists())

            orig_pub_bytes = (json.dumps(sample_rec, indent=2, sort_keys=True) + "\n").encode("utf-8")
            r_pub.write_bytes(orig_pub_bytes)
            r_pub_sig = pfr.PaperFleetReconciler._lstat_file_state(r_pub)[1]
            self.assertIsNotNone(r_pub_sig)
            fin_rec = deepcopy(sample_rec)
            fin_rec["unlink_status"] = "unlinked"
            fin_rec["unlinked_at"] = "2026-12-30T06:25:00Z"
            with patch.object(pfr.os, "fsync", side_effect=_make_pwrite_fsync(Path(rd), b"op-auth")):
                ok_f, fin_code, _fin_err = pfr._finalize_receipt_conditional(
                    r_pub, fin_rec, r_pub_sig, hashlib.sha256(orig_pub_bytes).hexdigest()
                )
            self.assertFalse(ok_f)
            self.assertEqual(fin_code, "receipt_finalize_failed")
            self.assertEqual(r_pub.read_bytes(), orig_pub_bytes)

            # Finding 2: mutation during post-read protection_state_provider aborts before unlink
            # on both first apply and pending_unlink resume, leaving temp and pending_unlink intact.
            target.write_bytes(orig_t1)
            merged_bytes = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            lock_path = target.with_name(f"{target.name}.lock")
            for mutate_kind, expected_code in (
                ("target", "target_changed_before_unlink"),
                ("temp", "temp_changed_before_unlink"),
                ("receipt", "receipt_changed_before_unlink"),
                ("lock", "target_lock_changed"),
            ):
                # First-apply check (mutate on 4th provider call: after plan/guard, before-replace, and post-read).
                target.write_bytes(orig_t1)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                r_first = Path(rd) / f"first-{mutate_kind}" / f"r4-f2-first-{mutate_kind}.receipt.json"
                r_first.parent.mkdir(parents=True, exist_ok=True)
                calls = {"n": 0}

                def _provider_first(_kind: str = mutate_kind, _rp: Path = r_first, _c: Dict[str, int] = calls) -> Dict[str, Any]:
                    _c["n"] += 1
                    # Call 1: under-guard, Call 2: pre-replace, Call 3: post-read pre-unlink.
                    if _c["n"] == 3:
                        if _kind == "target":
                            target.write_bytes(merged_bytes + b"\n")
                        elif _kind == "temp":
                            temp.write_bytes(orig_temp + b"\n")
                            os.utime(temp, ns=(old_ns, old_ns))
                        elif _kind == "receipt":
                            _rp.write_bytes(b'{"tampered":true}\n')
                        elif _kind == "lock":
                            lock_path.write_text("", encoding="utf-8")
                    return {"desired_state": desired, "fleet_state": fleet}

                res_f2 = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_first,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    protection_state_provider=_provider_first,
                )
                self.assertEqual(res_f2["status"], "blocked", f"first/{mutate_kind}")
                self.assertIn(expected_code, res_f2["blocking_reasons"], f"first/{mutate_kind}")
                self.assertTrue(temp.exists(), f"first/{mutate_kind}")
                self.assertEqual(res_f2.get("unlink_status"), "pending_unlink", f"first/{mutate_kind}")
                if lock_path.exists():
                    lock_path.unlink()

                # Resume check (mutate on 2nd provider call: post-read pre-unlink).
                target.write_bytes(merged_bytes)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                r_res = Path(rd) / f"res-{mutate_kind}" / f"r4-f2-res-{mutate_kind}.receipt.json"
                r_res.parent.mkdir(parents=True, exist_ok=True)
                res_rec = {
                    "schema_version": "paper_outbox_temp_reconciliation_receipt.v1",
                    "operator_authorization": "op-auth",
                    "reconciled_at": "2026-12-30T06:22:37Z",
                    "action": "merge_and_unlink",
                    "temp_path": str(temp),
                    "target_path": str(target),
                    "age_seconds": 90_000,
                    "binding_protection": {
                        "eligible": True,
                        "status": "verified_retired",
                        "binding_id": bid,
                        "state_filename": pfr._binding_state_filename(bid),
                    },
                    "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                    "target_before": {"bytes": len(orig_t1), "sha256": hashlib.sha256(orig_t1).hexdigest()},
                    "target_after": {"bytes": len(merged_bytes), "sha256": hashlib.sha256(merged_bytes).hexdigest(), "pending_count": 2},
                    "event_summary": {
                        "temp_pending_count": 2,
                        "target_pending_count": 1,
                        "already_in_target_count": 1,
                        "already_applied_in_telemetry_count": 0,
                        "already_applied_by_proof_count": 0,
                        "merged_count": 1,
                        "blocked_count": 0,
                        "already_in_target_event_ids": [ev1[0]["event_id"]],
                        "already_applied_event_ids": [],
                        "merged_event_ids": [ev2[0]["event_id"]],
                        "proof_refs": {},
                    },
                    "unlink_status": "pending_unlink",
                    "unlinked_at": None,
                }
                r_res.write_text(json.dumps(res_rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                rcalls = {"n": 0}

                def _provider_res(_kind: str = mutate_kind, _rp: Path = r_res, _c: Dict[str, int] = rcalls) -> Dict[str, Any]:
                    _c["n"] += 1
                    # Call 1: under-guard, Call 2: post-read pre-unlink.
                    if _c["n"] == 2:
                        if _kind == "target":
                            target.write_bytes(merged_bytes + b"\n")
                        elif _kind == "temp":
                            temp.write_bytes(orig_temp + b"\n")
                            os.utime(temp, ns=(old_ns, old_ns))
                        elif _kind == "receipt":
                            _rp.write_bytes(b'{"tampered":true}\n')
                        elif _kind == "lock":
                            lock_path.write_text("", encoding="utf-8")
                    return {"desired_state": desired, "fleet_state": fleet}

                res_r2 = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_res,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    protection_state_provider=_provider_res,
                )
                self.assertEqual(res_r2["status"], "blocked", f"resume/{mutate_kind}")
                self.assertIn(expected_code, res_r2["blocking_reasons"], f"resume/{mutate_kind}")
                self.assertTrue(temp.exists(), f"resume/{mutate_kind}")
                self.assertEqual(res_r2.get("unlink_status"), "pending_unlink", f"resume/{mutate_kind}")
                if lock_path.exists():
                    lock_path.unlink()

            # Finding 3: invalid proof_ref/source and receipt_validation_failed gate before mutation.
            temp_rec = {
                "admission_no": 1,
                "journey_id": ev1[1],
                "event_id": ev1[0]["event_id"],
                "sequence_no": ev1[2]["sequence_no"],
                "payload": ev1[0],
            }
            for bad_pref in ("   ", "", None, 42, " padded "):
                self.assertFalse(
                    pfr.validate_positive_applied_event_proof(
                        {"event_id": ev1[0]["event_id"], "status": "applied", "proof_ref": bad_pref}
                    )[0],
                    repr(bad_pref),
                )
                self.assertEqual(
                    pfr._verify_applied_event_result(
                        temp_rec,
                        {"event_id": ev1[0]["event_id"], "status": "applied", "proof_ref": bad_pref},
                    )[0],
                    "error",
                    repr(bad_pref),
                )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec,
                    {"event_id": ev1[0]["event_id"], "status": "applied", "source": "   "},
                )[0],
                "error",
            )
            self.assertEqual(
                pfr._verify_applied_event_result(
                    temp_rec,
                    {
                        "event_id": ev1[0]["event_id"],
                        "status": "applied",
                        "proof_ref": "outer:1",
                        "event": {"event_id": ev1[0]["event_id"], "status": "applied", "proof_ref": "inner:2"},
                    },
                )[0],
                "mismatch",
            )

            # apply_paper_outbox_temp_reconciliation fails closed before target write if newly
            # constructed pending_receipt fails _validate_reconciliation_receipt.
            target.write_bytes(orig_t1)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            r_val = Path(rd) / "r4-f3-val" / "r4-f3-val.receipt.json"
            r_val.parent.mkdir(parents=True, exist_ok=True)
            with patch.object(pfr, "_validate_reconciliation_receipt", return_value=(False, "forced invalid")):
                res_val = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_val,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_val["status"], "blocked")
            self.assertIn("receipt_validation_failed", res_val["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_t1)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_val.exists())

    def test_pr9532_r5_finding1_proof_binding_identity_checks(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r5-f1"
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9

            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob = LifecycleTelemetryOutbox(target)
            ob.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            target_state = json.loads(target.read_text(encoding="utf-8"))
            ev2_payload, ev2_jid, ev2_cp = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            ev2_payload["binding_id"] = bid
            ev2_payload["runtime_binding_id"] = bid
            ev2_cp["correlation_envelope"] = deepcopy(ev2_payload["correlation_envelope"])
            temp_state = deepcopy(target_state)
            temp_state["pending"].append(
                {
                    "admission_no": temp_state["next_admission_no"],
                    "journey_id": ev2_jid,
                    "event_id": ev2_payload["event_id"],
                    "sequence_no": ev2_cp["sequence_no"],
                    "payload": ev2_payload,
                }
            )
            temp_state["next_admission_no"] += 1
            temp_state["chains"][ev2_jid] = ev2_cp
            orig_target = target.read_bytes()
            orig_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            wrong_payload = deepcopy(ev2_payload)
            wrong_payload["binding_id"] = "other-binding"
            wrong_payload["runtime_binding_id"] = "other-binding"
            wrong_cases = [
                ("both_other_binding", {**wrong_payload, "status": "applied"}, "mismatch"),
                (
                    "outer_ok_event_other",
                    {
                        "status": "applied",
                        "binding_id": bid,
                        "event": {**wrong_payload, "status": "applied"},
                    },
                    "mismatch",
                ),
                (
                    "outer_other_event_ok",
                    {
                        "status": "applied",
                        "binding_id": "other-binding",
                        "event": {**ev2_payload, "status": "applied"},
                    },
                    "mismatch",
                ),
                (
                    "outer_runtime_other_event_ok",
                    {
                        "status": "applied",
                        "runtime_binding_id": "other-binding",
                        "event": {**ev2_payload, "status": "applied"},
                    },
                    "mismatch",
                ),
                (
                    "nested_payload_other",
                    {
                        "status": "applied",
                        "event": {
                            **ev2_payload,
                            "status": "applied",
                            "payload": {"binding_id": "other-binding"},
                        },
                    },
                    "error",
                ),
                (
                    "invalid_null_binding",
                    {"status": "applied", "event": {**ev2_payload, "status": "applied", "binding_id": None}},
                    "error",
                ),
                (
                    "invalid_ws_binding",
                    {"status": "applied", "event": {**ev2_payload, "status": "applied", "binding_id": f" {bid} "}},
                    "error",
                ),
                (
                    "event_contradiction",
                    {
                        "status": "applied",
                        "event": {
                            **ev2_payload,
                            "status": "applied",
                            "binding_id": bid,
                            "runtime_binding_id": "other-binding",
                        },
                    },
                    "error",
                ),
            ]
            ev2_rec = temp_state["pending"][1]
            state_fn = pfr._binding_state_filename(bid)
            for label, result_obj, expected_outcome in wrong_cases:
                outcome, _info, _src = pfr._verify_applied_event_result(
                    ev2_rec,
                    result_obj,
                    expected_state_filename=state_fn,
                    expected_binding_id=bid,
                )
                self.assertEqual(outcome, expected_outcome, label)

            # End-to-end apply blocks on other-binding proof and preserves both files.
            r_bad = meta / "r5-f1-bad.receipt.json"
            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {"status": "applied", "event": wrong_payload},
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", res_bad["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_bad.exists())

            # Matching binding_id and runtime_binding_id in both outer and event succeeds.
            r_ok = meta / "r5-f1-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {
                    "status": "applied",
                    "binding_id": bid,
                    "runtime_binding_id": bid,
                    "event": {**ev2_payload, "status": "applied"},
                },
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), orig_target)

    def test_pr9532_r5_finding3_preserves_admitted_batches_without_pending_merge(self) -> None:
        from unittest.mock import patch

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r5-f3"
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9

            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob_target = LifecycleTelemetryOutbox(target)
            ob_target.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            orig_target = target.read_bytes()
            target_state = json.loads(orig_target.decode("utf-8"))

            temp.write_bytes(orig_target)
            ev2 = self._make_event_record(note="batch-fill", prior=target_state["pending"][0])
            batch_item = {"payload": ev2[0], "journey_id": ev2[1], "checkpoint": ev2[2]}
            LifecycleTelemetryOutbox(temp).admit_many([batch_item], batch_id="fill-123")
            orig_temp = temp.read_bytes()
            os.utime(temp, ns=(old_ns, old_ns))

            applied_checker = lambda rec: {  # noqa: E731
                "status": "applied",
                "event": {**rec["payload"], "status": "applied"},
            }

            # Validation failure prevents losing admitted_batches and preserves temp & target.
            r_fail = meta / "r5-f3-fail.receipt.json"
            orig_validate = LifecycleTelemetryOutbox._validate_state
            validate_calls = {"n": 0}

            def _fail_on_merged(state: Any) -> None:
                validate_calls["n"] += 1
                if validate_calls["n"] == 3:
                    raise ValueError("bad merged state")
                orig_validate(state)

            with patch.object(LifecycleTelemetryOutbox, "_validate_state", side_effect=_fail_on_merged):
                res_fail = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=r_fail,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                    applied_event_checker=applied_checker,
                )
            self.assertEqual(res_fail["status"], "blocked")
            self.assertIn("merged_state_validation_failed", res_fail["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertFalse(r_fail.exists())

            # Plan upgrades to merge_and_unlink with merged_count=0 and merged_admitted_batches=["fill-123"].
            plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertTrue(plan["eligible_for_apply"])
            self.assertEqual(plan["action"], "merge_and_unlink")
            self.assertEqual(plan["event_summary"]["merged_count"], 0)
            self.assertEqual(plan["event_summary"]["merged_admitted_batches"], ["fill-123"])

            # Apply persists admitted_batches onto target, unlinks temp, and keeps replay idempotent.
            r_ok = meta / "r5-f3-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "merge_and_unlink")
            self.assertFalse(temp.exists())
            updated_target = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(updated_target.get("admitted_batches"), ["fill-123"])
            self.assertEqual(len(updated_target["pending"]), 1)

            # Replaying the same admit_many on target is a no-op (pending stays 1).
            replayed_ob = LifecycleTelemetryOutbox(target)
            replayed_ob.admit_many([batch_item], batch_id="fill-123")
            self.assertEqual(len(replayed_ob.pending()), 1)

            # Idempotent rerun reports already_reconciled.
            res_rerun = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_rerun["status"], "already_reconciled")

            # Crash-recovery resume rejects a tampered target missing fill-123.
            target.write_bytes(orig_target)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            r_res = meta / "resume" / "r5-f3-resume.receipt.json"
            r_res.parent.mkdir(parents=True, exist_ok=True)
            tampered_rec = json.loads(r_ok.read_text(encoding="utf-8"))
            tampered_rec["unlink_status"] = "pending_unlink"
            tampered_rec["unlinked_at"] = None
            r_res.write_text(json.dumps(tampered_rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            res_resume_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_res,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_resume_bad["status"], "blocked")
            self.assertIn("resume_target_mismatch", res_resume_bad["blocking_reasons"])
            self.assertTrue(temp.exists())

            # With updated_target intact, resume finishes unlink cleanly.
            target.write_text(json.dumps(updated_target, sort_keys=True, allow_nan=False), encoding="utf-8")
            res_resume_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_res,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=applied_checker,
            )
            self.assertEqual(res_resume_ok["status"], "reconciled")
            self.assertFalse(temp.exists())

    def test_pr9532_r6_finding1_immutable_event_content_verification(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r6-f1"
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9

            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob = LifecycleTelemetryOutbox(target)
            ob.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            target_state = json.loads(target.read_text(encoding="utf-8"))
            ev2_payload, ev2_jid, ev2_cp = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            ev2_payload["event_type"] = "paper_fill_simulated"
            ev2_payload["metrics"] = {"qty": 10}
            ev2_payload["metadata"] = {"symbol": "AAPL"}
            temp_state = deepcopy(target_state)
            temp_state["pending"].append(
                {
                    "admission_no": temp_state["next_admission_no"],
                    "journey_id": ev2_jid,
                    "event_id": ev2_payload["event_id"],
                    "sequence_no": ev2_cp["sequence_no"],
                    "payload": ev2_payload,
                }
            )
            temp_state["next_admission_no"] += 1
            temp_state["chains"][ev2_jid] = ev2_cp
            orig_target = target.read_bytes()
            orig_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            ev2_rec = temp_state["pending"][1]
            mismatch_cases = [
                ("event_type", {"status": "applied", "event": {**deepcopy(ev2_payload), "event_type": "order_rejection"}}),
                ("causal_parent_mismatch", {"status": "applied", "event": {**deepcopy(ev2_payload), "causal_parent_id": str(uuid.uuid4())}}),
                ("causal_parent_none", {"status": "applied", "event": {**deepcopy(ev2_payload), "causal_parent_id": None, "applied": True}}),
                ("metrics_value", {"status": "applied", "event": {**deepcopy(ev2_payload), "metrics": {"qty": 20}}}),
                ("metrics_int_vs_float", {"status": "applied", "event": {**deepcopy(ev2_payload), "metrics": {"qty": 10.0}}}),
                ("metadata_value", {"status": "applied", "event": {**deepcopy(ev2_payload), "metadata": {"symbol": "MSFT"}}}),
                ("metadata_extra_key", {"status": "applied", "event": {**deepcopy(ev2_payload), "metadata": {"symbol": "AAPL", "extra": 1}}}),
                ("extra_top_key", {"status": "applied", "event": {**deepcopy(ev2_payload), "unexpected": "x"}}),
                ("outer_event_type_mismatch", {"status": "applied", "event_type": "order_rejection", "event": deepcopy(ev2_payload)}),
                ("http_omitted_field_no_sha", {"status": "applied", "source": "telemetry_http", "event": {k: v for k, v in deepcopy(ev2_payload).items() if k != "event_type"}}),
                ("invalid_ingested_seq", {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), "ingested_seq": -1}}),
                ("bool_ingested_seq", {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), "ingested_seq": True}}),
            ]
            for label, result_obj in mismatch_cases:
                outcome, _info, _src = pfr._verify_applied_event_result(ev2_rec, result_obj)
                self.assertEqual(outcome, "mismatch", label)
            # Without an explicit positive assertion on the inner event, causal_parent_id=None fails closed as "error".
            cp_none_err, _cp_none_info, _cp_none_src = pfr._verify_applied_event_result(
                ev2_rec,
                {"status": "applied", "event": {**deepcopy(ev2_payload), "causal_parent_id": None}},
            )
            self.assertEqual(cp_none_err, "error")

            # End-to-end apply blocks on event_type mismatch and preserves both files.
            r_bad = meta / "r6-f1-bad.receipt.json"
            bad_ev = {**deepcopy(ev2_payload), "event_type": "order_rejection"}
            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {"status": "applied", "source": "telemetry_http", "event": bad_ev},
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", res_bad["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(r_bad.exists())

            # Positive controls: exact match without and with ingested_seq succeed.
            for label, extra in (("exact", {}), ("with_ingested_seq", {"ingested_seq": 42})):
                outcome, _info, _src = pfr._verify_applied_event_result(
                    ev2_rec,
                    {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), **extra}},
                )
                self.assertEqual(outcome, "already_applied_in_telemetry", label)

            r_ok = meta / "r6-f1-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _rec: {"status": "applied", "source": "telemetry_http", "event": {**deepcopy(ev2_payload), "ingested_seq": 42}},
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), orig_target)

    def test_pr9532_r6_finding4_snapshot_count_contradictions(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r6-f4"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        good_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "active_count": 0, "excluded_count": 1}
        good_fleet = {"workers": [], "worker_count": 0, "running_count": 0}

        # Direct classification checks.
        ok = pfr.classify_outbox_binding_protection(target_name, desired_state=good_desired, fleet_state=good_fleet)
        self.assertTrue(ok["eligible"])

        bad_fleet_cases = [
            ("workers_empty_both_1", {"workers": [], "worker_count": 1, "running_count": 1}),
            ("workers_empty_worker_count_1", {"workers": [], "worker_count": 1}),
            ("workers_empty_running_count_1", {"workers": [], "running_count": 1}),
            ("stopped_worker_running_count_1", {"workers": [{"binding_id": "other", "status": "stopped"}], "worker_count": 1, "running_count": 1}),
            ("running_worker_running_count_0", {"workers": [{"binding_id": "other", "status": "running"}], "worker_count": 1, "running_count": 0}),
            ("bool_worker_count", {"workers": [], "worker_count": False, "running_count": 0}),
            ("float_running_count", {"workers": [], "worker_count": 0, "running_count": 0.0}),
        ]
        for label, bad_fleet in bad_fleet_cases:
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=good_desired, fleet_state=bad_fleet)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "malformed_fleet_state", label)

        bad_desired_cases = [
            ("active_count_1", {**good_desired, "active_count": 1}),
            ("binding_count_1", {**good_desired, "binding_count": 1}),
            ("bindings_count_1", {**good_desired, "bindings_count": 1}),
            ("excluded_count_2", {**good_desired, "excluded_count": 2}),
            ("bool_active_count", {**good_desired, "active_count": False}),
            ("str_excluded_count", {**good_desired, "excluded_count": "1"}),
        ]
        for label, bad_desired in bad_desired_cases:
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=bad_desired, fleet_state=good_fleet)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "malformed_desired_state", label)

        # Apply & refresh checks (initial, under-guard, pre-replace, pre-unlink, and resume).
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            ob = LifecycleTelemetryOutbox(target)
            ob.admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            target_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=target_state["pending"][0])
            temp_state = deepcopy(target_state)
            temp_state["pending"].append(
                {
                    "admission_no": temp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            temp_state["next_admission_no"] += 1
            temp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(temp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            # Initial contradictory fleet snapshot blocks without writing receipt.
            r_init = meta / "r6-f4-init.receipt.json"
            res_init = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_init,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=good_desired,
                fleet_state={"workers": [], "worker_count": 1, "running_count": 1},
            )
            self.assertEqual(res_init["status"], "blocked")
            self.assertIn("malformed_fleet_state", res_init["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertFalse(r_init.exists())

            # Refresh-time contradiction on calls 1 (under-guard), 2 (pre-replace), 3 (pre-unlink).
            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r6-f4-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": good_desired, "fleet_state": {"workers": [], "worker_count": 1, "running_count": 1}}
                    return {"desired_state": good_desired, "fleet_state": good_fleet}

                res_ref = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=good_desired,
                    fleet_state=good_fleet,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res_ref["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("malformed_fleet_state", res_ref["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res_ref.get("unlink_status"), "pending_unlink")
                    # Resume refresh contradiction also blocks and keeps pending_unlink.
                    res_res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=good_fleet,
                        protection_state_provider=lambda: {
                            "desired_state": {**good_desired, "excluded_count": 9},
                            "fleet_state": good_fleet,
                        },
                    )
                    self.assertEqual(res_res_bad["status"], "blocked")
                    self.assertIn("malformed_desired_state", res_res_bad["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(res_res_bad.get("unlink_status"), "pending_unlink")

                    # Resume with consistent counts succeeds.
                    res_res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=good_fleet,
                        protection_state_provider=lambda: {"desired_state": good_desired, "fleet_state": good_fleet},
                    )
                    self.assertEqual(res_res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r7_finding2_payload_keys_overlapping_proof_metadata(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        ev1 = self._make_event_record(note="base")
        ev1_payload = {
            **deepcopy(ev1[0]),
            "source": "paper-original",
            "status": "filled",
            "verified": False,
            "proof_ref": "orig-ref",
            "payload_sha256": "payload-native-sha",
        }
        rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": ev1_payload["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": ev1_payload,
        }

        # Mutated or omitted payload keys that share names with proof metadata MUST fail closed.
        for label, bad_event in (
            ("source_mutated", {**deepcopy(ev1_payload), "source": "other"}),
            ("source_omitted", {k: v for k, v in ev1_payload.items() if k != "source"}),
            ("status_mutated", {**deepcopy(ev1_payload), "status": "other"}),
            ("status_omitted", {k: v for k, v in ev1_payload.items() if k != "status"}),
            ("verified_mutated", {**deepcopy(ev1_payload), "verified": True}),
            ("proof_ref_mutated", {**deepcopy(ev1_payload), "proof_ref": "other-ref"}),
            ("payload_sha256_mutated", {**deepcopy(ev1_payload), "payload_sha256": "other-sha"}),
        ):
            outcome, _msg, _src = pfr._verify_applied_event_result(
                rec,
                {"status": "applied", "source": "telemetry_http", "event": bad_event},
            )
            self.assertEqual(outcome, "mismatch", label)

        # File proof with mutated overlapping source MUST also mismatch.
        file_outcome, _fmsg, _fsrc = pfr._verify_applied_event_result(
            rec,
            {
                "status": "applied",
                "source": "applied_events_file",
                "event": {**deepcopy(ev1_payload), "source": "other"},
            },
        )
        self.assertEqual(file_outcome, "mismatch")

        # Exact matching payload (even with verified=False and status="filled") succeeds.
        ok_outcome, _ok_msg, ok_src = pfr._verify_applied_event_result(
            rec,
            {"status": "applied", "source": "telemetry_http", "event": deepcopy(ev1_payload)},
        )
        self.assertEqual(ok_outcome, "already_applied_in_telemetry")
        self.assertEqual(ok_src, "telemetry_http")

        # End-to-end apply rejects mutated source and succeeds on exact match.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r7-f2"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            base_ev = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=base_ev[0], journey_id=base_ev[1], checkpoint=base_ev[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            ev2_payload = {**deepcopy(ev2[0]), "source": "paper-original"}
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2_payload,
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            r_bad = meta / "r7-f2-bad.receipt.json"
            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _r: {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": {**deepcopy(ev2_payload), "source": "other"},
                },
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("telemetry_event_identity_mismatch", res_bad["blocking_reasons"])
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertFalse(r_bad.exists())

            r_ok = meta / "r7-f2-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                applied_event_checker=lambda _r: {
                    "status": "applied",
                    "source": "telemetry_http",
                    "event": deepcopy(ev2_payload),
                },
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_all_accounted")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), orig_target)

    def test_pr9532_r7_finding3_strict_tenant_matching(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        ev1 = self._make_event_record(note="base")
        payload = deepcopy(ev1[0])
        tid, err = pfr.extract_strict_event_tenant_id(payload)
        self.assertEqual((tid, err), ("default", None))
        self.assertEqual(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "tenant_id": "default"}), ("default", None))
        self.assertEqual(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "metadata": {"tenant_id": "default"}}), ("default", None))
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "tenant_id": "another"})[1])
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "metadata": {"tenant_id": "another"}})[1])
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({**deepcopy(payload), "tenant_id": " default "})[1])
        self.assertIsNotNone(pfr.extract_strict_event_tenant_id({"event_id": "x"})[1])

        rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": payload["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": payload,
        }
        self.assertEqual(pfr._verify_applied_event_result(rec, {"status": "not_found", "lookup_tenant_id": "another"})[0], "error")
        self.assertEqual(pfr._verify_applied_event_result(rec, {"status": "not_found", "tenant_id": "another"})[0], "error")
        self.assertEqual(pfr._verify_applied_event_result(rec, {"status": "not_found", "lookup_tenant_id": "default"})[0], "not_found")
        self.assertEqual(
            pfr._verify_applied_event_result(
                rec,
                {"status": "applied", "lookup_tenant_id": "another", "event": deepcopy(payload)},
            )[0],
            "mismatch",
        )
        other_env = {**deepcopy(payload["correlation_envelope"]), "tenant_id": "another"}
        self.assertEqual(
            pfr._verify_applied_event_result(
                rec,
                {"status": "applied", "event": {**deepcopy(payload), "correlation_envelope": other_env}},
            )[0],
            "mismatch",
        )

        with tempfile.TemporaryDirectory() as sd:
            root = Path(sd)
            bid = "rb-pr9532-r7-f3"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            temp.write_bytes(target.read_bytes())
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            bad_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                expected_tenant_id="another",
            )
            self.assertFalse(bad_plan["eligible_for_apply"])
            self.assertIn("event_tenant_mismatch", bad_plan["blocking_reasons"])

            blank_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                expected_tenant_id="   ",
            )
            self.assertFalse(blank_plan["eligible_for_apply"])
            self.assertIn("invalid_tenant_id", blank_plan["blocking_reasons"])

            ok_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                expected_tenant_id="default",
            )
            self.assertTrue(ok_plan["eligible_for_apply"])

    def test_pr9532_r7_finding4_contradictory_retirement_proof_and_non_paper_scope(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        bid = "rb-pr9532-r7-f4"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        retired_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}], "fleet_stages": ["paper"]}
        empty_desired = {"bindings": [], "excluded": []}
        good_fleet = {"workers": []}
        retired_proof = {"binding_id": bid, "status": "retired", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"}
        paused_proof = {"binding_id": bid, "status": "paused", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"}
        active_proof = {"binding_id": bid, "status": "active", "source": "ops", "verified_at": "2026-12-30T06:22:37Z"}

        # Contradictory same-binding retirement_proof blocks even when desired_state says retired.
        for label, bad_rp in (
            ("paused", paused_proof),
            ("active", active_proof),
            ("non_mapping", "retired"),
            ("missing_source", {"binding_id": bid, "status": "retired", "verified_at": "2026-12-30T06:22:37Z"}),
            ("tenant_conflict", {**retired_proof, "tenant_id": "another"}),
        ):
            des = {
                "bindings": [],
                "excluded": [{"binding_id": bid, "status": "retired", "tenant_id": "default"}],
            }
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=des, fleet_state=good_fleet, retirement_proof=bad_rp)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "contradictory_retirement_proof", label)

        # Reverse case still blocks.
        rev = pfr.classify_outbox_binding_protection(
            target_name,
            desired_state={"bindings": [], "excluded": [{"binding_id": bid, "status": "paused"}]},
            fleet_state=good_fleet,
            retirement_proof=retired_proof,
        )
        self.assertFalse(rev["eligible"])
        self.assertEqual(rev["status"], "protected_paused_binding")

        # Explicit non-paper fleet_stages / deployment_mode / stage / environment refused.
        for label, bad_des in (
            ("canary_stage", {**empty_desired, "fleet_stages": ["canary"]}),
            ("mixed_stages", {**empty_desired, "fleet_stages": ["paper", "canary"]}),
            ("empty_stages", {**empty_desired, "fleet_stages": []}),
            ("canary_mode", {**retired_desired, "deployment_mode": "canary"}),
        ):
            res = pfr.classify_outbox_binding_protection(target_name, desired_state=bad_des, fleet_state=good_fleet, retirement_proof=retired_proof)
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "non_paper_scope", label)

        # Positive control with fleet_stages=["paper"] and matching retired proof succeeds.
        ok = pfr.classify_outbox_binding_protection(target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=retired_proof)
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Canary correlation envelope rejected + refresh/resume contradictions rejected.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"

            canary_env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "canary"},
                producer="paper_runtime",
                now="2026-10-15T00:00:00Z",
            )
            canary_payload = {
                "event_id": canary_env["event_id"],
                "aggregate_type": "trade_journey",
                "aggregate_id": canary_env["journey_id"],
                "sequence_no": 1,
                "causal_parent_id": canary_env["causation_event_id"],
                "correlation_envelope": canary_env,
            }
            canary_cp = {"sequence_no": 1, "event_id": canary_env["event_id"], "correlation_envelope": canary_env}
            LifecycleTelemetryOutbox(target).admit(payload=canary_payload, journey_id=canary_env["journey_id"], checkpoint=canary_cp)
            temp.write_bytes(target.read_bytes())
            os.utime(temp, ns=(old_ns, old_ns))
            canary_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=good_fleet,
            )
            self.assertFalse(canary_plan["eligible_for_apply"])
            self.assertIn("non_paper_scope", canary_plan["blocking_reasons"])

            # Rebuild clean paper outbox for refresh & resume checks.
            target.unlink()
            temp.unlink()
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))

            for fail_call, flip_payload, expected_reason in (
                (1, {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": paused_proof}, "contradictory_retirement_proof"),
                (2, {"desired_state": {**retired_desired, "fleet_stages": ["canary"]}, "fleet_state": good_fleet, "retirement_proof": retired_proof}, "non_paper_scope"),
                (3, {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": paused_proof}, "contradictory_retirement_proof"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r7-f4-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _fp: Dict[str, Any] = flip_payload):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return _fp
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": retired_proof}

                res_ref = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=retired_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res_ref["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn(expected_reason, res_ref["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res_ref.get("unlink_status"), "pending_unlink")
                    # Resume with contradictory paused proof blocks.
                    res_res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=paused_proof,
                    )
                    self.assertEqual(res_res_bad["status"], "blocked")
                    self.assertIn("contradictory_retirement_proof", res_res_bad["blocking_reasons"])
                    self.assertTrue(temp.exists())

                    # Resume with consistent retired proof succeeds.
                    res_res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=retired_proof,
                    )
                    self.assertEqual(res_res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r7_finding5_non_finite_float_overflow_rejected(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        for raw_num in (b"1e999", b"-1e999", b"1e309", b"1E400"):
            with self.assertRaises(ValueError):
                pfr._strict_json_loads(b'{"price":' + raw_num + b"}")
        self.assertEqual(pfr._strict_json_loads(b'{"price":123.45}'), {"price": 123.45})
        self.assertFalse(pfr._json_exact_equal(float("inf"), float("inf")))
        self.assertFalse(pfr._json_exact_equal(float("-inf"), float("-inf")))
        self.assertTrue(pfr._json_exact_equal(123.45, 123.45))

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r7-f5"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            base_state_holder = root / "holder.json"
            LifecycleTelemetryOutbox(base_state_holder).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            base_state = json.loads(base_state_holder.read_text(encoding="utf-8"))
            base_state["pending"][0]["payload"]["metrics"] = {"price": "__PRICE_SENTINEL__"}
            template = json.dumps(base_state, sort_keys=True, allow_nan=False)
            raw_target = template.replace('"__PRICE_SENTINEL__"', "1e999").encode("utf-8")
            raw_temp = template.replace('"__PRICE_SENTINEL__"', "2e999").encode("utf-8")
            target.write_bytes(raw_target)
            temp.write_bytes(raw_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            r_bad = meta / "r7-f5-bad.receipt.json"
            plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertFalse(plan["eligible_for_apply"])
            self.assertIn("temp_invalid_json", plan["blocking_reasons"])

            res_bad = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_bad,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_bad["status"], "blocked")
            self.assertIn("temp_invalid_json", res_bad["blocking_reasons"])
            self.assertEqual(target.read_bytes(), raw_target)
            self.assertEqual(temp.read_bytes(), raw_temp)
            self.assertFalse(r_bad.exists())

            # Non-finite min_age_seconds fails closed.
            inf_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                min_age_seconds=float("inf"),
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertFalse(inf_plan["eligible_for_apply"])
            self.assertIn("invalid_min_age_seconds", inf_plan["blocking_reasons"])

            # Positive control: finite metrics.price=123.45 reconciles and outbox snapshot stays ok.
            finite_raw = template.replace('"__PRICE_SENTINEL__"', "123.45").encode("utf-8")
            target.write_bytes(finite_raw)
            temp.write_bytes(finite_raw)
            os.utime(temp, ns=(old_ns, old_ns))
            r_ok = meta / "r7-f5-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=r_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertEqual(res_ok["action"], "unlink_only_identical")
            self.assertFalse(temp.exists())
            snap = LifecycleTelemetryOutbox(target).snapshot()
            self.assertEqual(snap["status"], "ok")

    def test_pr9532_r8_finding1_identity_only_proof_rejected(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr

        ev1 = self._make_event_record(note="base")
        payload = deepcopy(ev1[0])
        temp_rec = {
            "admission_no": 1,
            "journey_id": ev1[1],
            "event_id": payload["event_id"],
            "sequence_no": ev1[2]["sequence_no"],
            "payload": payload,
        }
        truncated_4 = {
            "event_id": payload["event_id"],
            "aggregate_id": payload["aggregate_id"],
            "sequence_no": payload["sequence_no"],
            "correlation_envelope": deepcopy(payload["correlation_envelope"]),
        }
        truncated_6_missing_note = {
            **deepcopy(truncated_4),
            "aggregate_type": payload["aggregate_type"],
            "causal_parent_id": payload["causal_parent_id"],
        }

        self.assertFalse(pfr.validate_positive_applied_event_proof(truncated_4)[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {"status": "applied", "source": "applied_events_file", "event": truncated_4},
            )[0],
            "error",
        )
        self.assertTrue(pfr.validate_positive_applied_event_proof(truncated_6_missing_note)[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {"status": "applied", "source": "applied_events_file", "event": truncated_6_missing_note},
            )[0],
            "mismatch",
        )

        # Positive controls: explicit positive flag OR validated complete persisted event.
        self.assertTrue(pfr.validate_positive_applied_event_proof({"event_id": payload["event_id"], "applied": True})[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {
                    "status": "applied",
                    "source": "applied_events_file",
                    "event": {"event_id": payload["event_id"], "applied": True},
                },
            )[0],
            "already_applied_by_proof",
        )
        self.assertTrue(pfr.validate_positive_applied_event_proof(deepcopy(payload))[0])
        self.assertEqual(
            pfr._verify_applied_event_result(
                temp_rec,
                {
                    "status": "applied",
                    "source": "applied_events_file",
                    "event": deepcopy(payload),
                },
            )[0],
            "already_applied_by_proof",
        )

    def test_pr9532_r8_finding2_protection_health_initial_refresh_and_resume(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r8-f2"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        retired_desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
        good_fleet = {
            "reconciler": "paper_fleet_reconciler",
            "cycle_count": 1,
            "is_leader": True,
            "last_error": None,
            "worker_count": 0,
            "running_count": 0,
            "workers": [],
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "source": "runtime-manager",
            "verified_at": "2026-12-30T11:00:00Z",
            "verified": True,
        }
        bad_proof = {
            **good_proof,
            "verified": False,
            "failed": True,
            "error": "lookup_failed",
        }

        for label, bad_rp in (
            ("combined", bad_proof),
            ("verified_false", {**good_proof, "verified": False}),
            ("failed_true", {**good_proof, "failed": True}),
            ("error_str", {**good_proof, "error": "lookup_failed"}),
            ("partial_true", {**good_proof, "partial": True}),
            ("incomplete_true", {**good_proof, "incomplete": True}),
            ("paused_true", {**good_proof, "paused": True}),
            ("retired_false", {**good_proof, "retired": False}),
        ):
            r_empty = pfr.classify_outbox_binding_protection(
                target_name, desired_state=empty_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_empty["eligible"], label)
            self.assertEqual(r_empty["status"], "unverified_binding_status", label)

            r_ret = pfr.classify_outbox_binding_protection(
                target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_ret["eligible"], label)
            self.assertEqual(r_ret["status"], "contradictory_retirement_proof", label)

        for label, bad_des in (
            ("failed", {**retired_desired, "failed": True}),
            ("partial", {**retired_desired, "partial": True}),
            ("truncated", {**retired_desired, "truncated": True}),
            ("error", {**retired_desired, "error": "boom"}),
            ("status_failed", {**retired_desired, "status": "failed"}),
            ("next_cursor", {**retired_desired, "next_cursor": "p2"}),
            ("include_excluded_false", {**retired_desired, "include_excluded": False}),
            ("entry_verified_false", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired", "verified": False}]}),
        ):
            r = pfr.classify_outbox_binding_protection(target_name, desired_state=bad_des, fleet_state=good_fleet)
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_desired_state", label)

        for label, bad_flt in (
            ("failed", {**good_fleet, "failed": True}),
            ("partial", {**good_fleet, "partial": True}),
            ("last_error", {**good_fleet, "last_error": "poll_failed"}),
            ("cycle_zero", {**good_fleet, "cycle_count": 0}),
            ("not_leader", {**good_fleet, "is_leader": False}),
            ("status_degraded", {**good_fleet, "status": "degraded"}),
        ):
            r = pfr.classify_outbox_binding_protection(target_name, desired_state=retired_desired, fleet_state=bad_flt)
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_fleet_state", label)

        ok = pfr.classify_outbox_binding_protection(
            target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=good_proof
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Refresh & resume checks.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r8-f2-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": empty_desired, "fleet_state": good_fleet, "retirement_proof": bad_proof}
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("unverified_binding_status", res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    # Resume with failed/partial fleet_state blocks.
                    res_rb = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state={**good_fleet, "partial": True},
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_rb["status"], "blocked")
                    self.assertIn("malformed_fleet_state", res_rb["blocking_reasons"])
                    self.assertTrue(temp.exists())

    def test_pr9532_r8_finding3_tenant_binding_across_outboxes_refreshes_and_resume(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox
        from services.trade_journey.correlation_envelope import propagate_envelope

        bid = "rb-pr9532-r8-f3"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        good_fleet = {"workers": []}

        def _des(tenant: str) -> Dict[str, Any]:
            return {
                "bindings": [],
                "excluded": [{"binding_id": bid, "status": "retired", "metadata": {"tenant_id": tenant}}],
            }

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"

            # Single-journey mixed tenant (ev1 default, ev2+checkpoint other-x) blocked without expected_tenant_id.
            ev1 = self._make_event_record(note="base-default")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            other_env = propagate_envelope(
                ev1[0]["correlation_envelope"],
                producer="paper_runtime",
                event_id=str(uuid.uuid4()),
                event_time="2026-10-15T00:01:00Z",
            )
            other_env["tenant_id"] = "other-x"
            mixed_state = deepcopy(t_state)
            mixed_state["pending"].append(
                {
                    "admission_no": mixed_state["next_admission_no"],
                    "journey_id": ev1[1],
                    "event_id": other_env["event_id"],
                    "sequence_no": 2,
                    "payload": {
                        "event_id": other_env["event_id"],
                        "aggregate_type": "trade_journey",
                        "aggregate_id": ev1[1],
                        "sequence_no": 2,
                        "causal_parent_id": other_env["causation_event_id"],
                        "correlation_envelope": other_env,
                        "note": "other-x",
                    },
                }
            )
            mixed_state["next_admission_no"] += 1
            mixed_state["chains"][ev1[1]] = {
                "sequence_no": 2,
                "event_id": other_env["event_id"],
                "correlation_envelope": other_env,
            }
            temp.write_bytes(json.dumps(mixed_state, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(temp, ns=(old_ns, old_ns))
            for label, des in (
                ("with_des_tenant", _des("default")),
                ("no_des_tenant", {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}),
            ):
                mixed_plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=des, fleet_state=good_fleet
                )
                self.assertFalse(mixed_plan["eligible_for_apply"], label)
                self.assertIn("event_tenant_mismatch", mixed_plan["blocking_reasons"], label)

            # Rebuild clean default-only files and test tenant drift at apply calls 1/2/3 and resume calls 1/2.
            ev2 = self._make_event_record(note="ev2-default", prior=t_state["pending"][0])
            clean_temp_state = deepcopy(t_state)
            clean_temp_state["pending"].append(
                {
                    "admission_no": clean_temp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            clean_temp_state["next_admission_no"] += 1
            clean_temp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(clean_temp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r8-f3-app-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    tenant = "other-x" if _c["n"] == _fc else "default"
                    return {"desired_state": _des(tenant), "fleet_state": good_fleet}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=_des("default"),
                    fleet_state=good_fleet,
                    expected_tenant_id="default",
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("event_tenant_mismatch", res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["tenant_id"], "default")
                    for res_fail_call in (1, 2):
                        rcalls = {"n": 0}

                        def _rprov(_rfc: int = res_fail_call, _rc: Dict[str, int] = rcalls):
                            _rc["n"] += 1
                            tenant = "other-x" if _rc["n"] == _rfc else "default"
                            return {"desired_state": _des(tenant), "fleet_state": good_fleet}

                        res_rb = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=_des("default"),
                            fleet_state=good_fleet,
                            expected_tenant_id="default",
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rb["status"], "blocked", f"resume fail_call={res_fail_call}")
                        self.assertIn("event_tenant_mismatch", res_rb["blocking_reasons"], f"resume fail_call={res_fail_call}")
                        self.assertTrue(temp.exists(), f"resume fail_call={res_fail_call}")

                    # Positive resume control succeeds and records default.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=_des("default"),
                        fleet_state=good_fleet,
                        expected_tenant_id="default",
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["tenant_id"], "default")

                    # already_reconciled with wrong expected_tenant_id blocks.
                    res_ar_bad = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=_des("default"),
                        fleet_state=good_fleet,
                        expected_tenant_id="other-x",
                    )
                    self.assertEqual(res_ar_bad["status"], "blocked")
                    self.assertIn("event_tenant_mismatch", res_ar_bad["blocking_reasons"])

    def test_pr9532_r8_finding4_lossy_float_conversion_rejected(self) -> None:
        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        for raw_num in (
            b"100.000000000000001",
            b"100.000000000000002",
            b"1e-999",
            b"2e-999",
            b"-1e-999",
            b"9007199254740993.0",
            b"1.7976931348623158e308",
        ):
            with self.assertRaises(ValueError, msg=raw_num.decode("ascii")):
                pfr._strict_json_loads(b'{"price":' + raw_num + b"}")

        for ok_raw, expected in (
            (b"100.0", 100.0),
            (b"123.45", 123.45),
            (b"0.1", 0.1),
            (b"1.0000000000000002", 1.0000000000000002),
            (b"0.0", 0.0),
            (b"-0.0", -0.0),
            (b"9007199254740992.0", 9007199254740992.0),
        ):
            parsed = pfr._strict_json_loads(b'{"price":' + ok_raw + b"}")
            self.assertTrue(pfr._json_exact_equal(parsed["price"], expected), ok_raw.decode("ascii"))

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            bid = "rb-pr9532-r8-f4"
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            holder = meta / "holder.json"
            LifecycleTelemetryOutbox(holder).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            base_state = json.loads(holder.read_text(encoding="utf-8"))
            base_state["pending"][0]["payload"]["price"] = "__PRICE_SENTINEL__"
            template = json.dumps(base_state, sort_keys=True, allow_nan=False)
            desired = {"bindings": [], "excluded": [{"binding_id": bid, "status": "retired"}]}
            fleet = {"workers": []}

            for label, tgt_num, tmp_num in (
                ("precision_loss", "100.000000000000001", "100.000000000000002"),
                ("underflow", "1e-999", "2e-999"),
            ):
                raw_target = template.replace('"__PRICE_SENTINEL__"', tgt_num).encode("utf-8")
                raw_temp = template.replace('"__PRICE_SENTINEL__"', tmp_num).encode("utf-8")
                target.write_bytes(raw_target)
                temp.write_bytes(raw_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r8-f4-{label}.receipt.json"
                plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=desired, fleet_state=fleet
                )
                self.assertFalse(plan["eligible_for_apply"], label)
                self.assertIn("temp_invalid_json", plan["blocking_reasons"], label)
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn("temp_invalid_json", res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), raw_target, label)
                self.assertEqual(temp.read_bytes(), raw_temp, label)
                self.assertFalse(rp.exists(), label)

            ok_raw = template.replace('"__PRICE_SENTINEL__"', "100.25").encode("utf-8")
            target.write_bytes(ok_raw)
            temp.write_bytes(ok_raw)
            os.utime(temp, ns=(old_ns, old_ns))
            rp_ok = meta / "r8-f4-ok.receipt.json"
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=rp_ok,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_ok["status"], "reconciled")
            self.assertFalse(temp.exists())
            self.assertEqual(target.read_bytes(), ok_raw)

    def test_pr9532_r9_contradictory_retirement_and_worker_evidence(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r9-contra"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        good_excluded_entry = {
            "binding_id": bid,
            "status": "retired",
            "exclusion_reason": "terminal_status",
            "policy_envelope": {
                "stage": "paper",
                "fleet_eligible": False,
                "exclusion_reason": "terminal_status",
            },
        }
        retired_desired = {"bindings": [], "excluded": [good_excluded_entry]}
        good_stopped_worker = {
            "binding_id": bid,
            "status": "stopped",
            "running": False,
            "stopped": True,
            "state": "stopped",
            "last_error": None,
        }
        good_fleet = {
            "reconciler": "paper_fleet_reconciler",
            "cycle_count": 1,
            "is_leader": True,
            "last_error": None,
            "worker_count": 1,
            "running_count": 0,
            "workers": [good_stopped_worker],
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "state": "retired",
            "retired": True,
            "paused": False,
            "source": "runtime-manager",
            "verified_at": "2026-12-30T11:30:00Z",
            "verified": True,
        }

        # Contradictory retirement_proof shapes rejected on both empty and retired desired states.
        for label, bad_rp in (
            ("state_paused", {**good_proof, "state": "paused"}),
            ("binding_state_paused", {**good_proof, "binding_state": "paused"}),
            ("lifecycle_state_active", {**good_proof, "lifecycle_state": "active"}),
            ("exclusion_reason_draining", {**good_proof, "exclusion_reason": "draining"}),
            ("draining_true", {**good_proof, "draining": True}),
            ("fleet_eligible_true", {**good_proof, "fleet_eligible": True}),
            ("is_retired_false", {**good_proof, "is_retired": False}),
            (
                "policy_envelope_draining",
                {**good_proof, "policy_envelope": {"stage": "paper", "exclusion_reason": "draining"}},
            ),
            (
                "policy_envelope_eligible",
                {**good_proof, "policy_envelope": {"stage": "paper", "fleet_eligible": True}},
            ),
        ):
            r_empty = pfr.classify_outbox_binding_protection(
                target_name, desired_state=empty_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_empty["eligible"], label)
            self.assertEqual(r_empty["status"], "unverified_binding_status", label)

            r_ret = pfr.classify_outbox_binding_protection(
                target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=bad_rp
            )
            self.assertFalse(r_ret["eligible"], label)
            self.assertEqual(r_ret["status"], "contradictory_retirement_proof", label)

        # Contradictory desired_state.excluded entries rejected.
        for label, bad_entry in (
            ("exclusion_reason_draining", {**good_excluded_entry, "exclusion_reason": "draining"}),
            ("exclusion_reason_non_active", {**good_excluded_entry, "exclusion_reason": "non_active_status"}),
            ("state_paused", {**good_excluded_entry, "state": "paused"}),
            ("draining_true", {**good_excluded_entry, "draining": True}),
            (
                "policy_envelope_draining",
                {**good_excluded_entry, "policy_envelope": {"stage": "paper", "exclusion_reason": "draining"}},
            ),
            (
                "policy_envelope_eligible",
                {**good_excluded_entry, "policy_envelope": {"stage": "paper", "fleet_eligible": True}},
            ),
        ):
            bad_des = {"bindings": [], "excluded": [bad_entry]}
            r = pfr.classify_outbox_binding_protection(
                target_name, desired_state=bad_des, fleet_state=good_fleet
            )
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_desired_state", label)

        # Contradictory matching stopped worker entries rejected.
        for label, bad_worker in (
            ("running_true", {**good_stopped_worker, "running": True}),
            ("active_true", {**good_stopped_worker, "active": True}),
            ("alive_true", {**good_stopped_worker, "alive": True}),
            ("stopped_false", {**good_stopped_worker, "stopped": False}),
            ("state_running", {**good_stopped_worker, "state": "running"}),
            ("state_paused", {**good_stopped_worker, "state": "paused"}),
            ("failed_true", {**good_stopped_worker, "failed": True}),
            ("last_error", {**good_stopped_worker, "last_error": "stop_failed"}),
        ):
            bad_flt = {**good_fleet, "workers": [bad_worker]}
            r = pfr.classify_outbox_binding_protection(
                target_name, desired_state=retired_desired, fleet_state=bad_flt
            )
            self.assertFalse(r["eligible"], label)
            self.assertEqual(r["status"], "malformed_fleet_state", label)

        # Positive control passes.
        ok = pfr.classify_outbox_binding_protection(
            target_name, desired_state=retired_desired, fleet_state=good_fleet, retirement_proof=good_proof
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Initial, refresh (calls 1, 2, 3), and pending_unlink resume checks.
        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            # Initial failures: zero mutation, no receipt.
            bad_proof_paused = {**good_proof, "state": "paused"}
            bad_des_draining = {"bindings": [], "excluded": [{**good_excluded_entry, "exclusion_reason": "draining"}]}
            bad_flt_running = {**good_fleet, "workers": [{**good_stopped_worker, "running": True}]}
            for label, des, flt, prf, expected_reason in (
                ("init_proof_paused", empty_desired, good_fleet, bad_proof_paused, "unverified_binding_status"),
                ("init_excl_draining", bad_des_draining, good_fleet, None, "malformed_desired_state"),
                ("init_worker_running", retired_desired, bad_flt_running, None, "malformed_fleet_state"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r9-{label}.receipt.json"
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=des,
                    fleet_state=flt,
                    retirement_proof=prf,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)
                self.assertFalse(rp.exists(), label)

            # Refresh calls 1, 2, 3 inject each contradictory shape.
            refresh_faults = (
                (1, empty_desired, good_fleet, bad_proof_paused, "unverified_binding_status"),
                (2, bad_des_draining, good_fleet, good_proof, "malformed_desired_state"),
                (3, retired_desired, bad_flt_running, good_proof, "malformed_fleet_state"),
            )
            for fail_call, f_des, f_flt, f_prf, expected_reason in refresh_faults:
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r9-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _d=f_des, _f=f_flt, _p=f_prf):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn(expected_reason, res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    # Initial resume blocked on contradictory evidence.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=bad_des_draining,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn("malformed_desired_state", res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())

                    # Resume refresh calls 1 and 2 blocked.
                    for r_call, r_des, r_flt, r_prf, r_reason in (
                        (1, empty_desired, good_fleet, bad_proof_paused, "unverified_binding_status"),
                        (2, retired_desired, bad_flt_running, good_proof, "malformed_fleet_state"),
                    ):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls, _d=r_des, _f=r_flt, _p=r_prf):
                            _cnt["n"] += 1
                            if _cnt["n"] == _rc:
                                return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                            return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=retired_desired,
                            fleet_state=good_fleet,
                            retirement_proof=good_proof,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume call={r_call}")
                        self.assertIn(r_reason, res_rr["blocking_reasons"], f"resume call={r_call}")
                        self.assertTrue(temp.exists(), f"resume call={r_call}")

                    # Clean resume succeeds.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r10_telemetry_scope_fields_deployment_stage_and_execution_mode(self) -> None:
        from copy import deepcopy

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r10-scope"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        good_excluded = {
            "binding_id": bid,
            "status": "retired",
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
            "policy_envelope": {"stage": "paper", "deployment_stage": "paper", "execution_mode": "paper"},
        }
        retired_desired = {
            "bindings": [],
            "excluded": [good_excluded],
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
        }
        good_worker = {
            "binding_id": bid,
            "status": "stopped",
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
        }
        good_fleet = {
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
            "workers": [good_worker],
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "source": "runtime-manager",
            "verified_at": "2026-12-30T12:00:00Z",
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metadata": {"deployment_stage": "paper", "execution_mode": "paper"},
        }

        # Positive control with paper deployment_stage & execution_mode everywhere.
        ok = pfr.classify_outbox_binding_protection(
            target_name,
            desired_state=retired_desired,
            fleet_state=good_fleet,
            retirement_proof=good_proof,
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        bad_cases = (
            ("des_root_ds_canary", {**retired_desired, "deployment_stage": "canary"}, good_fleet, good_proof),
            ("des_root_em_live", {**retired_desired, "execution_mode": "live"}, good_fleet, good_proof),
            ("des_meta_em_live", {**retired_desired, "metadata": {"execution_mode": "live"}}, good_fleet, good_proof),
            (
                "excl_root_ds_live",
                {**retired_desired, "excluded": [{**good_excluded, "deployment_stage": "live"}]},
                good_fleet,
                good_proof,
            ),
            (
                "excl_root_em_live",
                {**retired_desired, "excluded": [{**good_excluded, "execution_mode": "live"}]},
                good_fleet,
                good_proof,
            ),
            (
                "excl_meta_ds_canary",
                {**retired_desired, "excluded": [{**good_excluded, "metadata": {"deployment_stage": "canary"}}]},
                good_fleet,
                good_proof,
            ),
            (
                "excl_pe_em_live",
                {**retired_desired, "excluded": [{**good_excluded, "policy_envelope": {"stage": "paper", "execution_mode": "live"}}]},
                good_fleet,
                good_proof,
            ),
            ("flt_root_ds_canary", retired_desired, {**good_fleet, "deployment_stage": "canary"}, good_proof),
            ("flt_meta_em_live", retired_desired, {**good_fleet, "metadata": {"execution_mode": "live"}}, good_proof),
            (
                "worker_root_em_live",
                retired_desired,
                {**good_fleet, "workers": [{**good_worker, "execution_mode": "live"}]},
                good_proof,
            ),
            (
                "worker_meta_ds_canary",
                retired_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"deployment_stage": "canary"}}]},
                good_proof,
            ),
            ("proof_empty_ds_canary", empty_desired, good_fleet, {**good_proof, "deployment_stage": "canary"}),
            ("proof_empty_meta_em_live", empty_desired, good_fleet, {**good_proof, "metadata": {"execution_mode": "live"}}),
            ("proof_ret_em_live", retired_desired, good_fleet, {**good_proof, "execution_mode": "live"}),
            ("proof_ret_meta_ds_canary", retired_desired, good_fleet, {**good_proof, "metadata": {"deployment_stage": "canary"}}),
        )
        for label, des, flt, prf in bad_cases:
            res = pfr.classify_outbox_binding_protection(
                target_name,
                desired_state=des,
                fleet_state=flt,
                retirement_proof=prf,
            )
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], "non_paper_scope", label)

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.deadbeef.tmp"

            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            clean_tmp_state = deepcopy(t_state)
            clean_tmp_state["pending"].append(
                {
                    "admission_no": clean_tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            clean_tmp_state["next_admission_no"] += 1
            clean_tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(clean_tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            # Temp-only payload with non-paper telemetry fields (retaining paper envelope) rejected.
            for label, patch in (
                ("ds_live", {"deployment_stage": "live"}),
                ("em_live", {"execution_mode": "live"}),
                ("both_live", {"deployment_stage": "live", "execution_mode": "live"}),
                ("meta_canary", {"metadata": {"deployment_stage": "canary", "execution_mode": "canary"}}),
            ):
                bad_tmp_state = deepcopy(clean_tmp_state)
                bad_tmp_state["pending"][1]["payload"].update(patch)
                bad_raw = json.dumps(bad_tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")
                target.write_bytes(orig_target)
                temp.write_bytes(bad_raw)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r10-payload-{label}.receipt.json"
                plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=retired_desired, fleet_state=good_fleet
                )
                self.assertFalse(plan["eligible_for_apply"], label)
                self.assertIn("non_paper_scope", plan["blocking_reasons"], label)
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn("non_paper_scope", res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), bad_raw, label)
                self.assertFalse(rp.exists(), label)

            # Applied-event checker returning non-paper scope on outer/event/metadata or not_found blocked.
            target.write_bytes(orig_target)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            ev2_id = ev2[0]["event_id"]
            for label, checker_result, expected_reason in (
                (
                    "outer_em_live",
                    {"status": "applied", "source": "applied_events_file", "execution_mode": "live", "event": {"event_id": ev2_id, "applied": True}},
                    "telemetry_event_identity_mismatch",
                ),
                (
                    "event_ds_canary",
                    {"status": "applied", "source": "applied_events_file", "event": {"event_id": ev2_id, "applied": True, "deployment_stage": "canary"}},
                    "telemetry_verification_error",
                ),
                (
                    "event_meta_em_live",
                    {"status": "applied", "source": "applied_events_file", "event": {"event_id": ev2_id, "applied": True, "metadata": {"execution_mode": "live"}}},
                    "telemetry_verification_error",
                ),
                (
                    "not_found_ds_live",
                    {"status": "not_found", "deployment_stage": "live"},
                    "telemetry_verification_error",
                ),
            ):
                rp = meta / f"r10-chk-{label}.receipt.json"
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    applied_event_checker=lambda _r, _res=checker_result: _res,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)
                self.assertFalse(rp.exists(), label)

            # Refresh calls 1, 2, 3 flipping to non-paper deployment_stage / execution_mode.
            bad_des_live = {**retired_desired, "excluded": [{**good_excluded, "execution_mode": "live"}]}
            bad_flt_canary = {**good_fleet, "workers": [{**good_worker, "deployment_stage": "canary"}]}
            bad_prf_live = {**good_proof, "execution_mode": "live"}
            for fail_call, f_des, f_flt, f_prf in (
                (1, bad_des_live, good_fleet, good_proof),
                (2, retired_desired, bad_flt_canary, good_proof),
                (3, retired_desired, good_fleet, bad_prf_live),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r10-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _d=f_des, _f=f_flt, _p=f_prf):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                    return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"fail_call={fail_call}")
                self.assertIn("non_paper_scope", res["blocking_reasons"], f"fail_call={fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"fail_call={fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"fail_call={fail_call}")
                    self.assertFalse(rp.exists(), f"fail_call={fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    # Resume initial + refresh calls 1 and 2 blocked, preserving pending_unlink receipt & temp.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=bad_des_live,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn("non_paper_scope", res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    for r_call, r_des, r_flt, r_prf in (
                        (1, retired_desired, bad_flt_canary, good_proof),
                        (2, retired_desired, good_fleet, bad_prf_live),
                    ):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls, _d=r_des, _f=r_flt, _p=r_prf):
                            _cnt["n"] += 1
                            if _cnt["n"] == _rc:
                                return {"desired_state": _d, "fleet_state": _f, "retirement_proof": _p}
                            return {"desired_state": retired_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=retired_desired,
                            fleet_state=good_fleet,
                            retirement_proof=good_proof,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume call={r_call}")
                        self.assertIn("non_paper_scope", res_rr["blocking_reasons"], f"resume call={r_call}")
                        self.assertTrue(temp.exists(), f"resume call={r_call}")
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Clean paper resume succeeds.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())

    def test_pr9532_r11_contradictory_protection_metadata(self) -> None:
        from copy import deepcopy
        import hashlib

        import paper_fleet_reconciler as pfr
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r11-meta"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        empty_desired = {"bindings": [], "excluded": []}
        good_excluded = {
            "binding_id": bid,
            "status": "retired",
            "deployment_mode": "paper",
            "metadata": {"binding_status": "retired", "is_paused": False, "partial": False},
            "policy_envelope": {"stage": "paper", "fleet_eligible": False, "exclusion_reason": "terminal_status"},
        }
        good_desired = {
            "bindings": [],
            "excluded": [good_excluded],
            "active_count": 0,
            "excluded_count": 1,
            "metadata": {"active_count": 0, "excluded_count": 1, "total_count": 1, "include_excluded": True, "partial": False},
        }
        good_worker = {
            "binding_id": bid,
            "status": "stopped",
            "metadata": {"stopped": True, "running": False, "is_paused": False, "partial": False},
        }
        good_fleet = {
            "reconciler": "paper_fleet_reconciler",
            "cycle_count": 2,
            "is_leader": True,
            "worker_count": 1,
            "running_count": 0,
            "workers": [good_worker],
            "metadata": {
                "reconciler": "paper_fleet_reconciler",
                "cycle_count": 2,
                "is_leader": True,
                "worker_count": 1,
                "running_count": 0,
                "stopped_count": 1,
                "partial": False,
            },
        }
        good_proof = {
            "binding_id": bid,
            "status": "retired",
            "source": "runtime-manager",
            "verified_at": "2026-12-30T12:00:00Z",
            "metadata": {"binding_status": "retired", "is_paused": False, "partial": False},
        }

        # Positive control with consistent metadata passes.
        ok = pfr.classify_outbox_binding_protection(
            target_name,
            desired_state=good_desired,
            fleet_state=good_fleet,
            retirement_proof=good_proof,
        )
        self.assertTrue(ok["eligible"])
        self.assertEqual(ok["status"], "verified_retired")

        # Unit rejection matrix for contradictory metadata across all protection objects.
        bad_cases = (
            (
                "excl_meta_binding_paused",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"binding_status": "paused", "is_paused": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_status_paused",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"status": "paused"}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_active_true",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"active": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_retired_false",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"retired": False}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_partial_true",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"partial": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_exclusion_draining",
                {**good_desired, "excluded": [{**good_excluded, "metadata": {"exclusion_reason": "draining"}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_meta_non_dict",
                {**good_desired, "excluded": [{**good_excluded, "metadata": "paused"}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_pe_is_paused",
                {**good_desired, "excluded": [{**good_excluded, "policy_envelope": {"is_paused": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_pe_status_active",
                {**good_desired, "excluded": [{**good_excluded, "policy_envelope": {"status": "active"}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "excl_pe_partial_true",
                {**good_desired, "excluded": [{**good_excluded, "policy_envelope": {"partial": True}}]},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "flt_meta_partial_and_wc",
                good_desired,
                {**good_fleet, "metadata": {"partial": True, "worker_count": 2}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_partial_only",
                good_desired,
                {**good_fleet, "metadata": {"partial": True}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_wc_mismatch",
                good_desired,
                {**good_fleet, "metadata": {"worker_count": 2}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_running_mismatch",
                good_desired,
                {**good_fleet, "metadata": {"running_count": 1}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_stopped_mismatch",
                good_desired,
                {**good_fleet, "metadata": {"stopped_count": 0}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_is_leader_false",
                good_desired,
                {**good_fleet, "metadata": {"is_leader": False}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_cycle_zero",
                good_desired,
                {**good_fleet, "metadata": {"cycle_count": 0}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_status_degraded",
                good_desired,
                {**good_fleet, "metadata": {"status": "degraded"}},
                None,
                "malformed_fleet_state",
            ),
            (
                "flt_meta_bad_reconciler",
                good_desired,
                {**good_fleet, "metadata": {"reconciler": "live_fleet_reconciler"}},
                None,
                "non_paper_scope",
            ),
            (
                "flt_meta_non_dict",
                good_desired,
                {**good_fleet, "metadata": ["partial"]},
                None,
                "malformed_fleet_state",
            ),
            (
                "des_meta_partial_true",
                {**good_desired, "metadata": {"partial": True}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_active_count_1",
                {**good_desired, "metadata": {"active_count": 1}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_excluded_count_0",
                {**good_desired, "metadata": {"excluded_count": 0}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_total_count_5",
                {**good_desired, "metadata": {"total_count": 5}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_include_excluded_false",
                {**good_desired, "metadata": {"include_excluded": False}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_is_paused_true",
                {**good_desired, "metadata": {"is_paused": True}},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "des_meta_non_dict",
                {**good_desired, "metadata": 1},
                good_fleet,
                None,
                "malformed_desired_state",
            ),
            (
                "worker_meta_running_true",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"running": True}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_worker_status_running",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"worker_status": "running"}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_is_paused_true",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"is_paused": True}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_stopped_false",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"stopped": False}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "worker_meta_partial_true",
                good_desired,
                {**good_fleet, "workers": [{**good_worker, "metadata": {"partial": True}}]},
                None,
                "malformed_fleet_state",
            ),
            (
                "proof_empty_meta_paused",
                empty_desired,
                good_fleet,
                {**good_proof, "metadata": {"binding_status": "paused", "is_paused": True}},
                "unverified_binding_status",
            ),
            (
                "proof_empty_meta_partial",
                empty_desired,
                good_fleet,
                {**good_proof, "metadata": {"partial": True}},
                "unverified_binding_status",
            ),
            (
                "proof_ret_meta_paused",
                good_desired,
                good_fleet,
                {**good_proof, "metadata": {"binding_status": "paused", "is_paused": True}},
                "contradictory_retirement_proof",
            ),
            (
                "proof_ret_meta_partial",
                good_desired,
                good_fleet,
                {**good_proof, "metadata": {"partial": True}},
                "contradictory_retirement_proof",
            ),
        )
        for label, des, flt, prf, expected_status in bad_cases:
            res = pfr.classify_outbox_binding_protection(
                target_name,
                desired_state=des,
                fleet_state=flt,
                retirement_proof=prf,
            )
            self.assertFalse(res["eligible"], label)
            self.assertEqual(res["status"], expected_status, label)

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as rd:
            root = Path(sd)
            meta = Path(rd)
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.r1100001.tmp"

            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            # _validate_reconciliation_receipt rejects contradictory binding_protection.metadata.
            sample_receipt = {
                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                "operator_authorization": "op-auth",
                "reconciled_at": "2026-12-30T12:00:00Z",
                "action": "merge_and_unlink",
                "temp_path": str(temp),
                "target_path": str(target),
                "age_seconds": 90_000,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "state_filename": pfr._binding_state_filename(bid),
                    "metadata": {"binding_status": "paused", "is_paused": True},
                },
                "temp_before": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest()},
                "target_before": {"bytes": len(orig_target), "sha256": hashlib.sha256(orig_target).hexdigest()},
                "target_after": {"bytes": len(orig_temp), "sha256": hashlib.sha256(orig_temp).hexdigest(), "pending_count": 2},
                "event_summary": {
                    "temp_pending_count": 2,
                    "target_pending_count": 1,
                    "already_in_target_count": 1,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 1,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [ev1[0]["event_id"]],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [ev2[0]["event_id"]],
                    "proof_refs": {},
                },
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
            }
            ok_rec, rec_err = pfr._validate_reconciliation_receipt(
                sample_receipt,
                temp_path=temp,
                target_path=target,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertFalse(ok_rec)
            self.assertIn("receipt.binding_protection.metadata", rec_err or "")

            # Initial plan + apply rejection preserves target/temp and creates no receipt.
            bad_des_paused = {
                **good_desired,
                "excluded": [{**good_excluded, "metadata": {"binding_status": "paused", "is_paused": True}}],
            }
            bad_flt_partial = {**good_fleet, "metadata": {"partial": True}}
            for label, des, flt, expected_reason in (
                ("init_excl_meta_paused", bad_des_paused, good_fleet, "malformed_desired_state"),
                ("init_flt_meta_partial", good_desired, bad_flt_partial, "malformed_fleet_state"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r11-{label}.receipt.json"
                plan = pfr.plan_paper_outbox_temp_reconciliation(
                    temp, target, now_ns=now_ns, desired_state=des, fleet_state=flt
                )
                self.assertFalse(plan["eligible_for_apply"], label)
                self.assertIn(expected_reason, plan["blocking_reasons"], label)
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=des,
                    fleet_state=flt,
                )
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target.read_bytes(), orig_target, label)
                self.assertEqual(temp.read_bytes(), orig_temp, label)
                self.assertFalse(rp.exists(), label)

            # Refresh calls 1, 2, and 3 introducing fleet_state.metadata.partial=True
            # and excluded[0].metadata.is_paused=True.
            for fail_call, f_des, f_flt, expected_reason in (
                (1, good_desired, bad_flt_partial, "malformed_fleet_state"),
                (2, good_desired, bad_flt_partial, "malformed_fleet_state"),
                (3, good_desired, bad_flt_partial, "malformed_fleet_state"),
                (1, bad_des_paused, good_fleet, "malformed_desired_state"),
                (2, bad_des_paused, good_fleet, "malformed_desired_state"),
                (3, bad_des_paused, good_fleet, "malformed_desired_state"),
            ):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"ref-{fail_call}-{expected_reason}" / f"r11-ref-{fail_call}-{expected_reason}.receipt.json"
                rp.parent.mkdir(parents=True, exist_ok=True)
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls, _d=f_des, _f=f_flt):
                    _c["n"] += 1
                    if _c["n"] == _fc:
                        return {"desired_state": _d, "fleet_state": _f, "retirement_proof": good_proof}
                    return {"desired_state": good_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=good_desired,
                    fleet_state=good_fleet,
                    retirement_proof=good_proof,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"{fail_call}/{expected_reason}")
                self.assertIn(expected_reason, res["blocking_reasons"], f"{fail_call}/{expected_reason}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"{fail_call}/{expected_reason}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"{fail_call}/{expected_reason}")
                    self.assertFalse(rp.exists(), f"{fail_call}/{expected_reason}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Resume initial + refresh calls 1 and 2 blocked, preserving pending_unlink & temp.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=f_des,
                        fleet_state=f_flt,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn(expected_reason, res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    for r_call in (1, 2):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls, _d=f_des, _f=f_flt):
                            _cnt["n"] += 1
                            if _cnt["n"] == _rc:
                                return {"desired_state": _d, "fleet_state": _f, "retirement_proof": good_proof}
                            return {"desired_state": good_desired, "fleet_state": good_fleet, "retirement_proof": good_proof}

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=good_desired,
                            fleet_state=good_fleet,
                            retirement_proof=good_proof,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume {r_call}/{expected_reason}")
                        self.assertIn(expected_reason, res_rr["blocking_reasons"], f"resume {r_call}/{expected_reason}")
                        self.assertTrue(temp.exists())
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Clean resume succeeds.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=good_fleet,
                        retirement_proof=good_proof,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

    def test_pr9532_r12_monitoring_sessions_protection(self) -> None:
        from copy import deepcopy
        from datetime import datetime, timezone

        import paper_fleet_reconciler as pfr
        from paper_fleet_reconciler import PaperFleetReconciler
        from services.execution.lean_runtime.paper_runtime import LifecycleTelemetryOutbox

        bid = "rb-pr9532-r12-ms"
        other_bid = "rb-pr9532-r12-other"
        target_name = f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
        now_rfc3339 = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        good_desired = {
            "bindings": [],
            "excluded": [{"binding_id": bid, "status": "retired", "deployment_mode": "paper"}],
        }

        def _make_recon(store_path: Path, *, summary_binding_id: Optional[str] = None, summary_runtime_id: Optional[str] = None):
            class _R(PaperFleetReconciler):
                def _fetch_fleet_state(self):
                    return ([], set())

                def _fetch_runtime_summaries(self):
                    if summary_runtime_id is None:
                        return {}
                    return {
                        summary_runtime_id: {
                            "runtime_id": summary_runtime_id,
                            "runtime_binding_id": summary_binding_id or bid,
                            "last_heartbeat_at": now_rfc3339,
                            "state": "active",
                        }
                    }

            return _R(
                worker_base_port=9970,
                poll_interval_seconds=999,
                monitoring_session_store_path=str(store_path),
                monitoring_heartbeat_stale_after_seconds=300,
                drain_timeout_seconds=1,
                leader_store=_unit_leader_store(),
            )

        with tempfile.TemporaryDirectory() as sd, tempfile.TemporaryDirectory() as md:
            root = Path(sd)
            meta = Path(md)
            active_store = meta / "active_sessions.json"
            active_store.write_text(
                json.dumps(
                    {
                        "monitoring_sessions": [
                            {
                                "session_id": f"prmon-{bid}-live",
                                "id": f"prmon-{bid}-live",
                                "session_type": "paper_runtime_monitoring",
                                "binding_id": bid,
                                "runtime_binding_id": bid,
                                "runtime_id": "rt-r12-live",
                                "deployment_stage": "paper",
                                "status": "running",
                                "started_at": now_rfc3339,
                                "ended_at": None,
                                "last_heartbeat_at": now_rfc3339,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            recon_active = _make_recon(
                active_store,
                summary_binding_id=bid,
                summary_runtime_id="rt-r12-live",
            )
            active_snap_full = recon_active.reconcile_once()
            active_snap_active_only = recon_active.snapshot(include_ended_monitoring_sessions=False)
            self.assertEqual(active_snap_full["cycle_count"], 1)
            self.assertTrue(active_snap_full["is_leader"])
            self.assertEqual(active_snap_full["workers"], [])
            self.assertEqual(active_snap_full["active_monitoring_session_count"], 1)

            # End the session through real PaperFleetReconciler._end_monitoring_session for control.
            recon_active._end_monitoring_session(
                f"prmon-{bid}-live",
                reason="stale_heartbeat",
                staleness={
                    "status": "stale",
                    "reason": "stale_heartbeat",
                    "last_known_at": now_rfc3339,
                    "age_seconds": 600,
                    "threshold_seconds": 300,
                },
                error="simulated ended session last_error",
            )
            ended_snap_full = recon_active.snapshot(include_ended_monitoring_sessions=True)
            ended_snap_active_only = recon_active.snapshot(include_ended_monitoring_sessions=False)
            self.assertEqual(ended_snap_full["active_monitoring_session_count"], 0)
            self.assertEqual(ended_snap_full["ended_monitoring_session_count"], 1)
            self.assertEqual(ended_snap_active_only["monitoring_sessions"], [])
            self.assertEqual(ended_snap_active_only["ended_monitoring_session_count"], 1)

            # Unrelated binding active session control.
            other_store = meta / "other_sessions.json"
            other_store.write_text(
                json.dumps(
                    {
                        "monitoring_sessions": [
                            {
                                "session_id": f"prmon-{other_bid}-live",
                                "id": f"prmon-{other_bid}-live",
                                "session_type": "paper_runtime_monitoring",
                                "binding_id": other_bid,
                                "runtime_binding_id": other_bid,
                                "runtime_id": "rt-r12-other",
                                "deployment_stage": "paper",
                                "status": "running",
                                "started_at": now_rfc3339,
                                "ended_at": None,
                                "last_heartbeat_at": now_rfc3339,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            recon_other = _make_recon(
                other_store,
                summary_binding_id=other_bid,
                summary_runtime_id="rt-r12-other",
            )
            unrelated_active_snap = recon_other.reconcile_once()
            self.assertEqual(unrelated_active_snap["active_monitoring_session_count"], 1)

            # Active same-binding session fails closed (both snapshot modes).
            for label, snap in (
                ("active_full", active_snap_full),
                ("active_only", active_snap_active_only),
            ):
                chk = pfr.classify_outbox_binding_protection(
                    target_name,
                    desired_state=good_desired,
                    fleet_state=snap,
                )
                self.assertFalse(chk["eligible"], label)
                self.assertEqual(chk["status"], "protected_active_monitoring_session", label)
                self.assertEqual(chk["binding_id"], bid, label)

            # Ended same-binding session and unrelated active session pass.
            for label, snap in (
                ("ended_full", ended_snap_full),
                ("ended_active_only", ended_snap_active_only),
                ("unrelated_active", unrelated_active_snap),
            ):
                chk = pfr.classify_outbox_binding_protection(
                    target_name,
                    desired_state=good_desired,
                    fleet_state=snap,
                )
                self.assertTrue(chk["eligible"], f"{label}: {chk}")
                self.assertEqual(chk["status"], "verified_retired", label)

            # Malformed / contradictory monitoring session matrix.
            base_clean = deepcopy(ended_snap_full)
            bad_matrix = (
                (
                    "monitoring_last_error",
                    {**base_clean, "monitoring_last_error": "load failed"},
                    "malformed_fleet_state",
                ),
                (
                    "active_count_mismatch",
                    {**base_clean, "active_monitoring_session_count": 1},
                    "malformed_fleet_state",
                ),
                (
                    "omitted_sessions_nonzero_active",
                    {"workers": [], "active_monitoring_session_count": 1},
                    "malformed_fleet_state",
                ),
                (
                    "non_list_sessions",
                    {**base_clean, "monitoring_sessions": {}},
                    "malformed_fleet_state",
                ),
                (
                    "contradictory_active_false_running",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-contra",
                                "binding_id": bid,
                                "status": "running",
                                "active": False,
                                "ended_at": None,
                            }
                        ],
                    },
                    "malformed_fleet_state",
                ),
                (
                    "non_paper_scope_ended_session",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-live-scope",
                                "binding_id": bid,
                                "status": "ended",
                                "active": False,
                                "ended_at": now_rfc3339,
                                "deployment_stage": "live",
                            }
                        ],
                    },
                    "non_paper_scope",
                ),
                (
                    "runtime_binding_id_only_active",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-rbid-only",
                                "runtime_binding_id": bid,
                                "status": "running",
                                "ended_at": None,
                            }
                        ],
                    },
                    "protected_active_monitoring_session",
                ),
                (
                    "active_true_overrides_ended_status",
                    {
                        "workers": [],
                        "monitoring_sessions": [
                            {
                                "session_id": "s-active-override",
                                "binding_id": bid,
                                "status": "ended",
                                "active": True,
                                "ended_at": now_rfc3339,
                            }
                        ],
                    },
                    "protected_active_monitoring_session",
                ),
            )
            for label, flt, expected_status in bad_matrix:
                res = pfr.classify_outbox_binding_protection(
                    target_name,
                    desired_state=good_desired,
                    fleet_state=flt,
                )
                self.assertFalse(res["eligible"], label)
                self.assertEqual(res["status"], expected_status, label)

            # Plan, apply, refresh 1/2/3, and pending_unlink resume checks.
            now_ns = 1_800_000_000 * 10**9
            old_ns = now_ns - 90_000 * 10**9
            target = root / target_name
            temp = root / f"{target_name}.r1200001.tmp"
            ev1 = self._make_event_record(note="base")
            LifecycleTelemetryOutbox(target).admit(payload=ev1[0], journey_id=ev1[1], checkpoint=ev1[2])
            t_state = json.loads(target.read_text(encoding="utf-8"))
            ev2 = self._make_event_record(note="ev2", prior=t_state["pending"][0])
            tmp_state = deepcopy(t_state)
            tmp_state["pending"].append(
                {
                    "admission_no": tmp_state["next_admission_no"],
                    "journey_id": ev2[1],
                    "event_id": ev2[0]["event_id"],
                    "sequence_no": ev2[2]["sequence_no"],
                    "payload": ev2[0],
                }
            )
            tmp_state["next_admission_no"] += 1
            tmp_state["chains"][ev2[1]] = ev2[2]
            orig_target = target.read_bytes()
            orig_temp = json.dumps(tmp_state, sort_keys=True, allow_nan=False).encode("utf-8")

            target.write_bytes(orig_target)
            temp.write_bytes(orig_temp)
            os.utime(temp, ns=(old_ns, old_ns))
            init_rp = meta / "r12-init.receipt.json"
            init_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp, target, now_ns=now_ns, desired_state=good_desired, fleet_state=active_snap_full
            )
            self.assertFalse(init_plan["eligible_for_apply"])
            self.assertIn("protected_active_monitoring_session", init_plan["blocking_reasons"])
            init_apply = pfr.apply_paper_outbox_temp_reconciliation(
                temp,
                target,
                receipt_path=init_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=good_desired,
                fleet_state=active_snap_full,
            )
            self.assertEqual(init_apply["status"], "blocked")
            self.assertIn("protected_active_monitoring_session", init_apply["blocking_reasons"])
            self.assertEqual(target.read_bytes(), orig_target)
            self.assertEqual(temp.read_bytes(), orig_temp)
            self.assertFalse(init_rp.exists())

            for fail_call in (1, 2, 3):
                target.write_bytes(orig_target)
                temp.write_bytes(orig_temp)
                os.utime(temp, ns=(old_ns, old_ns))
                rp = meta / f"r12-ref-{fail_call}.receipt.json"
                calls = {"n": 0}

                def _prov(_fc: int = fail_call, _c: Dict[str, int] = calls):
                    _c["n"] += 1
                    return {
                        "desired_state": good_desired,
                        "fleet_state": active_snap_full if _c["n"] == _fc else ended_snap_full,
                        "retirement_proof": None,
                    }

                res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp,
                    target,
                    receipt_path=rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=good_desired,
                    fleet_state=ended_snap_full,
                    protection_state_provider=_prov,
                )
                self.assertEqual(res["status"], "blocked", f"refresh {fail_call}")
                self.assertIn("protected_active_monitoring_session", res["blocking_reasons"], f"refresh {fail_call}")
                self.assertEqual(temp.read_bytes(), orig_temp, f"refresh {fail_call}")
                if fail_call in (1, 2):
                    self.assertEqual(target.read_bytes(), orig_target, f"refresh {fail_call}")
                    self.assertFalse(rp.exists(), f"refresh {fail_call}")
                else:
                    self.assertEqual(res.get("unlink_status"), "pending_unlink")
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Resume initial + refresh 1 and 2 blocked while active session exists.
                    res_ri = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=active_snap_full,
                    )
                    self.assertEqual(res_ri["status"], "blocked")
                    self.assertIn("protected_active_monitoring_session", res_ri["blocking_reasons"])
                    self.assertTrue(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    for r_call in (1, 2):
                        rcalls = {"n": 0}

                        def _rprov(_rc: int = r_call, _cnt: Dict[str, int] = rcalls):
                            _cnt["n"] += 1
                            return {
                                "desired_state": good_desired,
                                "fleet_state": active_snap_full if _cnt["n"] == _rc else ended_snap_full,
                                "retirement_proof": None,
                            }

                        res_rr = pfr.apply_paper_outbox_temp_reconciliation(
                            temp,
                            target,
                            receipt_path=rp,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=good_desired,
                            fleet_state=ended_snap_full,
                            protection_state_provider=_rprov,
                        )
                        self.assertEqual(res_rr["status"], "blocked", f"resume {r_call}")
                        self.assertIn("protected_active_monitoring_session", res_rr["blocking_reasons"], f"resume {r_call}")
                        self.assertTrue(temp.exists())
                        self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

                    # Clean resume succeeds once session is ended.
                    res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                        temp,
                        target,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=good_desired,
                        fleet_state=ended_snap_full,
                    )
                    self.assertEqual(res_ok["status"], "reconciled")
                    self.assertFalse(temp.exists())
                    self.assertEqual(json.loads(rp.read_text(encoding="utf-8"))["unlink_status"], "unlinked")

    def test_pr9532_r14_under_lock_archive_revalidation_and_canonical_paths(self) -> None:
        from copy import deepcopy
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_sibling(target: Path, base_state: Dict[str, Any], suffix: str, note: str) -> Path:
            ev = self._make_event_record(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            path = target.parent / f"{target.name}.{suffix}.tmp"
            path.write_bytes(json.dumps(st, sort_keys=True, allow_nan=False).encode("utf-8"))
            os.utime(path, ns=(old_ns, old_ns))
            return path

        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as rd:
            root = Path(d)
            archive = Path(rd) / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            bid_a = "retired-r14-a"
            bid_c = "retired-r14-c"
            target_a = root / f"{pfr._binding_state_filename(bid_a)}.lifecycle-outbox.json"
            temp_a = root / f"{target_a.name}.a1111111.tmp"
            ev1 = self._make_event_record(note="r14-ev1")
            target_state_a = self._seed_outbox(target_a, [ev1])
            ev2 = self._make_event_record(note="r14-ev2", prior=target_state_a["pending"][0])
            # Target already holds both ev1 and ev2 so Process A uses unlink_only_all_accounted (target stat unchanged).
            two_event_state = self._seed_outbox(target_a, [ev1, ev2])
            self._seed_outbox(temp_a, [ev1, ev2])
            os.utime(temp_a, ns=(old_ns, old_ns))
            temp_b = _make_sibling(target_a, two_event_state, "b2222222", "r14-ev3")

            target_c = root / f"{pfr._binding_state_filename(bid_c)}.lifecycle-outbox.json"
            temp_c = root / f"{target_c.name}.c3333333.tmp"
            ev_c = self._make_event_record(note="r14-c")
            self._seed_outbox(target_c, [ev_c])
            self._seed_outbox(temp_c, [ev_c])
            os.utime(temp_c, ns=(old_ns, old_ns))

            desired_a = {"bindings": [], "excluded": [_make_binding(bid_a, status="retired")]}
            desired_c = {"bindings": [], "excluded": [_make_binding(bid_c, status="retired")]}
            fleet = {"workers": []}
            manual_a = archive / "manual.json"
            other_rp = archive / "other.json"
            manual_c = archive / "unrelated-c.json"
            orig_target_a = target_a.read_bytes()

            class _Interrupt(RuntimeError):
                pass

            def _boom() -> None:
                raise _Interrupt("simulated unlink interrupt")

            # Sibling B pauses at _before_lock_hook; Process A runs (unlink_only_identical) and leaves pending_unlink.
            def _run_a_in_hook() -> None:
                if not manual_a.exists():
                    with self.assertRaises(_Interrupt):
                        pfr.apply_paper_outbox_temp_reconciliation(
                            temp_a,
                            target_a,
                            receipt_path=manual_a,
                            operator_authorization="op-auth",
                            now_ns=now_ns,
                            desired_state=desired_a,
                            fleet_state=fleet,
                            _before_unlink_hook=_boom,
                        )

            # Subcase 1: sibling B fails closed under lock even though target_a stat never changed.
            res_b = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=other_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired_a,
                fleet_state=fleet,
                _before_lock_hook=_run_a_in_hook,
            )
            self.assertEqual(res_b["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertTrue(temp_b.exists())
            self.assertFalse(other_rp.exists())
            self.assertEqual(target_a.read_bytes(), orig_target_a)

            # Subcase 2: same-temp B fails closed under lock; no second receipt is created.
            res_same = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=other_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired_a,
                fleet_state=fleet,
                _before_lock_hook=lambda: None,
            )
            self.assertEqual(res_same["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", res_same["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertFalse(other_rp.exists())

            # Subcase 3: unrelated pending receipt for target C does NOT block exact resume of A.
            with self.assertRaises(_Interrupt):
                pfr.apply_paper_outbox_temp_reconciliation(
                    temp_c,
                    target_c,
                    receipt_path=manual_c,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired_c,
                    fleet_state=fleet,
                    _before_unlink_hook=_boom,
                )
            res_a_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=manual_a,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired_a,
                fleet_state=fleet,
            )
            self.assertEqual(res_a_ok["status"], "reconciled")
            self.assertTrue(res_a_ok.get("resumed_from_pending_unlink"))
            self.assertFalse(temp_a.exists())
            self.assertTrue(temp_c.exists())

            # Subcase 4: direct apply with relative paths persists canonical absolute paths,
            # and _validate_reconciliation_receipt rejects relative paths.
            old_cwd = os.getcwd()
            try:
                rel_parent = Path(d)
                os.chdir(rel_parent)
                bid_rel = "retired-r14-rel"
                target_rel = rel_parent / f"{pfr._binding_state_filename(bid_rel)}.lifecycle-outbox.json"
                temp_rel = rel_parent / f"{target_rel.name}.d4444444.tmp"
                ev_r = self._make_event_record(note="r14-rel")
                self._seed_outbox(target_rel, [ev_r])
                self._seed_outbox(temp_rel, [ev_r])
                os.utime(temp_rel, ns=(old_ns, old_ns))
                rel_receipt = archive / "rel-direct.json"
                res_rel = pfr.apply_paper_outbox_temp_reconciliation(
                    Path(temp_rel.name),
                    Path(target_rel.name),
                    receipt_path=rel_receipt,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state={"bindings": [], "excluded": [_make_binding(bid_rel, status="retired")]},
                    fleet_state=fleet,
                )
                self.assertEqual(res_rel["status"], "reconciled")
                saved = json.loads(rel_receipt.read_text(encoding="utf-8"))
                self.assertTrue(Path(saved["temp_path"]).is_absolute())
                self.assertTrue(Path(saved["target_path"]).is_absolute())
                self.assertEqual(saved["temp_path"], str(pfr._canonicalize_leaf_path(temp_rel)))
                self.assertEqual(saved["target_path"], str(pfr._canonicalize_leaf_path(target_rel)))

                tampered = deepcopy(saved)
                tampered["temp_path"] = temp_rel.name
                tampered["target_path"] = target_rel.name
                ok_val, val_err = pfr._validate_reconciliation_receipt(
                    tampered,
                    temp_path=temp_rel,
                    target_path=target_rel,
                    allowed_unlink_statuses={"unlinked"},
                )
                self.assertFalse(ok_val)
                self.assertIn("absolute", val_err or "")
            finally:
                os.chdir(old_cwd)

    def test_pr9532_r15_direct_service_post_archive_paths_and_missing_temp_finalize(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        import fcntl
        from services.foundation.reliable_delivery import atomic_write_guard
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _append_ev(base_state: Dict[str, Any], note: str) -> Dict[str, Any]:
            ev = self._make_event_record(note=note, prior=base_state["pending"][-1])
            st = deepcopy(base_state)
            st["pending"].append(
                {
                    "admission_no": st["next_admission_no"],
                    "journey_id": ev[1],
                    "event_id": ev[0]["event_id"],
                    "sequence_no": ev[2]["sequence_no"],
                    "payload": ev[0],
                }
            )
            st["next_admission_no"] += 1
            st["chains"][ev[1]] = ev[2]
            return st

        with tempfile.TemporaryDirectory() as base_d, tempfile.TemporaryDirectory() as meta_d:
            base = Path(base_d)
            meta = Path(meta_d)
            a_state = base / "a" / "state"
            b_state = base / "b" / "state"
            a_arch = base / "a" / "archive"
            b_arch = base / "b" / "archive"
            b_nested = base / "b" / "nested"
            for d in (a_state, b_state, a_arch, b_arch, b_nested):
                d.mkdir(parents=True, exist_ok=True)
            link = base / "a" / "link"
            os.symlink(str(b_nested), str(link))

            bid = "retired-r15-direct"
            target_a = a_state / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp_a = a_state / f"{target_a.name}.11111111.tmp"
            target_b = b_state / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp_b = b_state / f"{target_b.name}.11111111.tmp"
            ev1 = self._make_event_record(note="r15-d1")
            st1 = self._seed_outbox(target_a, [ev1])
            ev2 = self._make_event_record(note="r15-d2", prior=st1["pending"][0])
            st2 = self._seed_outbox(temp_a, [ev1, ev2])
            self._seed_outbox(target_b, [ev1])
            self._seed_outbox(temp_b, [ev1, ev2])
            os.utime(temp_a, ns=(old_ns, old_ns))
            os.utime(temp_b, ns=(old_ns, old_ns))
            raw_temp_a = temp_a.read_bytes()
            raw_target_a = target_a.read_bytes()
            desired = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet = {"workers": []}

            # 1. Raw trailing dot rejected directly before I/O.
            res_dot = pfr.apply_paper_outbox_temp_reconciliation(
                f"{temp_b}/.",
                target_b,
                receipt_path=b_arch / "dot.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_dot["status"], "blocked")
            self.assertIn("invalid_temp_path", res_dot["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertFalse((b_arch / "dot.json").exists())

            # 2. Post-archive lock change during final pre-unlink scan blocks unlink and preserves temp.
            z_b = b_arch / "z.json"
            z_b.write_text("{}", encoding="utf-8")
            manual_b = b_arch / "manual.json"
            lock_b = target_b.with_name(f"{target_b.name}.lock")
            lock_injected = {"done": False}
            real_inspect = pfr._inspect_receipt

            def _inject_lock_on_z(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if not lock_injected["done"] and Path(path).name == "z.json" and manual_b.exists():
                    lock_injected["done"] = True
                    lock_b.write_text("", encoding="utf-8")
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_inject_lock_on_z):
                res_lock = pfr.apply_paper_outbox_temp_reconciliation(
                    f"{link}/../state/{temp_b.name}",
                    f"{link}/../state/{target_b.name}",
                    receipt_path=f"{link}/../archive/manual.json",
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertTrue(lock_injected["done"])
            self.assertEqual(res_lock["status"], "blocked")
            self.assertIn("target_lock_changed", res_lock["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertTrue(manual_b.exists())
            self.assertTrue(temp_a.exists())
            self.assertEqual(temp_a.read_bytes(), raw_temp_a)
            self.assertEqual(target_a.read_bytes(), raw_target_a)
            self.assertFalse((a_arch / "manual.json").exists())
            lock_b.unlink()

            # 3. Complete resumed unlink with failing _finalize_receipt_conditional -> missing temp + pending_unlink.
            with patch.object(
                pfr,
                "_finalize_receipt_conditional",
                return_value=(False, "receipt_finalize_failed", "simulated crash"),
            ):
                res_fin_fail = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_fin_fail["status"], "blocked")
            self.assertFalse(temp_b.exists())
            self.assertEqual(json.loads(manual_b.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")
            two_ev_target_raw = target_b.read_bytes()

            # 4. Missing-temp pending finalize blocked by target guard, target .lock, and pre_replace_check target drift.
            with atomic_write_guard(target_b, blocking=True) as held:
                self.assertTrue(held)
                res_guard = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_guard["status"], "blocked")
            self.assertIn("directory_lock_contended", res_guard["blocking_reasons"])

            lfd = os.open(lock_b, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                res_tlock = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)
            lock_b.unlink()
            self.assertEqual(res_tlock["status"], "blocked")
            self.assertIn("target_lock_contended", res_tlock["blocking_reasons"])

            st3 = _append_ev(st2, "r15-d3")
            st3_raw = json.dumps(st3, sort_keys=True, allow_nan=False).encode("utf-8")
            real_finalize = pfr._finalize_receipt_conditional

            def _mutate_before_pre_replace(rp, upd, sig, sha, *, pre_replace_check=None, archive_lock_held=False):
                def _wrapped_check():
                    swap = target_b.parent / f".swap.{target_b.name}"
                    swap.write_bytes(st3_raw)
                    os.replace(swap, target_b)
                    return pre_replace_check() if pre_replace_check is not None else (True, None, None)

                return real_finalize(
                    rp,
                    upd,
                    sig,
                    sha,
                    pre_replace_check=_wrapped_check,
                    archive_lock_held=archive_lock_held,
                )

            with patch.object(pfr, "_finalize_receipt_conditional", side_effect=_mutate_before_pre_replace):
                res_drift = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_b,
                    target_b,
                    receipt_path=manual_b,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_drift["status"], "blocked")
            self.assertIn("idempotent_target_mismatch", res_drift["blocking_reasons"])
            self.assertEqual(target_b.read_bytes(), st3_raw)
            self.assertEqual(json.loads(manual_b.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # Restore target_b and confirm missing-temp pending finalize succeeds cleanly.
            swap = target_b.parent / f".swap.{target_b.name}"
            swap.write_bytes(two_ev_target_raw)
            os.replace(swap, target_b)
            res_ok = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_b,
                receipt_path=manual_b,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_ok["status"], "already_reconciled")
            self.assertEqual(json.loads(manual_b.read_text(encoding="utf-8"))["unlink_status"], "unlinked")
            # Confirm a/state stayed untouched throughout.
            self.assertTrue(temp_a.exists())
            self.assertEqual(temp_a.read_bytes(), raw_temp_a)
            self.assertEqual(target_a.read_bytes(), raw_target_a)

    def test_pr9532_r16_direct_service_symlink_traversal_and_receipt_discoverability(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        with tempfile.TemporaryDirectory() as base_d, tempfile.TemporaryDirectory() as other_d:
            base = Path(base_d)
            other_root = Path(other_d)
            state = base / "state"
            archive = base / "archive"
            state.mkdir(parents=True, exist_ok=True)
            archive.mkdir(parents=True, exist_ok=True)
            old_state = base / "old_state"
            os.symlink("missing/../state", str(old_state))
            old_arch = base / "old_arch"
            os.symlink("missing/../archive", str(old_arch))

            bid_a = "retired-r16-a"
            bid_c = "retired-r16-c"
            target_a = state / f"{pfr._binding_state_filename(bid_a)}.lifecycle-outbox.json"
            temp_a = state / f"{target_a.name}.11111111.tmp"
            temp_b = state / f"{target_a.name}.22222222.tmp"
            target_c = state / f"{pfr._binding_state_filename(bid_c)}.lifecycle-outbox.json"
            temp_c = state / f"{target_c.name}.33333333.tmp"
            ev1 = self._make_event_record(note="r16-1")
            st1 = self._seed_outbox(target_a, [ev1])
            ev2 = self._make_event_record(note="r16-2", prior=st1["pending"][0])
            st2 = self._seed_outbox(temp_a, [ev1, ev2])
            ev3 = self._make_event_record(note="r16-3", prior=st2["pending"][1])
            self._seed_outbox(temp_b, [ev1, ev2, ev3])
            evc = self._make_event_record(note="r16-c1")
            self._seed_outbox(target_c, [evc])
            self._seed_outbox(temp_c, [evc])
            for tp in (temp_a, temp_b, temp_c):
                os.utime(tp, ns=(old_ns, old_ns))
            desired = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="retired"),
                    _make_binding(bid_c, status="retired"),
                ],
            }
            fleet = {"workers": []}

            # 1. Direct plan/apply reject broken symlink.. traversals and non-.json receipt.
            plan_bad = pfr.plan_paper_outbox_temp_reconciliation(
                f"{old_state}/{temp_a.name}",
                target_a,
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertFalse(plan_bad["eligible_for_apply"])
            self.assertIn("invalid_temp_path", plan_bad["blocking_reasons"])

            for bad_kwargs, expected_reason in (
                ({"temp_path": f"{old_state}/{temp_a.name}", "target_path": target_a, "receipt_path": archive / "a.json"}, "invalid_temp_path"),
                ({"temp_path": temp_a, "target_path": f"{old_state}/{target_a.name}", "receipt_path": archive / "a.json"}, "invalid_target_path"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": f"{old_arch}/a.json"}, "invalid_receipt_path"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": archive / "new_sub" / ".." / "other" / "a.json"}, "invalid_receipt_path"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": archive / "receipt.audit"}, "invalid_receipt_filename"),
                ({"temp_path": temp_a, "target_path": target_a, "receipt_path": state / "new_sub" / "a.json"}, "receipt_path_inside_state_root"),
            ):
                res = pfr.apply_paper_outbox_temp_reconciliation(
                    bad_kwargs["temp_path"],
                    bad_kwargs["target_path"],
                    receipt_path=bad_kwargs["receipt_path"],
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
                self.assertEqual(res["status"], "blocked", expected_reason)
                self.assertIn(expected_reason, res["blocking_reasons"], bad_kwargs)
                self.assertTrue(temp_a.exists())
                self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 1)
                self.assertEqual(list(archive.iterdir()), [])

            # 2. Interrupt unlink(A) leaving archive/receipt.json; archive_excluded_paths cannot hide it.
            pending_rp = archive / "receipt.json"
            with patch.object(pfr.os, "unlink", side_effect=OSError("simulated crash")):
                res_int = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=pending_rp,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=desired,
                    fleet_state=fleet,
                )
            self.assertEqual(res_int["status"], "blocked")
            self.assertTrue(pending_rp.exists())
            res_b_excl = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
                archive_excluded_paths={pending_rp},
            )
            self.assertEqual(res_b_excl["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b_excl["blocking_reasons"])
            self.assertTrue(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 2)

            # 3. Malformed /. receipt and contradictory target_path block B while allowing C and exact resume of A.
            bad_dot_rp = archive / "bad-dot.json"
            bad_dot_rp.write_text(
                json.dumps(
                    {
                        "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "temp_path": f"{temp_a}/.",
                        "target_path": f"{target_a}/.",
                        "unlink_status": "pending_unlink",
                    }
                ),
                encoding="utf-8",
            )
            res_b_dot = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b-dot.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_b_dot["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b_dot["blocking_reasons"])

            # Genuine new receipt subdir works for unrelated target C.
            new_c_rp = archive / "new_sub" / "c.json"
            res_c = pfr.apply_paper_outbox_temp_reconciliation(
                temp_c,
                target_c,
                receipt_path=new_c_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_c["status"], "reconciled")
            self.assertTrue(new_c_rp.is_file())
            self.assertFalse(temp_c.exists())
            bad_dot_rp.unlink()

            # Contradictory receipt pointing temp_a -> foreign target still blocks B.
            bad_conf = archive / "contradictory.json"
            bad_conf.write_text(
                json.dumps(
                    {
                        "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                        "temp_path": str(temp_a),
                        "target_path": str(other_root / "foreign.lifecycle-outbox.json"),
                        "unlink_status": "pending_unlink",
                    }
                ),
                encoding="utf-8",
            )
            res_b_conf = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b-conf.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_b_conf["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b_conf["blocking_reasons"])
            bad_conf.unlink()

            # Exact resume of A succeeds, then B succeeds (2 -> 3 events).
            res_a = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=pending_rp,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_a["status"], "reconciled")
            self.assertFalse(temp_a.exists())

            res_b = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_a,
                receipt_path=archive / "b-ok.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=desired,
                fleet_state=fleet,
            )
            self.assertEqual(res_b["status"], "reconciled")
            self.assertFalse(temp_b.exists())
            self.assertEqual(len(json.loads(target_a.read_text(encoding="utf-8"))["pending"]), 3)

    def test_pr9532_r17_direct_service_post_archive_protection_and_det_receipt_validation(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(root: Path, bid: str) -> tuple[Path, Path, bytes, bytes]:
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes())

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as arch_d:
            root = Path(state_d)
            archive = Path(arch_d)
            bid_a = "retired-r17-svc-a"
            bid_b = "retired-r17-svc-b"
            bid_c = "retired-r17-svc-c"
            temp_a, target_a, orig_target_a, orig_temp_a = _make_pair(root, bid_a)
            temp_b, target_b, orig_target_b, _orig_temp_b = _make_pair(root, bid_b)
            temp_c, target_c, _orig_target_c, _orig_temp_c = _make_pair(root, bid_c)

            retired_desired = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="retired"),
                    _make_binding(bid_b, status="retired"),
                    _make_binding(bid_c, status="retired"),
                ],
            }
            paused_desired_a = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="paused"),
                    _make_binding(bid_b, status="retired"),
                    _make_binding(bid_c, status="retired"),
                ],
            }
            fleet_empty = {"workers": []}
            tenant_drift_desired_a = deepcopy(retired_desired)
            tenant_drift_desired_a["excluded"][0]["tenant_id"] = "other-tenant"

            # 1. Pre-replace protection flip and tenant drift during z.json archive scan block before os.replace.
            for label, flipped_desired, expected_reason in (
                ("prereplace_paused", paused_desired_a, "protected_paused_binding"),
                ("prereplace_tenant_drift", tenant_drift_desired_a, "event_tenant_mismatch"),
            ):
                target_a.write_bytes(orig_target_a)
                temp_a.write_bytes(orig_temp_a)
                os.utime(temp_a, ns=(old_ns, old_ns))
                sub_arch = archive / label
                sub_arch.mkdir(parents=True, exist_ok=True)
                (sub_arch / "z.json").write_text("{}", encoding="utf-8")
                rp = sub_arch / "manual.json"
                state = {"flipped": False}
                real_inspect = pfr._inspect_receipt

                def _wrap_pre(
                    path: Path,
                    _st: Dict[str, bool] = state,
                    _real: Any = real_inspect,
                ) -> Dict[str, Any]:
                    res = _real(path)
                    if not _st["flipped"] and Path(path).name == "z.json":
                        if any(
                            p.name.startswith(f".{target_a.name}.") and p.name.endswith(".tmp")
                            for p in root.iterdir()
                        ):
                            _st["flipped"] = True
                    return res

                with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_pre):
                    res = pfr.apply_paper_outbox_temp_reconciliation(
                        temp_a,
                        target_a,
                        receipt_path=rp,
                        operator_authorization="op-auth",
                        now_ns=now_ns,
                        desired_state=retired_desired,
                        fleet_state=fleet_empty,
                        protection_state_provider=lambda _st=state, _fd=flipped_desired: {
                            "desired_state": _fd if _st["flipped"] else retired_desired,
                            "fleet_state": fleet_empty,
                        },
                    )
                self.assertTrue(state["flipped"], label)
                self.assertEqual(res["status"], "blocked", label)
                self.assertIn(expected_reason, res["blocking_reasons"], label)
                self.assertEqual(target_a.read_bytes(), orig_target_a, label)
                self.assertEqual(temp_a.read_bytes(), orig_temp_a, label)
                self.assertFalse(rp.exists(), label)

            # 2. Fresh pre-unlink protection flip during z.json archive scan preserves temp and pending receipt.
            sub_fresh = archive / "fresh_unlink"
            sub_fresh.mkdir(parents=True, exist_ok=True)
            (sub_fresh / "z.json").write_text("{}", encoding="utf-8")
            rp_fresh = sub_fresh / "manual.json"
            state_f = {"flipped": False}
            real_inspect = pfr._inspect_receipt

            def _wrap_fresh(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if not state_f["flipped"] and Path(path).name == "z.json" and rp_fresh.exists():
                    state_f["flipped"] = True
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_fresh):
                res_f = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=rp_fresh,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                    protection_state_provider=lambda: {
                        "desired_state": paused_desired_a if state_f["flipped"] else retired_desired,
                        "fleet_state": fleet_empty,
                    },
                )
            self.assertTrue(state_f["flipped"])
            self.assertEqual(res_f["status"], "blocked")
            self.assertIn("protected_paused_binding", res_f["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertEqual(json.loads(rp_fresh.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. Resume pre-unlink protection flip during z.json archive scan preserves temp and pending receipt.
            state_r = {"z_hits": 0, "flipped": False}

            def _wrap_resume(path: Path) -> Dict[str, Any]:
                res = real_inspect(path)
                if Path(path).name == "z.json":
                    state_r["z_hits"] += 1
                    if state_r["z_hits"] == 2:
                        state_r["flipped"] = True
                return res

            with patch.object(pfr, "_inspect_receipt", side_effect=_wrap_resume):
                res_r = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=rp_fresh,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                    protection_state_provider=lambda: {
                        "desired_state": paused_desired_a if state_r["flipped"] else retired_desired,
                        "fleet_state": fleet_empty,
                    },
                )
            self.assertEqual(state_r["z_hits"], 2)
            self.assertEqual(res_r["status"], "blocked")
            self.assertIn("protected_paused_binding", res_r["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertEqual(json.loads(rp_fresh.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 4. Concurrent blocking receipt dropped into archive_dir during protection_state_provider
            #    is caught by _stat_archive_dir_bounded before os.replace and before os.unlink.
            target_a.write_bytes(orig_target_a)
            temp_a.write_bytes(orig_temp_a)
            os.utime(temp_a, ns=(old_ns, old_ns))
            sub_conc_rep = archive / "conc_prereplace"
            sub_conc_rep.mkdir(parents=True, exist_ok=True)
            rp_conc_rep = sub_conc_rep / "manual.json"
            conc_rep_calls = {"n": 0}

            def _prov_drop_prereplace() -> Dict[str, Any]:
                conc_rep_calls["n"] += 1
                if conc_rep_calls["n"] == 2:
                    (sub_conc_rep / "concurrent-blocker.json").write_text(
                        json.dumps(
                            {
                                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                                "temp_path": str(temp_a),
                                "target_path": str(target_a),
                                "unlink_status": "pending_unlink",
                            }
                        ),
                        encoding="utf-8",
                    )
                return {"desired_state": retired_desired, "fleet_state": fleet_empty}

            res_cr = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=rp_conc_rep,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
                protection_state_provider=_prov_drop_prereplace,
            )
            self.assertEqual(res_cr["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", res_cr["blocking_reasons"])
            self.assertEqual(target_a.read_bytes(), orig_target_a)
            self.assertTrue(temp_a.exists())
            self.assertFalse(rp_conc_rep.exists())

            sub_conc_unl = archive / "conc_preunlink"
            sub_conc_unl.mkdir(parents=True, exist_ok=True)
            rp_conc_unl = sub_conc_unl / "manual.json"
            conc_unl_calls = {"n": 0}

            def _prov_drop_preunlink() -> Dict[str, Any]:
                conc_unl_calls["n"] += 1
                if conc_unl_calls["n"] == 3:
                    (sub_conc_unl / "concurrent-blocker.json").write_text(
                        json.dumps(
                            {
                                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                                "temp_path": str(temp_a),
                                "target_path": str(target_a),
                                "unlink_status": "pending_unlink",
                            }
                        ),
                        encoding="utf-8",
                    )
                return {"desired_state": retired_desired, "fleet_state": fleet_empty}

            res_cu = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=rp_conc_unl,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
                protection_state_provider=_prov_drop_preunlink,
            )
            self.assertEqual(res_cu["status"], "blocked")
            self.assertIn("unresolved_pending_receipt", res_cu["blocking_reasons"])
            self.assertTrue(temp_a.exists())
            self.assertEqual(json.loads(rp_conc_unl.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 5. Deterministic pending receipt validation in _discover_pending_receipt_candidates
            #    and direct apply: corrupted deterministic receipt is never queued, blocks both A and B,
            #    allows unrelated C, and valid receipt resumes cleanly.
            sub_p2 = archive / "p2_det"
            sub_p2.mkdir(parents=True, exist_ok=True)
            target_a.write_bytes(orig_target_a)
            temp_a.write_bytes(orig_temp_a)
            os.utime(temp_a, ns=(old_ns, old_ns))
            det_a = pfr._deterministic_receipt_path(sub_p2, temp_a)
            with patch.object(pfr.os, "unlink", side_effect=OSError("simulated unlink interrupt")):
                res_int = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_a,
                    target_a,
                    receipt_path=det_a,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_int["status"], "blocked")
            valid_det_raw = det_a.read_text(encoding="utf-8")
            corrupted = json.loads(valid_det_raw)
            corrupted["binding_protection"]["binding_id"] = bid_b
            corrupted["binding_protection"]["state_filename"] = pfr._binding_state_filename(bid_b)
            det_a.write_text(json.dumps(corrupted, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            disc = pfr._discover_pending_receipt_candidates(
                sub_p2,
                root,
                discovered_temp_paths={temp_a, temp_b, temp_c},
            )
            self.assertEqual(disc["pending_candidates"], [])
            self.assertIn(target_a.resolve(strict=False), disc["unresolved_target_keys"])
            self.assertIn(target_b.resolve(strict=False), disc["unresolved_target_keys"])
            self.assertNotIn(target_c.resolve(strict=False), disc["unresolved_target_keys"])

            res_b = pfr.apply_paper_outbox_temp_reconciliation(
                temp_b,
                target_b,
                receipt_path=sub_p2 / "b.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
            )
            self.assertEqual(res_b["status"], "blocked")
            self.assertIn("deferred_pending_target_receipt", res_b["blocking_reasons"])
            self.assertEqual(target_b.read_bytes(), orig_target_b)

            res_c = pfr.apply_paper_outbox_temp_reconciliation(
                temp_c,
                target_c,
                receipt_path=sub_p2 / "c.json",
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
            )
            self.assertEqual(res_c["status"], "reconciled")
            self.assertFalse(temp_c.exists())

            det_a.write_text(valid_det_raw, encoding="utf-8")
            disc_ok = pfr._discover_pending_receipt_candidates(
                sub_p2,
                root,
                discovered_temp_paths={temp_a, temp_b},
            )
            self.assertEqual(len(disc_ok["pending_candidates"]), 1)
            self.assertEqual(disc_ok["unresolved_results"], [])

            res_a = pfr.apply_paper_outbox_temp_reconciliation(
                temp_a,
                target_a,
                receipt_path=det_a,
                operator_authorization="op-auth",
                now_ns=now_ns,
                desired_state=retired_desired,
                fleet_state=fleet_empty,
            )
            self.assertEqual(res_a["status"], "reconciled")
            self.assertFalse(temp_a.exists())

    def test_pr9532_r18_direct_service_archive_lock_final_recheck_aliases_and_unhashable_enums(self) -> None:
        from copy import deepcopy
        from unittest.mock import patch
        import paper_fleet_reconciler as pfr
        from services.foundation.reliable_delivery import atomic_write_guard

        self.assertFalse(hasattr(pfr, "_snapshot_archive_dir_fast"))
        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(root: Path, bid: str) -> tuple[Path, Path, bytes, bytes]:
            target = root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
            self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes())

        def _swap_bytes(dst: Path, data: bytes, *, mtime_ns: Optional[int] = None) -> None:
            swp = dst.parent / f".swap-{uuid.uuid4().hex}"
            swp.write_bytes(data)
            if mtime_ns is not None:
                os.utime(swp, ns=(mtime_ns, mtime_ns))
            os.replace(swp, dst)

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as arch_d:
            root = Path(state_d)
            archive = Path(arch_d)
            bid_a = "retired-r18-svc-a"
            bid_b = "retired-r18-svc-b"
            retired_desired = {
                "bindings": [],
                "excluded": [
                    _make_binding(bid_a, status="retired"),
                    _make_binding(bid_b, status="retired"),
                ],
            }
            fleet_empty = {"workers": []}

            # 1. Post-_stat_archive_dir_bounded swaps of target, staging, temp, receipt, lock (initial & retry).
            for phase in ("fresh_replace", "fresh_unlink", "resume_unlink"):
                for target_obj, expected_code in (
                    (("target", "stat_changed_before_replace"), ("staging", "staging_changed_before_replace"), ("temp", "stat_changed_before_replace"), ("receipt", "receipt_path_conflict"), ("lock", "target_lock_changed"))
                    if phase == "fresh_replace"
                    else (("temp", "temp_changed_before_unlink"), ("target", "target_changed_before_unlink"), ("receipt", "receipt_changed_before_unlink"), ("lock", "target_lock_changed"))
                ):
                    for use_retry in (False, True):
                        sub_s = root / f"{phase}_{target_obj}_{'retry' if use_retry else 'init'}"
                        sub_s.mkdir(parents=True, exist_ok=True)
                        sub_a = archive / f"{phase}_{target_obj}_{'retry' if use_retry else 'init'}"
                        sub_a.mkdir(parents=True, exist_ok=True)
                        temp_a, target_a, orig_target_a, orig_temp_a = _make_pair(sub_s, bid_a)
                        lock_file = target_a.with_name(f".{target_a.name}.lock")
                        lock_file.write_text("", encoding="utf-8")
                        rp = sub_a / "manual.json"
                        if phase == "resume_unlink":
                            with patch.object(pfr.os, "unlink", side_effect=OSError("interrupt")):
                                res_i = pfr.apply_paper_outbox_temp_reconciliation(
                                    temp_a,
                                    target_a,
                                    receipt_path=rp,
                                    operator_authorization="op-auth",
                                    now_ns=now_ns,
                                    desired_state=retired_desired,
                                    fleet_state=fleet_empty,
                                )
                            self.assertEqual(res_i["status"], "blocked")
                        (sub_a / "z.json").write_text("{}", encoding="utf-8")
                        real_stat_arch = pfr._stat_archive_dir_bounded
                        real_refresh = pfr._refresh_binding_protection
                        st = {"dropped": False, "stat_hits": 0, "swapped": False}

                        def _in_gate(
                            _phase: str = phase,
                            _s: Path = sub_s,
                            _t: Path = target_a,
                            _r: Path = rp,
                        ) -> bool:
                            if _phase == "fresh_replace":
                                return (not _r.exists()) and any(
                                    p.name.startswith(f".{_t.name}.") and p.name.endswith(".tmp")
                                    for p in _s.iterdir()
                                )
                            return _r.exists()

                        def _wrap_refresh(
                            tgt_name: str,
                            provider: Any,
                            _st: Dict[str, Any] = st,
                            _sa: Path = sub_a,
                            _ur: bool = use_retry,
                            _ig: Any = _in_gate,
                            _rr: Any = real_refresh,
                        ) -> Any:
                            res = _rr(tgt_name, provider)
                            if _ur and not _st["dropped"] and _ig():
                                _st["dropped"] = True
                                (_sa / "benign.json").write_text("{}", encoding="utf-8")
                            return res

                        def _wrap_stat(
                            arch: Path,
                            *args: Any,
                            _st: Dict[str, Any] = st,
                            _ur: bool = use_retry,
                            _obj: str = target_obj,
                            _s: Path = sub_s,
                            _t: Path = target_a,
                            _tmp: Path = temp_a,
                            _r: Path = rp,
                            _lk: Path = lock_file,
                            _ot: bytes = orig_target_a,
                            _otmp: bytes = orig_temp_a,
                            _ig: Any = _in_gate,
                            _rs: Any = real_stat_arch,
                            **kwargs: Any,
                        ) -> tuple[Any, ...]:
                            res = _rs(arch, *args, **kwargs)
                            if _ig() and (not _ur or _st["dropped"]):
                                _st["stat_hits"] += 1
                                if _st["stat_hits"] == 2 and not _st["swapped"]:
                                    _st["swapped"] = True
                                    if _obj == "target":
                                        _swap_bytes(_t, _ot)
                                    elif _obj == "temp":
                                        _swap_bytes(_tmp, _otmp, mtime_ns=old_ns)
                                    elif _obj == "staging":
                                        stg = next(
                                            p
                                            for p in _s.iterdir()
                                            if p.name.startswith(f".{_t.name}.") and p.name.endswith(".tmp")
                                        )
                                        _swap_bytes(stg, stg.read_bytes())
                                    elif _obj == "receipt":
                                        if _r.exists():
                                            _swap_bytes(_r, _r.read_bytes())
                                        else:
                                            _r.write_text("{}", encoding="utf-8")
                                    elif _obj == "lock":
                                        _swap_bytes(_lk, b"")
                            return res

                        with (
                            patch.object(pfr, "_refresh_binding_protection", side_effect=_wrap_refresh),
                            patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_wrap_stat),
                        ):
                            res = pfr.apply_paper_outbox_temp_reconciliation(
                                temp_a,
                                target_a,
                                receipt_path=rp,
                                operator_authorization="op-auth",
                                now_ns=now_ns,
                                desired_state=retired_desired,
                                fleet_state=fleet_empty,
                                protection_state_provider=lambda: {
                                    "desired_state": retired_desired,
                                    "fleet_state": fleet_empty,
                                },
                            )
                        label = f"{phase}:{target_obj}:retry={use_retry}"
                        self.assertTrue(st["swapped"], label)
                        self.assertEqual(res["status"], "blocked", label)
                        self.assertIn(expected_code, res["blocking_reasons"], label)
                        self.assertTrue(temp_a.exists(), label)

            # 2. _archive_dir_guard contention fails closed on fresh apply, resume apply, and missing-temp finalize.
            sub_lk_s = root / "arch_lock_s"
            sub_lk_s.mkdir(parents=True, exist_ok=True)
            sub_lk_a = archive / "arch_lock_a"
            sub_lk_a.mkdir(parents=True, exist_ok=True)
            temp_l, target_l, orig_target_l, orig_temp_l = _make_pair(sub_lk_s, bid_a)
            rp_l = sub_lk_a / "manual.json"
            with atomic_write_guard(rp_l, blocking=True) as held:
                self.assertTrue(held)
                res_lk_fresh = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_lk_fresh["status"], "blocked")
            self.assertIn("archive_lock_contended", res_lk_fresh["blocking_reasons"])
            self.assertEqual(target_l.read_bytes(), orig_target_l)
            self.assertEqual(temp_l.read_bytes(), orig_temp_l)

            with patch.object(pfr.os, "unlink", side_effect=OSError("interrupt")):
                res_int_l = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_int_l["status"], "blocked")
            with atomic_write_guard(rp_l, blocking=True) as held:
                self.assertTrue(held)
                res_lk_res = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_lk_res["status"], "blocked")
            self.assertIn("archive_lock_contended", res_lk_res["blocking_reasons"])
            self.assertTrue(temp_l.exists())

            temp_l.unlink()
            with atomic_write_guard(rp_l, blocking=True) as held:
                self.assertTrue(held)
                res_lk_miss = pfr.apply_paper_outbox_temp_reconciliation(
                    temp_l,
                    target_l,
                    receipt_path=rp_l,
                    operator_authorization="op-auth",
                    now_ns=now_ns,
                    desired_state=retired_desired,
                    fleet_state=fleet_empty,
                )
            self.assertEqual(res_lk_miss["status"], "blocked")
            self.assertIn("archive_lock_contended", res_lk_miss["blocking_reasons"])
            self.assertEqual(json.loads(rp_l.read_text(encoding="utf-8"))["unlink_status"], "pending_unlink")

            # 3. _validate_reconciliation_receipt rejects alias contradictions and unhashable enum values.
            base_rec = json.loads(rp_l.read_text(encoding="utf-8"))
            ok_base, err_base = pfr._validate_reconciliation_receipt(
                base_rec,
                temp_path=temp_l,
                target_path=target_l,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertTrue(ok_base, err_base)

            agreeing = deepcopy(base_rec)
            agreed_sf = pfr._binding_state_filename(bid_a)
            agreeing["binding_protection"]["runtime_binding_id"] = bid_a
            agreeing["binding_protection"]["metadata"] = {
                "binding_id": bid_a,
                "runtime_binding_id": bid_a,
                "state_filename": agreed_sf,
            }
            agreeing["binding_id"] = bid_a
            agreeing["runtime_binding_id"] = bid_a
            agreeing["state_filename"] = agreed_sf
            ok_agree, err_agree = pfr._validate_reconciliation_receipt(
                agreeing,
                temp_path=temp_l,
                target_path=target_l,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertTrue(ok_agree, err_agree)

            sf_b = pfr._binding_state_filename(bid_b)
            for label, mut in (
                ("bp_rbid", lambda d: d["binding_protection"].__setitem__("runtime_binding_id", bid_b)),
                ("bp_sf_non_str", lambda d: d["binding_protection"].__setitem__("state_filename", [agreed_sf])),
                ("top_bid", lambda d: d.__setitem__("binding_id", bid_b)),
                ("top_rbid", lambda d: d.__setitem__("runtime_binding_id", bid_b)),
                ("top_sf", lambda d: d.__setitem__("state_filename", sf_b)),
                ("meta_bid", lambda d: d["binding_protection"].setdefault("metadata", {}).__setitem__("binding_id", bid_b)),
                ("meta_rbid", lambda d: d["binding_protection"].setdefault("metadata", {}).__setitem__("runtime_binding_id", bid_b)),
                ("meta_sf", lambda d: d["binding_protection"].setdefault("metadata", {}).__setitem__("state_filename", sf_b)),
                ("action_list", lambda d: d.__setitem__("action", [])),
                ("action_dict", lambda d: d.__setitem__("action", {})),
                ("unlink_list", lambda d: d.__setitem__("unlink_status", [])),
                ("unlink_dict", lambda d: d.__setitem__("unlink_status", {})),
                ("bp_status_list", lambda d: d["binding_protection"].__setitem__("status", [])),
                ("bp_status_dict", lambda d: d["binding_protection"].__setitem__("status", {})),
            ):
                bad = deepcopy(base_rec)
                mut(bad)
                ok_bad, _ = pfr._validate_reconciliation_receipt(
                    bad,
                    temp_path=temp_l,
                    target_path=target_l,
                    allowed_unlink_statuses={"pending_unlink"},
                )
                self.assertFalse(ok_bad, label)

    def test_pr9532_r19_direct_service_source_identities_receipt_metadata_and_huge_age(self) -> None:
        from copy import deepcopy
        import hashlib
        from unittest.mock import patch
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(pair_root: Path, bid: str, *, identical: bool = False) -> tuple[Path, Path, bytes, bytes]:
            target = pair_root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = pair_root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            if identical:
                self._seed_outbox(temp, [ev1])
            else:
                ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
                self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes())

        with tempfile.TemporaryDirectory() as state_d, tempfile.TemporaryDirectory() as meta_d:
            root = Path(state_d)
            meta = Path(meta_d)
            archive = meta / "archive"
            bid = "rb-r19-direct"
            temp, target, raw_target, raw_temp = _make_pair(root, bid, identical=True)
            desired_ok = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet_ok = {"workers": []}
            src_file = meta / "desired.json"
            src_file.write_text(json.dumps(desired_ok), encoding="utf-8")

            # 1. Source identity helpers: regular, symlink-to-regular, missing, mid-read drift.
            parsed, ident, err = pfr._read_json_file_checked(src_file)
            self.assertIsNone(err)
            self.assertEqual(parsed, desired_ok)
            self.assertIsNotNone(ident)
            self.assertEqual(
                pfr._verify_protection_source_file_identities({"desired_state": (src_file, ident)}),
                (True, None),
            )
            sym_file = meta / "desired-link.json"
            sym_file.symlink_to(src_file)
            sym_parsed, sym_ident, sym_err = pfr._read_json_file_checked(sym_file)
            self.assertIsNone(sym_err)
            self.assertEqual(sym_parsed, desired_ok)
            self.assertEqual(
                pfr._verify_protection_source_file_identities({"desired_state": (sym_file, sym_ident)}),
                (True, None),
            )
            missing_id = pfr._stat_protection_source_file_identity(meta / "absent.json")
            self.assertIsNone(missing_id)
            ok_miss, _err_miss = pfr._verify_protection_source_file_identities(
                {"desired_state": (meta / "absent.json", ident)}
            )
            self.assertFalse(ok_miss)
            ok_bad_entry, _err_bad = pfr._verify_protection_source_file_identities(
                {"desired_state": "malformed"}
            )
            self.assertFalse(ok_bad_entry)

            # Atomically replace src_file -> identity check fails closed.
            tmp_replace = meta / "desired.new.json"
            tmp_replace.write_text(
                json.dumps({"bindings": [], "excluded": [_make_binding(bid, status="paused")]}),
                encoding="utf-8",
            )
            os.replace(tmp_replace, src_file)
            ok_drift, drift_msg = pfr._verify_protection_source_file_identities(
                {"desired_state": (src_file, ident)}
            )
            self.assertFalse(ok_drift)
            self.assertIn("changed", drift_msg or "")

            # Restore retired src_file for direct apply tests.
            src_file.write_text(json.dumps(desired_ok), encoding="utf-8")

            # 2. Direct apply: source identity drift at pre-replace, pre-unlink, and resume.
            for mode in ("replace", "unlink", "resume"):
                with self.subTest(f"direct_apply_drift_{mode}"):
                    case_root = meta / f"state-{mode}"
                    case_root.mkdir(parents=True, exist_ok=True)
                    case_arch = meta / f"arch-{mode}"
                    case_temp, case_target, c_raw_target, c_raw_temp = _make_pair(case_root, bid)
                    case_rcpt = case_arch / "direct.receipt.json"
                    case_src = meta / f"src-{mode}.json"
                    case_src.write_text(json.dumps(desired_ok), encoding="utf-8")
                    orig_id = pfr._stat_protection_source_file_identity(case_src)
                    self.assertIsNotNone(orig_id)

                    if mode == "resume":
                        with patch.object(
                            pfr,
                            "_verify_pre_unlink_state",
                            side_effect=RuntimeError("pause_for_resume"),
                        ):
                            with self.assertRaisesRegex(RuntimeError, "pause_for_resume"):
                                pfr.apply_paper_outbox_temp_reconciliation(
                                    case_temp,
                                    case_target,
                                    receipt_path=case_rcpt,
                                    operator_authorization="op-auth-r19",
                                    now_ns=now_ns,
                                    desired_state=desired_ok,
                                    fleet_state=fleet_ok,
                                )
                        self.assertTrue(case_rcpt.exists())

                    call_state = {"n": 0}

                    def _drift_provider():
                        call_state["n"] += 1
                        cur_id = pfr._stat_protection_source_file_identity(case_src)
                        if (mode == "replace" and call_state["n"] == 2) or (
                            mode == "unlink" and call_state["n"] == 3
                        ) or (mode == "resume" and call_state["n"] == 2):
                            tmp_d = case_src.with_name(f".{case_src.name}.new")
                            tmp_d.write_text(
                                json.dumps({"bindings": [], "excluded": [_make_binding(bid, status="paused")]}),
                                encoding="utf-8",
                            )
                            os.replace(tmp_d, case_src)
                        return {
                            "desired_state": desired_ok,
                            "fleet_state": fleet_ok,
                            "retirement_proof": None,
                            "errors": [],
                            "source_file_identities": {"desired_state": (case_src, cur_id)},
                        }

                    res = pfr.apply_paper_outbox_temp_reconciliation(
                        case_temp,
                        case_target,
                        receipt_path=case_rcpt,
                        operator_authorization="op-auth-r19",
                        now_ns=now_ns,
                        desired_state=desired_ok,
                        fleet_state=fleet_ok,
                        protection_state_provider=_drift_provider,
                    )
                    self.assertEqual(res["status"], "blocked", mode)
                    self.assertIn("protection_source_drifted", res["blocking_reasons"], mode)
                    self.assertEqual(case_temp.read_bytes(), c_raw_temp, mode)
                    if mode == "replace":
                        self.assertEqual(case_target.read_bytes(), c_raw_target, mode)
                        self.assertFalse(case_rcpt.exists(), mode)
                    else:
                        self.assertEqual(
                            json.loads(case_rcpt.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                            mode,
                        )

            # 3. _validate_reconciliation_receipt retired flags, metadata tenant agreement,
            #    and huge JSON integer age_seconds=10**400.
            ev1_id = json.loads(raw_target.decode("utf-8"))["pending"][0]["event_id"]
            base_rec = {
                "schema_version": pfr.OUTBOX_TEMP_RECONCILIATION_RECEIPT_SCHEMA,
                "operator_authorization": "op-auth-r19",
                "reconciled_at": "2026-12-30T00:00:00Z",
                "action": "unlink_only_identical",
                "temp_path": str(temp.resolve()),
                "target_path": str(target.resolve()),
                "tenant_id": "default",
                "age_seconds": 90000.0,
                "unlink_status": "pending_unlink",
                "unlinked_at": None,
                "binding_protection": {
                    "eligible": True,
                    "status": "verified_retired",
                    "binding_id": bid,
                    "tenant_id": "default",
                    "metadata": {"tenant_id": "default", "retired": True, "live": False},
                },
                "temp_before": {"bytes": len(raw_temp), "sha256": hashlib.sha256(raw_temp).hexdigest()},
                "target_before": {"bytes": len(raw_target), "sha256": hashlib.sha256(raw_target).hexdigest()},
                "target_after": {
                    "bytes": len(raw_target),
                    "sha256": hashlib.sha256(raw_target).hexdigest(),
                    "pending_count": 1,
                },
                "event_summary": {
                    "temp_pending_count": 1,
                    "target_pending_count": 1,
                    "already_in_target_count": 1,
                    "already_applied_in_telemetry_count": 0,
                    "already_applied_by_proof_count": 0,
                    "merged_count": 0,
                    "blocked_count": 0,
                    "already_in_target_event_ids": [ev1_id],
                    "already_applied_event_ids": [],
                    "merged_event_ids": [],
                    "proof_refs": {},
                },
            }
            ok_ctrl, err_ctrl = pfr._validate_reconciliation_receipt(
                base_rec,
                temp_path=temp,
                target_path=target,
                allowed_unlink_statuses={"pending_unlink"},
            )
            self.assertTrue(ok_ctrl, err_ctrl)

            for label, fn in (
                ("bp_live_true", lambda r: r["binding_protection"].__setitem__("live", True)),
                ("bp_paused_true", lambda r: r["binding_protection"].__setitem__("paused", True)),
                ("bp_retired_false", lambda r: r["binding_protection"].__setitem__("retired", False)),
                ("bp_binding_status_active", lambda r: r["binding_protection"].__setitem__("binding_status", "active")),
                ("rec_live_true", lambda r: r.__setitem__("live", True)),
                ("rec_meta_live_true", lambda r: r.__setitem__("metadata", {"live": True})),
                ("bp_meta_tenant_other", lambda r: r["binding_protection"]["metadata"].__setitem__("tenant_id", "other")),
                ("bp_pe_tenant_other", lambda r: r["binding_protection"].__setitem__("policy_envelope", {"tenant_id": "other"})),
                ("rec_meta_tenant_other", lambda r: r.__setitem__("metadata", {"tenant_id": "other"})),
                ("rec_lookup_tenant_other", lambda r: r.__setitem__("lookup_tenant_id", "other")),
                ("bp_meta_tenant_null", lambda r: r["binding_protection"]["metadata"].__setitem__("tenant_id", None)),
                ("huge_age_10e400", lambda r: r.__setitem__("age_seconds", 10**400)),
                ("neg_age", lambda r: r.__setitem__("age_seconds", -1)),
                ("bool_age", lambda r: r.__setitem__("age_seconds", True)),
            ):
                bad_rec = deepcopy(base_rec)
                fn(bad_rec)
                ok_bad, bad_err = pfr._validate_reconciliation_receipt(
                    bad_rec,
                    temp_path=temp,
                    target_path=target,
                    allowed_unlink_statuses={"pending_unlink"},
                )
                self.assertFalse(ok_bad, label)
                self.assertIsNotNone(bad_err, label)

            # _discover_pending_receipt_candidates rejects huge age_seconds=10**400 without OverflowError.
            archive.mkdir(parents=True, exist_ok=True)
            det_huge = pfr._deterministic_receipt_path(archive, temp)
            huge_rec = deepcopy(base_rec)
            huge_rec["age_seconds"] = 10**400
            det_huge.write_text(json.dumps(huge_rec), encoding="utf-8")
            discovered = pfr._discover_pending_receipt_candidates(
                archive,
                root,
                discovered_temp_paths={temp},
            )
            self.assertEqual(discovered["pending_candidates"], [])
            self.assertEqual(len(discovered["unresolved_results"]), 1)
            self.assertIn(
                "unresolved_pending_receipt",
                discovered["unresolved_results"][0]["blocking_reasons"],
            )

            # plan_paper_outbox_temp_reconciliation rejects min_age_seconds=10**400 cleanly.
            huge_plan = pfr.plan_paper_outbox_temp_reconciliation(
                temp,
                target,
                min_age_seconds=10**400,
                now_ns=now_ns,
                desired_state=desired_ok,
                fleet_state=fleet_ok,
            )
            self.assertFalse(huge_plan["eligible_for_apply"])
            self.assertIn("invalid_min_age_seconds", huge_plan["blocking_reasons"])

    def test_pr9532_r20_direct_service_parent_symlink_and_applied_proof_drift(self) -> None:
        from unittest.mock import patch
        import paper_fleet_reconciler as pfr

        now_ns = 1_800_000_000 * 10**9
        old_ns = now_ns - 6_523_020 * 10**9

        def _make_pair(pair_root: Path, bid: str) -> tuple[Path, Path, bytes, bytes, str]:
            target = pair_root / f"{pfr._binding_state_filename(bid)}.lifecycle-outbox.json"
            temp = pair_root / f"{target.name}.11223344.tmp"
            ev1 = self._make_event_record(note=f"{bid}-1")
            st1 = self._seed_outbox(target, [ev1])
            ev2 = self._make_event_record(note=f"{bid}-2", prior=st1["pending"][0])
            st2 = self._seed_outbox(temp, [ev1, ev2])
            os.utime(temp, ns=(old_ns, old_ns))
            return (temp, target, target.read_bytes(), temp.read_bytes(), st2["pending"][1]["event_id"])

        def _swap_dir_symlink(link_path: Path, target_dir: Path) -> None:
            tmp_link = link_path.with_name(f".{link_path.name}.{os.getpid()}.lnk")
            tmp_link.symlink_to(target_dir)
            os.replace(tmp_link, link_path)

        with tempfile.TemporaryDirectory() as meta_d:
            meta = Path(meta_d)
            bid = "rb-r20-direct"
            desired_ok = {"bindings": [], "excluded": [_make_binding(bid, status="retired")]}
            fleet_ok = {"workers": []}

            # 1. Parent symlink swap detected even when leaf file is hardlinked across both directories.
            dir_a = meta / "dir-a"
            dir_b = meta / "dir-b"
            dir_a.mkdir()
            dir_b.mkdir()
            leaf_a = dir_a / "desired.json"
            leaf_a.write_text(json.dumps(desired_ok), encoding="utf-8")
            leaf_b = dir_b / "desired.json"
            os.link(leaf_a, leaf_b)
            sym_dir = meta / "current"
            sym_dir.symlink_to(dir_a)
            sym_path = str(sym_dir / "desired.json")

            parsed, ident, err = pfr._read_json_file_checked(sym_path)
            self.assertIsNone(err)
            self.assertEqual(parsed, desired_ok)
            self.assertIsNotNone(ident)
            assert ident is not None
            self.assertEqual(len(ident), 3)
            self.assertEqual(
                pfr._verify_protection_source_file_identities({"desired_state": (sym_path, ident)}),
                (True, None),
            )
            _swap_dir_symlink(sym_dir, dir_b)
            ok_after_swap, swap_err = pfr._verify_protection_source_file_identities(
                {"desired_state": (sym_path, ident)}
            )
            self.assertFalse(ok_after_swap)
            self.assertIn("changed", swap_err or "")

            # 2. _verify_applied_event_checker_sources detects drifted proof file identity.
            proof_dir_a = meta / "proof-a"
            proof_dir_b = meta / "proof-b"
            proof_dir_a.mkdir()
            proof_dir_b.mkdir()
            proof_a = proof_dir_a / "applied.json"
            proof_a.write_text(json.dumps({"complete": True, "events": []}), encoding="utf-8")
            proof_b = proof_dir_b / "applied.json"
            os.link(proof_a, proof_b)
            proof_link = meta / "proof-current"
            proof_link.symlink_to(proof_dir_a)
            proof_str = str(proof_link / "applied.json")
            _p_data, proof_id, proof_err = pfr._read_json_file_checked(proof_str)
            self.assertIsNone(proof_err)

            def _dummy_checker(_rec):
                return {"status": "not_found"}

            _dummy_checker.source_file_identities = {"applied_events": (proof_str, proof_id)}
            self.assertEqual(pfr._verify_applied_event_checker_sources(_dummy_checker), (True, None))
            _swap_dir_symlink(proof_link, proof_dir_b)
            ok_chk, chk_err = pfr._verify_applied_event_checker_sources(_dummy_checker)
            self.assertFalse(ok_chk)
            self.assertIn("changed", chk_err or "")

            # 3. plan_paper_outbox_temp_reconciliation catches proof drift even when not_found.
            plan_root = meta / "state-plan"
            plan_root.mkdir()
            p_temp, p_target, _p_raw_t, _p_raw_tmp, _p_ev2 = _make_pair(plan_root, bid)
            plan_proof = meta / "plan-proof.json"
            plan_proof.write_text(json.dumps({"complete": True, "events": []}), encoding="utf-8")
            _, plan_proof_id, _ = pfr._read_json_file_checked(plan_proof)

            def _drifting_plan_checker(_rec):
                tmp_p = plan_proof.with_name(".plan-proof.new")
                tmp_p.write_text(json.dumps({"complete": True, "events": [{"x": 1}]}), encoding="utf-8")
                os.replace(tmp_p, plan_proof)
                return {"status": "not_found"}

            _drifting_plan_checker.source_file_identities = {"applied_events": (str(plan_proof), plan_proof_id)}
            drift_plan = pfr.plan_paper_outbox_temp_reconciliation(
                p_temp,
                p_target,
                now_ns=now_ns,
                desired_state=desired_ok,
                fleet_state=fleet_ok,
                applied_event_checker=_drifting_plan_checker,
            )
            self.assertFalse(drift_plan["eligible_for_apply"])
            self.assertIn("applied_events_source_drifted", drift_plan["blocking_reasons"])

            # 4. Direct apply with protection_state_provider=None catches applied_events_source_drifted
            #    at pre_receipt, pre_replace, pre_unlink, and resume_pre_unlink.
            for mode in ("pre_receipt", "pre_replace", "pre_unlink", "resume_pre_unlink"):
                with self.subTest(f"direct_apply_proof_drift_{mode}"):
                    c_root = meta / f"state-{mode}"
                    c_root.mkdir()
                    c_arch = meta / f"arch-{mode}"
                    c_temp, c_target, c_raw_target, c_raw_temp, c_ev2 = _make_pair(c_root, bid)
                    c_rcpt = c_arch / f"{mode}.receipt.json"
                    c_proof = meta / f"proof-{mode}.json"
                    c_proof.write_text(
                        json.dumps({"complete": True, "events": [{"event_id": c_ev2, "applied": True}]}),
                        encoding="utf-8",
                    )
                    _, c_proof_id, _ = pfr._read_json_file_checked(c_proof)
                    fired = {"done": False}

                    def _mutate_proof() -> None:
                        if not fired["done"]:
                            fired["done"] = True
                            tmp_m = c_proof.with_name(f".{c_proof.name}.new")
                            tmp_m.write_text(json.dumps({"complete": True, "events": []}), encoding="utf-8")
                            os.replace(tmp_m, c_proof)

                    def _make_checker(action_applied: bool):
                        def _chk(rec):
                            if action_applied:
                                return {
                                    "status": "applied",
                                    "source": "applied_events_file",
                                    "proof_ref": f"applied_events_file:{rec['event_id']}",
                                    "event": {"event_id": rec["event_id"], "applied": True},
                                }
                            return {"status": "not_found"}

                        _chk.source_file_identities = {"applied_events": (str(c_proof), c_proof_id)}
                        return _chk

                    if mode == "resume_pre_unlink":
                        with patch.object(
                            pfr,
                            "_verify_pre_unlink_state",
                            side_effect=RuntimeError("pause_for_resume"),
                        ):
                            with self.assertRaisesRegex(RuntimeError, "pause_for_resume"):
                                pfr.apply_paper_outbox_temp_reconciliation(
                                    c_temp,
                                    c_target,
                                    receipt_path=c_rcpt,
                                    operator_authorization="op-auth-r20",
                                    now_ns=now_ns,
                                    desired_state=desired_ok,
                                    fleet_state=fleet_ok,
                                    applied_event_checker=_make_checker(True),
                                )
                        self.assertTrue(c_rcpt.exists())

                    real_stat_arch = pfr._stat_archive_dir_bounded

                    def _hook_pre_unlink() -> None:
                        if mode in ("pre_unlink", "resume_pre_unlink"):
                            _mutate_proof()

                    def _hook_stat_arch(arch_dir: Path, **kwargs: Any):
                        if mode == "pre_receipt" and not fired["done"]:
                            _mutate_proof()
                        elif mode == "pre_replace" and not fired["done"]:
                            if any(
                                p.name.startswith(f".{c_target.name}.") and p.name.endswith(".tmp")
                                for p in c_root.iterdir()
                            ):
                                _mutate_proof()
                        return real_stat_arch(arch_dir, **kwargs)

                    with patch.object(pfr, "_stat_archive_dir_bounded", side_effect=_hook_stat_arch):
                        res = pfr.apply_paper_outbox_temp_reconciliation(
                            c_temp,
                            c_target,
                            receipt_path=c_rcpt,
                            operator_authorization="op-auth-r20",
                            now_ns=now_ns,
                            desired_state=desired_ok,
                            fleet_state=fleet_ok,
                            applied_event_checker=_make_checker(mode != "pre_replace"),
                            _before_unlink_hook=_hook_pre_unlink if mode in ("pre_unlink", "resume_pre_unlink") else None,
                        )
                    self.assertTrue(fired["done"], mode)
                    self.assertEqual(res["status"], "blocked", mode)
                    self.assertIn("applied_events_source_drifted", res["blocking_reasons"], mode)
                    self.assertEqual(c_temp.read_bytes(), c_raw_temp, mode)
                    if mode in ("pre_receipt", "pre_replace"):
                        self.assertEqual(c_target.read_bytes(), c_raw_target, mode)
                        self.assertFalse(c_rcpt.exists(), mode)
                    else:
                        self.assertEqual(
                            json.loads(c_rcpt.read_text(encoding="utf-8"))["unlink_status"],
                            "pending_unlink",
                            mode,
                        )


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    unittest.main()
