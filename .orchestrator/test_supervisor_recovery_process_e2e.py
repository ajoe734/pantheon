#!/usr/bin/env python3
"""Process-level recovery tests for Supervisor Authority V2.

These tests deliberately cross real process and filesystem boundaries.  They
complement the focused contract tests in ``test_supervisor.py``: no worker
observation stage is mocked, killed PIDs are real Linux process generations,
and review-requeue recovery happens in fresh Python interpreters.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


ORCHESTRATOR_ROOT = Path(__file__).resolve().parent
REPOSITORY_ROOT = ORCHESTRATOR_ROOT.parent
sys.path.insert(0, str(REPOSITORY_ROOT / "scripts"))
sys.path.insert(0, str(ORCHESTRATOR_ROOT))

import runtime_state
import supervisor
import common
import supervisor_runtime_health
from adapters import ADAPTERS
from adapters.base import BaseAdapter, DeliveryCapability, DeliveryRequest, DeliveryResult
import test_supervisor
from test_supervisor import (
    config_fixture,
    healthy_delivery_health,
    task_fixture,
    with_healthy_delivery_health,
)


def _iso_after(seconds: int) -> str:
    value = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return value.isoformat().replace("+00:00", "Z")


class ProcessE2EAdapter(BaseAdapter):
    """Spawn a harmless long-lived process through the real launch boundary."""

    name = "process_e2e"
    processes: list[subprocess.Popen[bytes]] = []

    def capability(self, agent_id: str) -> DeliveryCapability:
        return DeliveryCapability(
            adapter=self.name,
            supported=True,
            requires_manual_confirmation=False,
            can_auto_deliver=True,
            can_auto_approve_edits=True,
            delivery_mode=self.name,
            verified="test",
        )

    def deliver(self, request: DeliveryRequest) -> DeliveryResult:
        command = [
            sys.executable,
            "-c",
            "import time; time.sleep(300)",
        ]
        process = subprocess.Popen(
            command,
            cwd=str(request.metadata["workspace_path"]),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.processes.append(process)
        run_id = f"replacement-{process.pid}"
        return DeliveryResult(
            ok=True,
            adapter=self.name,
            mode=self.name,
            target=request.agent_id,
            auto_delivered=True,
            manual_confirmation_required=False,
            command=command,
            pid=process.pid,
            run_id=run_id,
        )


class SupervisorRecoveryProcessE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.temp_root = Path(self.temporary.name)
        self.status_root = self.temp_root / "status"
        self.runtime_root = self.temp_root / "runtime"
        self.workspace = self.temp_root / "workspace"
        (self.status_root / ".orchestrator").mkdir(parents=True)
        self.runtime_root.mkdir()
        self.workspace.mkdir()
        subprocess.run(
            ["git", "init", "--quiet", "--initial-branch=dev"],
            cwd=self.status_root,
            check=True,
        )

        # Status recovery deliberately refuses a mutable task checkout or a
        # command SHA not contained by its declared base.  Build the same
        # immutable identity shape as a promoted runtime without touching the
        # repository under test: a clean local clone whose origin/dev points
        # at the exact executable commit.
        self.command_root = self.temp_root / "command-runtime"
        subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(REPOSITORY_ROOT), str(self.command_root)],
            check=True,
        )
        subprocess.run(
            ["git", "remote", "set-url", "origin", "https://github.com/ajoe734/pantheon.git"],
            cwd=self.command_root,
            check=True,
        )
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/dev", "HEAD"],
            cwd=self.command_root,
            check=True,
        )
        self.original_common_root = common.ROOT
        common.ROOT = self.command_root
        self.addCleanup(setattr, common, "ROOT", self.original_common_root)

        self.config = config_fixture(self.status_root)
        self.config["review_gate"] = {"github_review_bridge_required": False}
        self.config["branch_workflow"] = {
            "task_pr": {
                "required_status_checks": [
                    "Commit trailers",
                    "Runtime mirror guard",
                    "Smoke acceptance",
                ],
            },
        }
        self.config["paths"]["approval_queue"] = str(
            self.status_root / ".orchestrator" / "approval-queue.json"
        )
        self.config["task_state_store"] = {
            "mode": "authoritative",
            "event_log": str(self.runtime_root / "task-state-events.jsonl"),
        }
        for agent in self.config["agents"].values():
            agent["adapter"] = ProcessE2EAdapter.name
        self.config_path = self.status_root / ".orchestrator" / "config.json"
        self.config_path.write_text(
            json.dumps(self.config, sort_keys=True) + "\n", encoding="utf-8"
        )
        Path(self.config["paths"]["approval_queue"]).write_text(
            '{"version":2,"pending":[],"history":[]}\n', encoding="utf-8"
        )

        self.task = task_fixture(status="in_progress")
        self.status = {"tasks": [self.task], "blockers": [], "handoffs": []}
        supervisor.rewrite_task_state_store.append_state_commit(
            self.config["task_state_store"]["event_log"],
            self.status,
            source="process-e2e-seed",
        )
        Path(self.config["paths"]["status_file"]).write_text(
            json.dumps(self.status, sort_keys=True) + "\n", encoding="utf-8"
        )
        self.state = with_healthy_delivery_health(
            self.config,
            {
                "version": 2,
                "workers": {},
                "queue": {"version": 2, "events": {}},
                "seen_event_keys": {},
            },
        )
        ProcessE2EAdapter.processes = []
        self.processes: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self._stop_processes)

    def _stop_processes(self) -> None:
        for process in [*self.processes, *ProcessE2EAdapter.processes]:
            if process.poll() is not None:
                continue
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)

    def _spawn_worker_process(self) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            start_new_session=True,
        )
        self.processes.append(process)
        return process

    @staticmethod
    def _kill_process_group(pid: int) -> None:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            return

    def _store_started_worker(self, process: subprocess.Popen[bytes]) -> dict[str, object]:
        run_id = f"lost-{process.pid}"
        event_id = f"event-{process.pid}"
        start_ticks = supervisor.worker_pid_start_ticks(process.pid)
        self.assertIsNotNone(start_ticks)
        event = supervisor.build_dispatch_event(
            self.task,
            "Codex",
            supervisor.REASON_OWNED_IN_PROGRESS,
            {"TASK-1": self.task},
            config=self.config,
        )
        event.update(
            {
                "event_id": event_id,
                "event_key": event["key"],
                "target_agent": "codex",
                "target_display_name": "Codex",
                "delivery_endpoint_id": "codex",
                "provider": "codex",
                "message": "process-level lost lease fixture",
                "created_at": supervisor.utc_now(),
            }
        )
        runtime_state.store_queue_event(self.state, event)
        queue_record = self.state["queue"]["events"][event_id]
        queue_record.update(
            {
                "status": "started",
                "run_id": run_id,
                "lease_owner": run_id,
                "lease_expires_at": _iso_after(300),
            }
        )
        worker: dict[str, object] = {
            "run_id": run_id,
            "task_id": "TASK-1",
            "task_generation": 1,
            "provider": "codex",
            "agent_id": "codex",
            "logical_agent_id": "codex",
            "queue_event_id": event_id,
            "status": "running",
            "pid": process.pid,
            "pid_start_ticks": start_ticks,
            "process_generation": supervisor.worker_process_generation_id(
                task_id="TASK-1",
                worker_run_id=run_id,
                queue_event_id=event_id,
                pid=process.pid,
                pid_start_ticks=start_ticks,
            ),
            "lease_acquired_at": supervisor.utc_now(),
            "lease_expires_at": _iso_after(300),
            "request_snapshot": {
                "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                "task_generation": 1,
                "metadata": {"task_generation": 1},
            },
        }
        self.state["workers"][run_id] = worker
        runtime_state.save_runtime_state(self.config, self.state)
        return worker

    def _child(self, body: str, *, expected_returncode: int) -> None:
        env = os.environ.copy()
        for leaked_env in ("ORCH_RUNNER_STATUS_PATH", "ORCH_HEARTBEAT_PATH"):
            env.pop(leaked_env, None)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(ORCHESTRATOR_ROOT), str(REPOSITORY_ROOT), env.get("PYTHONPATH", "")]
        )
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import common,sys; from pathlib import Path as _P; "
                    "common.ROOT=_P(sys.argv[2]); "
                    + body
                ),
                str(self.config_path),
                str(self.command_root),
            ],
            cwd=REPOSITORY_ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            result.returncode,
            expected_returncode,
            msg=f"stdout={result.stdout}\nstderr={result.stderr}",
        )

    def _status_command_environment(self) -> dict[str, str]:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.command_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        event_log = Path(self.config["task_state_store"]["event_log"])
        identity = common.canonical_task_state_identity_for_paths(
            status_root=self.status_root,
            event_log=event_log,
        )
        environment = os.environ.copy()
        for leaked_env in (
            "ORCH_RUNNER_STATUS_PATH",
            "ORCH_HEARTBEAT_PATH",
            "ORCH_TASK_ID",
            "ORCH_AGENT_ID",
            "ORCH_PROVIDER",
            "ORCH_RUN_ID",
        ):
            environment.pop(leaked_env, None)
        environment.update(
            {
                "PANTHEON_LIVE_SUPERVISOR_CONFIG": str(
                    self.temp_root / "no-live-config.json"
                ),
                "PANTHEON_COMMAND_ROOT": str(self.command_root),
                "PANTHEON_COMMAND_RUNTIME_SHA": head,
                "PANTHEON_COMMAND_REMOTE": "ajoe734/pantheon",
                "PANTHEON_COMMAND_BASE_REF": "origin/dev",
                "PANTHEON_STATUS_ROOT": str(self.status_root),
                "PANTHEON_TASK_STATE_STORE_MODE": "authoritative",
                "PANTHEON_TASK_STATE_EVENT_LOG": str(event_log),
                "PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON": json.dumps(
                    identity, sort_keys=True, separators=(",", ":")
                ),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return environment

    def test_sigkill_recovers_receipt_and_launches_one_replacement_generation(self) -> None:
        original = self._spawn_worker_process()
        lost_worker = self._store_started_worker(original)

        # A genuinely live PID must not be recovered or reassigned.
        supervisor.poll_workers(self.config, self.state)
        self.assertEqual(supervisor.load_status(self.config)["tasks"][0]["owner"], "Codex")
        self.assertEqual(lost_worker["status"], "running")
        self.assertNotIn("lost_lease_receipt_id", lost_worker)

        os.killpg(original.pid, signal.SIGKILL)
        original.wait(timeout=5)
        self.assertFalse(supervisor.pid_is_alive(original.pid))

        self.assertTrue(supervisor.poll_workers(self.config, self.state))
        recovered_status = supervisor.load_status(self.config)
        recovered_task = recovered_status["tasks"][0]
        pointer = recovered_task[supervisor.WORKER_RECOVERY_TASK_KEY]
        receipt_id = pointer["receipt_id"]
        receipt = recovered_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][receipt_id]
        if receipt["status"] == "pending":
            reconciled = supervisor.reconcile_pending_worker_recoveries(
                self.config, self.state
            )
            if not reconciled:
                activity_path = Path(self.config["paths"]["activity_log"])
                activity = (
                    activity_path.read_text(encoding="utf-8")
                    if activity_path.exists()
                    else "(missing)"
                )
                self.fail(
                    "pending recovery did not reconcile; "
                    f"status={json.dumps(recovered_status, sort_keys=True)}; "
                    f"activity={activity}"
                )
            recovered_status = supervisor.load_status(self.config)
            recovered_task = recovered_status["tasks"][0]
            receipt = recovered_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                receipt_id
            ]
        self.assertEqual(receipt["status"], "reassigned")
        self.assertEqual(receipt["reason_kind"], "worker_process_missing")
        self.assertEqual(recovered_task["owner"], "Codex2")
        self.assertGreater(recovered_task["generation"], 1)
        self.assertEqual(lost_worker["status"], "superseded")

        replacement_events = [
            event
            for event in supervisor.queue_events(self.state)
            if event.get("recovery_receipt_id") == receipt_id
        ]
        self.assertEqual(len(replacement_events), 1)
        replacement_event = replacement_events[0]
        request = DeliveryRequest(
            agent_id="codex2",
            provider="codex2",
            delivery_mode=ProcessE2EAdapter.name,
            message="process-level replacement",
            task_id="TASK-1",
            reason=str(replacement_event["reason"]),
            metadata={
                "task_generation": recovered_task["generation"],
                "workspace_path": str(self.workspace),
                "status_root": str(self.status_root),
                "recovery_receipt_id": receipt_id,
            },
        )
        ADAPTERS[ProcessE2EAdapter.name] = ProcessE2EAdapter
        self.addCleanup(ADAPTERS.pop, ProcessE2EAdapter.name, None)
        started, replacement_run_id, _ = supervisor.start_worker_for_request(
            self.config,
            self.state,
            request,
            dispatch_event=replacement_event,
            queue_event_id=str(replacement_event["event_id"]),
            attempt_count=1,
            event_id_for_log=str(replacement_event["event_id"]),
        )
        self.assertTrue(started)
        self.assertIsNotNone(replacement_run_id)
        replacement = self.state["workers"][replacement_run_id]

        materialized = supervisor.load_status(self.config)[
            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
        ][receipt_id]
        self.assertEqual(materialized["status"], "materialized")
        self.assertEqual(
            materialized["replacement"]["worker_run_id"], replacement_run_id
        )
        active_current = [
            worker
            for worker in self.state["workers"].values()
            if worker.get("status") == "running"
            and worker.get("task_id") == "TASK-1"
            and worker.get("task_generation") == recovered_task["generation"]
            and supervisor.pid_is_alive(worker.get("pid"))
        ]
        self.assertEqual(len(active_current), 1)

    def test_review_requeue_survives_two_hard_process_crash_boundaries_once(self) -> None:
        pending = {
            "schema_version": supervisor.REVIEW_REQUEUE_INTENT_SCHEMA_VERSION,
            "intent_id": "review-requeue-" + "e" * 64,
            "status": "pending",
            "task_id": "TASK-1",
            "task_generation": 1,
            "owner": "Codex",
            "reviewer": "Codex2",
            "reopened_at": supervisor.utc_now(),
            "reopened_by": "Codex2",
            "reason": "process-level changes requested",
        }
        status = supervisor.load_status(self.config)
        status["tasks"][0][supervisor.REVIEW_REQUEUE_INTENT_KEY] = pending
        supervisor.write_status(self.config, status, source="process-e2e-reopen")
        runtime_state.save_runtime_state(self.config, self.state)

        # Crash after reading the committed intent but before queue reservation.
        self._child(
            "import json,os,sys; from pathlib import Path; import supervisor; "
            "c=json.loads(Path(sys.argv[1]).read_text()); "
            "s=supervisor.load_status(c); "
            "assert s['tasks'][0]['review_requeue_intent']['status']=='pending'; "
            "os._exit(71)",
            expected_returncode=71,
        )
        self.assertEqual(supervisor.queue_events(runtime_state.load_runtime_state(self.config)), [])

        # A fresh process reserves the exact intent, persists runtime truth, and
        # dies before acknowledging the canonical TaskStore row.
        self._child(
            "import json,os,sys; from pathlib import Path; import supervisor,runtime_state; "
            "c=json.loads(Path(sys.argv[1]).read_text()); "
            "s=runtime_state.load_runtime_state(c); st=supervisor.load_status(c); "
            "p=supervisor.build_dispatch_plan(c,s,st,supervisor.queue_events(s),live_total=0); "
            "assert len(p['events'])==1; assert supervisor.reserve_dispatch_plan(c,s,p); "
            "runtime_state.save_runtime_state(c,s); os._exit(72)",
            expected_returncode=72,
        )
        after_reserve = runtime_state.load_runtime_state(self.config)
        self.assertEqual(len(supervisor.queue_events(after_reserve)), 1)
        self.assertEqual(
            supervisor.load_status(self.config)["tasks"][0][
                supervisor.REVIEW_REQUEUE_INTENT_KEY
            ]["status"],
            "pending",
        )

        # Another fresh interpreter performs restart recovery and canonical ack.
        self._child(
            "import json,sys; from pathlib import Path; import supervisor; "
            "c=json.loads(Path(sys.argv[1]).read_text()); "
            "assert supervisor.reconcile_review_requeue_materializations(c)",
            expected_returncode=0,
        )
        final_status = supervisor.load_status(self.config)
        final_intent = final_status["tasks"][0][supervisor.REVIEW_REQUEUE_INTENT_KEY]
        final_state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(final_intent["status"], "materialized")
        self.assertEqual(len(supervisor.queue_events(final_state)), 1)

        # Replaying recovery in yet another process is a no-op and cannot
        # duplicate either the durable queue row or canonical acknowledgement.
        self._child(
            "import json,sys; from pathlib import Path; import supervisor; "
            "c=json.loads(Path(sys.argv[1]).read_text()); "
            "assert not supervisor.reconcile_review_requeue_materializations(c)",
            expected_returncode=0,
        )
        self.assertEqual(
            len(supervisor.queue_events(runtime_state.load_runtime_state(self.config))),
            1,
        )

    def test_human_ops_cli_reopen_reaches_one_worker_through_fresh_scheduler(self) -> None:
        """Exercise the real CLI producer and fresh-process queue consumer."""

        review_task = task_fixture(status="review")
        review_task.update(
            {
                "title": "Process-level reopen",
                "phase": "Supervisor recovery E2E",
                "summary_zh": "驗證 CLI reopen 與 supervisor consumer。",
                "artifacts": [],
                "acceptance": [],
                "next": "Await Human/Ops reopen",
            }
        )
        review_status = {
            "sprint": "process-e2e",
            "objective": "Prove the complete reopen queue path.",
            "canonical_files": [],
            "updated_at": supervisor.utc_now(),
            "agents": [
                {
                    "name": name,
                    "capability_lane": [],
                    "status": "idle",
                    "current_task_ids": [],
                    "branch": "",
                    "next": "",
                    "last_update": None,
                }
                for name in ("Codex", "Codex2")
            ],
            "tasks": [review_task],
            "blockers": [],
            "handoffs": [],
            "workload": {},
            "workload_summary": {},
        }
        supervisor.rewrite_task_state_store.append_state_commit(
            self.config["task_state_store"]["event_log"],
            review_status,
            source="process-e2e-review",
        )
        Path(self.config["paths"]["status_file"]).write_text(
            json.dumps(review_status, sort_keys=True) + "\n", encoding="utf-8"
        )
        runtime_state.save_runtime_state(self.config, self.state)

        command = subprocess.run(
            [
                str(self.command_root / "scripts" / "human-ops-status.sh"),
                "reopen",
                "TASK-1",
                "process-level vertical reopen",
            ],
            cwd=self.command_root,
            env=self._status_command_environment(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            command.returncode,
            0,
            msg=f"stdout={command.stdout}\nstderr={command.stderr}",
        )
        reopened = supervisor.load_status(self.config)["tasks"][0]
        self.assertEqual(reopened["status"], "in_progress")
        self.assertEqual(reopened[supervisor.REVIEW_REQUEUE_INTENT_KEY]["status"], "pending")

        self._child(
            "import json,sys; from pathlib import Path; import supervisor,runtime_state; "
            "from adapters import ADAPTERS; from adapters.base import DeliveryRequest; "
            "from test_supervisor_recovery_process_e2e import ProcessE2EAdapter; "
            "c=json.loads(Path(sys.argv[1]).read_text()); ADAPTERS[ProcessE2EAdapter.name]=ProcessE2EAdapter; "
            "s=runtime_state.load_runtime_state(c); st=supervisor.load_status(c); "
            "p=supervisor.build_dispatch_plan(c,s,st,supervisor.queue_events(s),live_total=0); "
            "assert len(p['events'])==1; assert supervisor.reserve_dispatch_plan(c,s,p); runtime_state.save_runtime_state(c,s); "
            "assert supervisor.reconcile_review_requeue_materializations(c); "
            "e=supervisor.queue_events(s)[0]; t=supervisor.load_status(c)['tasks'][0]; "
            "r=DeliveryRequest(agent_id='codex',provider='codex',delivery_mode=ProcessE2EAdapter.name,message='vertical reopen',task_id='TASK-1',reason=e['reason'],metadata={'task_generation':t['generation'],'workspace_path':str(Path(sys.argv[1]).parent),'status_root':str(Path(sys.argv[1]).parents[1])}); "
            "started,run_id,_=supervisor.start_worker_for_request(c,s,r,dispatch_event=e,queue_event_id=e['event_id'],attempt_count=1,event_id_for_log=e['event_id']); "
            "assert started and run_id",
            expected_returncode=0,
        )
        delivered = runtime_state.load_runtime_state(self.config)
        self.assertEqual(len(delivered["workers"]), 1)
        worker = next(iter(delivered["workers"].values()))
        worker_pid = int(worker["pid"])
        self.addCleanup(self._kill_process_group, worker_pid)
        self.assertTrue(supervisor.pid_is_alive(worker_pid))
        materialized = supervisor.load_status(self.config)["tasks"][0][
            supervisor.REVIEW_REQUEUE_INTENT_KEY
        ]
        self.assertEqual(materialized["status"], "materialized")

        self._child(
            "import json,sys; from pathlib import Path; import supervisor,runtime_state; "
            "c=json.loads(Path(sys.argv[1]).read_text()); s=runtime_state.load_runtime_state(c); st=supervisor.load_status(c); "
            "p=supervisor.build_dispatch_plan(c,s,st,supervisor.queue_events(s),live_total=1); "
            "assert p['events']==[]; assert not supervisor.reconcile_review_requeue_materializations(c)",
            expected_returncode=0,
        )
        replayed = runtime_state.load_runtime_state(self.config)
        self.assertEqual(len(replayed["workers"]), 1)

    def test_spawn_before_receipt_crash_adopts_exact_process_once(self) -> None:
        """Kill the supervisor inside deliver(), before a receipt can exist."""

        adapter_name = "crash_after_spawn_process_e2e"
        for agent in self.config["agents"].values():
            agent["adapter"] = adapter_name
        self.config_path.write_text(
            json.dumps(self.config, sort_keys=True) + "\n", encoding="utf-8"
        )
        event = supervisor.build_dispatch_event(
            self.task,
            "Codex",
            supervisor.REASON_OWNED_IN_PROGRESS,
            {"TASK-1": self.task},
            config=self.config,
        )
        event.update(
            {
                "event_id": "evt-spawn-crash",
                "event_key": event["key"],
                "target_agent": "codex",
                "target_display_name": "Codex",
                "delivery_endpoint_id": "codex",
                "provider": "codex",
                "message": "spawn boundary crash",
                "created_at": supervisor.utc_now(),
            }
        )
        runtime_state.store_queue_event(self.state, event)
        runtime_state.save_runtime_state(self.config, self.state)

        # The recovery scanner deliberately identifies the real wrapper by
        # cmdline plus the immutable ORCH_* environment. This harmless test
        # wrapper sleeps and never invokes a provider CLI.
        wrapper = self.config_path.parent / "worker_runner.py"
        wrapper.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
        pid_path = self.config_path.parent / "spawn-crash-worker.pid"

        self._child(
            "import json,os,subprocess,sys; from pathlib import Path; "
            "import supervisor,runtime_state; from adapters import ADAPTERS; "
            "from adapters.base import BaseAdapter,DeliveryCapability,DeliveryResult,DeliveryRequest; "
            "cfg=Path(sys.argv[1]); wrapper=cfg.parent/'worker_runner.py'; pidfile=cfg.parent/'spawn-crash-worker.pid'; "
            "exec('class CrashAdapter(BaseAdapter):\\n"
            " name=\\\"crash_after_spawn_process_e2e\\\"\\n"
            " def capability(self,agent_id): return DeliveryCapability(adapter=self.name,supported=True,requires_manual_confirmation=False,can_auto_deliver=True,can_auto_approve_edits=True,delivery_mode=self.name,verified=\\\"test\\\")\\n"
            " def deliver(self,request):\\n"
            "  env=os.environ.copy(); env.update({\\\"ORCH_TASK_ID\\\":str(request.task_id),\\\"ORCH_AGENT_ID\\\":str(request.agent_id),\\\"ORCH_PROVIDER\\\":str(request.provider),\\\"ORCH_RUN_ID\\\":\\\"run-spawn-crash\\\"}); p=subprocess.Popen([sys.executable,str(wrapper)],env=env,start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); pidfile.write_text(str(p.pid)); os._exit(73)'); "
            "ADAPTERS[CrashAdapter.name]=CrashAdapter; c=json.loads(cfg.read_text()); s=runtime_state.load_runtime_state(c); e=supervisor.queue_events(s)[0]; "
            "r=DeliveryRequest(agent_id='codex',provider='codex',delivery_mode=CrashAdapter.name,message='spawn crash',task_id='TASK-1',reason=e['reason'],metadata={'task_generation':1,'workspace_path':str(Path(sys.argv[1]).parent),'status_root':str(Path(sys.argv[1]).parents[1])}); "
            "supervisor._run_reserved_runtime_phase(c,'process_queue',lambda scratch: supervisor.start_worker_for_request(c,scratch,r,dispatch_event=e,queue_event_id=e['event_id'],attempt_count=1,event_id_for_log=e['event_id'])[0])",
            expected_returncode=73,
        )
        worker_pid = int(pid_path.read_text(encoding="utf-8"))
        self.addCleanup(self._kill_process_group, worker_pid)
        self.assertTrue(supervisor.pid_is_alive(worker_pid))
        crashed_state = runtime_state.load_runtime_state(self.config)
        reservation = crashed_state["supervisor"]["runtime_phase_reservations"][
            "process_queue"
        ]
        self.assertIn("launch_intent", reservation)
        self.assertNotIn("launch_receipt", reservation)
        self.assertEqual(crashed_state["workers"], {})

        self._child(
            "import json,sys; from pathlib import Path; import supervisor; "
            "c=json.loads(Path(sys.argv[1]).read_text()); "
            "assert supervisor._recover_runtime_phase_reservation(c,'process_queue') is True",
            expected_returncode=0,
        )
        recovered = runtime_state.load_runtime_state(self.config)
        self.assertNotIn(
            "process_queue",
            recovered.get("supervisor", {}).get("runtime_phase_reservations", {}),
        )
        self.assertEqual(set(recovered["workers"]), {"run-spawn-crash"})
        worker = recovered["workers"]["run-spawn-crash"]
        self.assertEqual(worker["pid"], worker_pid)
        self.assertEqual(worker["status"], "running")
        self.assertEqual(
            recovered["queue"]["events"]["evt-spawn-crash"]["run_id"],
            "run-spawn-crash",
        )

        # A further restart has no reservation to replay and cannot create a
        # second generation or queue lease.
        self._child(
            "import json,sys; from pathlib import Path; import supervisor; "
            "c=json.loads(Path(sys.argv[1]).read_text()); "
            "assert supervisor._recover_runtime_phase_reservation(c,'process_queue') is None",
            expected_returncode=0,
        )
        replayed = runtime_state.load_runtime_state(self.config)
        self.assertEqual(set(replayed["workers"]), {"run-spawn-crash"})

    def test_exact_command_runtime_entrypoint_reports_exact_live_identity(self) -> None:
        """Run the real entrypoint and verify its complete process identity."""

        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.command_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        executable = str(Path(sys.executable).resolve())
        supervisor_command = [
            executable,
            "-u",
            "-B",
            str(self.command_root / ".orchestrator" / "supervisor.py"),
            "--config",
            str(self.config_path),
            "--quiet",
        ]
        self.config["ready_dispatcher"]["enabled"] = False
        for agent in self.config["agents"].values():
            agent["adapter"] = "codex"
        self.config["supervisor"] = {"poll_interval_seconds": 5}
        self.config["watchdog"] = {"supervisor_command": supervisor_command}
        self.config_path.write_text(
            json.dumps(self.config, sort_keys=True) + "\n", encoding="utf-8"
        )
        # Keep the canonical task fixture intact and disable dispatch.  The
        # entrypoint test must not evade TaskStore's nonterminal-drop gate just
        # to create an idle scheduler.
        runtime_state.save_runtime_state(self.config, runtime_state.default_state())

        environment = os.environ.copy()
        for leaked_env in ("ORCH_RUNNER_STATUS_PATH", "ORCH_HEARTBEAT_PATH"):
            environment.pop(leaked_env, None)
        environment.update(
            {
                "PANTHEON_COMMAND_ROOT": str(self.command_root),
                "PANTHEON_COMMAND_RUNTIME_SHA": head,
                "PANTHEON_COMMAND_REMOTE": "ajoe734/pantheon",
                "PANTHEON_COMMAND_BASE_REF": "origin/dev",
                "PANTHEON_STATUS_ROOT": str(self.status_root),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        process = subprocess.Popen(
            supervisor_command,
            cwd=self.command_root,
            env=environment,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.processes.append(process)

        report: dict[str, object] | None = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = (process.stdout.read() if process.stdout else b"").decode(
                    "utf-8", errors="replace"
                )
                self.fail(
                    f"exact supervisor entrypoint exited {process.returncode}: {output}"
                )
            candidate = supervisor_runtime_health.evaluate_runtime_health(
                self.command_root,
                config_path_arg=self.config_path,
                max_heartbeat_age=30,
                max_cycle_elapsed=30,
                expected_command_root=self.command_root,
                expected_source_commit=head,
            )
            if (
                candidate["dimensions"]["identity"]["healthy"]
                and candidate["dimensions"]["liveness"]["healthy"]
            ):
                report = candidate
                break
            time.sleep(0.1)

        self.assertIsNotNone(report, "exact runtime identity never became healthy")
        assert report is not None
        self.assertEqual(report["identity"]["command_root"], str(self.command_root))
        self.assertEqual(report["identity"]["source_commit"], head)
        self.assertEqual(report["supervisor"]["pid"], process.pid)
        self.assertTrue(report["supervisor"]["lock_held"])

        # Exercise the legacy mutable-checkout launcher while the exact owner
        # holds the canonical lock. It must fail at entry instead of relying
        # on the incumbent lock to hide a second launch path.
        legacy = subprocess.run(
            [
                str(REPOSITORY_ROOT / "scripts" / "run-supervisor.sh"),
                "--config",
                str(self.config_path),
                "--quiet",
            ],
            cwd=REPOSITORY_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(legacy.returncode, 0, legacy.stdout + legacy.stderr)
        self.assertIn("promoted live config is owned", legacy.stderr)
        self.assertIsNone(process.poll())
        pid_path = Path(self.config["paths"]["state_file"]).parent / "supervisor.pid"
        self.assertEqual(int(pid_path.read_text(encoding="utf-8").strip()), process.pid)

        # The same refusal must hold when no exact owner exists. It occurs
        # before singleton/PID/runtime-state mutation, so absence of an
        # incumbent can never promote the mutable checkout by accident.
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
        pid_path.unlink(missing_ok=True)
        state_path = Path(self.config["paths"]["state_file"])
        state_before = state_path.read_bytes()
        legacy_without_owner = subprocess.run(
            [
                str(REPOSITORY_ROOT / "scripts" / "run-supervisor.sh"),
                "--config",
                str(self.config_path),
                "--quiet",
            ],
            cwd=REPOSITORY_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(
            legacy_without_owner.returncode,
            0,
            legacy_without_owner.stdout + legacy_without_owner.stderr,
        )
        self.assertIn("promoted live config is owned", legacy_without_owner.stderr)
        self.assertFalse(pid_path.exists())
        self.assertEqual(state_path.read_bytes(), state_before)


class SupervisorRecoveryCommitProcessE2ETests(unittest.TestCase):
    """Real-subprocess regressions for reserved-phase recovery receipt commits."""

    def setUp(self) -> None:
        env_patch = mock.patch.dict(
            os.environ,
            {k: v for k, v in os.environ.items() if not k.startswith("PANTHEON_")},
            clear=True,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._all_spawned_processes: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self._cleanup_all_spawned_processes)
        ProcessE2EAdapter.processes = []

    def _terminate_and_reap(self, processes: list[subprocess.Popen[bytes]]) -> None:
        for process in processes:
            try:
                if supervisor.pid_is_alive(process.pid):
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except (ChildProcessError, subprocess.TimeoutExpired):
                pass
        for process in processes:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if process.poll() is not None and not supervisor.pid_is_alive(
                    process.pid
                ):
                    break
                time.sleep(0.05)
            self.assertIsNotNone(
                process.poll(),
                f"spawned process pid={process.pid} was not reaped",
            )
            self.assertFalse(
                supervisor.pid_is_alive(process.pid),
                f"spawned process pid={process.pid} survived test cleanup",
            )

    def _cleanup_all_spawned_processes(self) -> None:
        self._terminate_and_reap(self._all_spawned_processes)

    @contextlib.contextmanager
    def _case_env(self):
        saved_attrs = {
            name: getattr(self, name)
            for name in (
                "temp",
                "root",
                "config",
                "event_log",
                "status_file",
                "state_file",
                "log_path",
                "approval_queue_file",
                "evidence_dir",
            )
            if hasattr(self, name)
        }
        temp = tempfile.TemporaryDirectory()
        case_processes: list[subprocess.Popen[bytes]] = []
        try:
            temp_root = Path(temp.name)
            root = temp_root / "status"
            (root / ".orchestrator").mkdir(parents=True)
            (root / "ai-task-archive" / "tasks").mkdir(parents=True)
            (root / "ai-task-archive" / "index.json").write_text(
                "{}\n", encoding="utf-8"
            )
            (temp_root / "runtime").mkdir()
            config = config_fixture(root)
            config["worker_reassignment"]["owner_fallbacks"] = {}
            config["worker_reassignment"]["reviewer_fallbacks"] = {}
            config["ready_dispatcher"] = {
                **dict(config.get("ready_dispatcher") or {}),
                "max_dispatches_per_tick": 10,
            }
            config["agents"]["codex"]["max_parallel"] = 2
            config["agents"]["codex2"]["max_parallel"] = 2
            event_log = temp_root / "runtime" / "tasks.jsonl"
            config["task_state_store"] = {
                "mode": "authoritative",
                "event_log": str(event_log),
            }
            status_file = Path(config["paths"]["status_file"])
            state_file = Path(config["paths"]["state_file"])
            log_path = Path(config["paths"]["activity_log"])
            log_path.touch()
            approval_queue_file = root / ".orchestrator" / "approval-queue.json"
            approval_queue_file.write_text(
                '{"pending": [], "history": []}\n', encoding="utf-8"
            )
            config["paths"]["approval_queue"] = str(approval_queue_file)
            evidence_dir = temp_root / "evidence"
            evidence_dir.mkdir(parents=True, exist_ok=True)
            config["paths"]["evidence_dir"] = str(evidence_dir)

            self.temp = temp
            self.root = root
            self.config = config
            self.event_log = event_log
            self.status_file = status_file
            self.state_file = state_file
            self.log_path = log_path
            self.approval_queue_file = approval_queue_file
            self.evidence_dir = evidence_dir

            self._seed_canonical({"tasks": [], "blockers": [], "handoffs": []})
            state = runtime_state.default_state()
            state["delivery_health"] = healthy_delivery_health(self.config)
            state["delivery_health"]["authority"] = {
                "topology_fingerprint": supervisor._delivery_health_topology_fingerprint(
                    self.config
                )
            }
            state.setdefault("supervisor", {})["command_runtime_health"] = {
                "healthy": True,
                "checked_at": supervisor.utc_now(),
                "reason": "healthy",
                "error": None,
            }
            self.state_file.write_text(json.dumps(state), encoding="utf-8")
            yield case_processes
        finally:
            try:
                self._terminate_and_reap(case_processes)
            finally:
                for name in (
                    "temp",
                    "root",
                    "config",
                    "event_log",
                    "status_file",
                    "state_file",
                    "log_path",
                    "approval_queue_file",
                    "evidence_dir",
                ):
                    if name in saved_attrs:
                        setattr(self, name, saved_attrs[name])
                    elif hasattr(self, name):
                        delattr(self, name)
                temp.cleanup()

    def _seed_canonical(self, status_payload: dict[str, object]) -> None:
        test_supervisor.SupervisorRecoveryDispatchCostTests._seed_canonical(self, status_payload)  # type: ignore[arg-type]

    def _seed_restored_workers(
        self, specs: list[tuple[str, str, str, str]]
    ) -> None:
        test_supervisor.SupervisorRecoveryDispatchCostTests._seed_restored_workers(self, specs)  # type: ignore[arg-type]

    def _read_activity_events(self) -> list[dict[str, object]]:
        return test_supervisor.SupervisorRecoveryDispatchCostTests._read_activity_events(self)  # type: ignore[arg-type]

    def _run_cycle_patches(self, *, fail_batch_sync: bool = False):
        return test_supervisor.SupervisorRecoveryDispatchCostTests._run_cycle_patches(self, fail_batch_sync=fail_batch_sync)  # type: ignore[arg-type]

    def _assert_process_dead(self, process: subprocess.Popen[bytes]) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not supervisor.pid_is_alive(process.pid):
                break
            time.sleep(0.05)
        self.assertFalse(
            supervisor.pid_is_alive(process.pid),
            f"uncommitted process pid={process.pid} survived discarded CAS phase",
        )

    def _adapter_factory(self, case_processes: list[subprocess.Popen[bytes]]):
        all_processes = self._all_spawned_processes

        class _ScopedProcessE2EAdapter(ProcessE2EAdapter):
            def deliver(self, request: DeliveryRequest) -> DeliveryResult:
                before = len(ProcessE2EAdapter.processes)
                result = super().deliver(request)
                for proc in ProcessE2EAdapter.processes[before:]:
                    case_processes.append(proc)
                    all_processes.append(proc)
                return result

        return lambda *_args, **kwargs: _ScopedProcessE2EAdapter(
            config=kwargs.get("config", self.config),
            provider_capabilities=kwargs.get("provider_capabilities") or {},
        )

    def test_reserved_process_queue_cas_conflict_binds_recovery_receipt_only_to_committed_worker(
        self,
    ) -> None:
        matrix = [
            (
                "1_task",
                [("TASK-R1", "Codex", "Codex2", "in_progress")],
            ),
            (
                "2_tasks",
                [
                    ("TASK-R1", "Codex", "Codex2", "in_progress"),
                    ("TASK-R2", "Codex2", "Codex", "todo"),
                ],
            ),
        ]
        for label, specs in matrix:
            for conflict_rounds in (0, 1, 2):
                with (
                    self.subTest(case=label, conflict_rounds=conflict_rounds),
                    self._case_env() as case_processes,
                ):
                    self._seed_restored_workers(specs)
                    stack, fake_drain, fake_batch = self._run_cycle_patches()
                    discarded_run_ids: list[str] = []
                    with (
                        stack,
                        mock.patch.object(
                            supervisor,
                            "build_adapter",
                            side_effect=self._adapter_factory(case_processes),
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_status_pipeline",
                            side_effect=fake_drain,
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_dispatched_task_status_batch",
                            side_effect=fake_batch,
                        ),
                    ):
                        for round_idx in range(conflict_rounds):
                            before_procs = len(case_processes)

                            def _launch_then_conflict(
                                scratch: dict[str, object],
                                *,
                                _round: int = round_idx,
                            ) -> bool:
                                launched = supervisor.process_queue(
                                    self.config, scratch
                                )
                                self.assertTrue(launched)
                                with runtime_state.runtime_state_update(
                                    self.config
                                ) as current:
                                    current.setdefault("supervisor", {})[
                                        "last_heartbeat_at"
                                    ] = f"2026-12-31T04:05:0{_round}Z"
                                return launched

                            committed = supervisor._run_reserved_runtime_phase(
                                self.config,
                                "process_queue",
                                _launch_then_conflict,
                            )
                            self.assertFalse(committed)

                            round_procs = case_processes[before_procs:]
                            self.assertEqual(len(round_procs), 1)
                            discarded_proc = round_procs[0]
                            discarded_run_id = f"replacement-{discarded_proc.pid}"
                            discarded_run_ids.append(discarded_run_id)
                            self._assert_process_dead(discarded_proc)

                            rt_after_discard = runtime_state.load_runtime_state(
                                self.config
                            )
                            self.assertNotIn(
                                discarded_run_id,
                                rt_after_discard.get("workers") or {},
                            )
                            self.assertNotIn(
                                "process_queue",
                                (rt_after_discard.get("supervisor") or {}).get(
                                    "runtime_phase_reservations"
                                )
                                or {},
                            )
                            for q_rec in (
                                (rt_after_discard.get("queue") or {}).get("events")
                                or {}
                            ).values():
                                self.assertNotEqual(q_rec.get("status"), "started")
                                self.assertNotEqual(
                                    q_rec.get("run_id"), discarded_run_id
                                )
                            for r_rcpt in (
                                rt_after_discard.get(
                                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                                )
                                or {}
                            ).values():
                                self.assertNotEqual(
                                    r_rcpt.get("runtime_status"), "materialized"
                                )
                                r_rep = r_rcpt.get("replacement") or {}
                                self.assertFalse(r_rep.get("worker_run_id"))
                                self.assertFalse(r_rep.get("queue_event_id"))

                            canonical_after_discard = supervisor.load_status(
                                self.config
                            )
                            self.assertIn(
                                canonical_after_discard.get(
                                    "status_activity_outbox"
                                ),
                                (None, {}, []),
                            )
                            for task in canonical_after_discard["tasks"]:
                                rcpt_id = task[supervisor.WORKER_RECOVERY_TASK_KEY][
                                    "receipt_id"
                                ]
                                self.assertEqual(
                                    task[supervisor.WORKER_RECOVERY_TASK_KEY][
                                        "status"
                                    ],
                                    "reassigned",
                                    f"round {round_idx}: task pointer prematurely left reassigned",
                                )
                                rcpt = canonical_after_discard[
                                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                                ][rcpt_id]
                                self.assertEqual(
                                    rcpt["status"],
                                    "reassigned",
                                    f"round {round_idx}: canonical receipt prematurely materialized for {discarded_run_id}",
                                )
                                rep = rcpt.get("replacement") or {}
                                self.assertFalse(rep.get("worker_run_id"))
                                self.assertFalse(rep.get("queue_event_id"))

                            events = self._read_activity_events()
                            cas_events = [
                                ev
                                for ev in events
                                if ev.get("type") == "runtime_phase_cas_conflict"
                            ]
                            self.assertEqual(len(cas_events), round_idx + 1)
                            for ev in events:
                                if ev.get("type") in {
                                    "worker_started",
                                    "worker_lost_lease_recovery_materialized",
                                }:
                                    ev_rep = (
                                        (ev.get("worker_recovery_receipt") or {}).get(
                                            "replacement"
                                        )
                                        or {}
                                    )
                                    self.assertNotEqual(
                                        ev.get("worker_run_id"), discarded_run_id
                                    )
                                    self.assertNotEqual(
                                        ev_rep.get("worker_run_id"), discarded_run_id
                                    )

                        # Winning reserved phase(s): one per task.
                        for _ in specs:
                            outcome: dict[str, bool] = {}
                            self.assertTrue(
                                supervisor._run_reserved_runtime_phase(
                                    self.config,
                                    "process_queue",
                                    lambda scratch: supervisor.process_queue(
                                        self.config,
                                        scratch,
                                        delivery_outcome=outcome,
                                    ),
                                )
                            )
                            self.assertTrue(outcome.get("launched"))

                        rt_final = runtime_state.load_runtime_state(self.config)
                        status_final = supervisor.load_status(self.config)
                        self.assertIn(
                            status_final.get("status_activity_outbox"),
                            (None, {}, []),
                        )
                        events_final = self._read_activity_events()
                        expected_task_ids = {s[0] for s in specs}
                        self.assertEqual(len(rt_final["workers"]), len(specs))

                        for index, (task_id, owner, reviewer, _orig_status) in enumerate(
                            specs, start=1
                        ):
                            event_id = f"evt-restore-{index}"
                            receipt_id = f"rcpt-{task_id}"
                            matching_workers = [
                                w
                                for w in rt_final["workers"].values()
                                if w.get("task_id") == task_id
                            ]
                            self.assertEqual(len(matching_workers), 1)
                            worker = matching_workers[0]
                            live_run_id = str(worker["run_id"])
                            self.assertNotIn(live_run_id, discarded_run_ids)
                            self.assertTrue(supervisor.pid_is_alive(worker["pid"]))
                            self.assertTrue(
                                supervisor.worker_process_generation_is_current(worker)
                            )

                            q_rec = rt_final["queue"]["events"][event_id]
                            self.assertEqual(q_rec["status"], "started")
                            self.assertEqual(q_rec["run_id"], live_run_id)
                            self.assertEqual(q_rec["lease_owner"], live_run_id)

                            task = next(
                                t
                                for t in status_final["tasks"]
                                if t["id"] == task_id
                            )
                            self.assertEqual(task["generation"], 1)
                            self.assertEqual(task["owner"], owner)
                            self.assertEqual(task["reviewer"], reviewer)
                            self.assertEqual(task["status"], "in_progress")
                            self.assertEqual(
                                task[supervisor.WORKER_RECOVERY_TASK_KEY]["status"],
                                "materialized",
                            )
                            self.assertEqual(
                                task[supervisor.WORKER_RECOVERY_TASK_KEY][
                                    "receipt_id"
                                ],
                                receipt_id,
                            )

                            c_rcpt = status_final[
                                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                            ][receipt_id]
                            self.assertEqual(c_rcpt["status"], "materialized")
                            self.assertEqual(
                                c_rcpt["replacement"]["worker_run_id"], live_run_id
                            )
                            self.assertEqual(
                                c_rcpt["replacement"]["queue_event_id"], event_id
                            )

                            r_rcpt = rt_final[
                                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                            ][receipt_id]
                            self.assertEqual(
                                r_rcpt.get("runtime_status"), "materialized"
                            )
                            self.assertEqual(
                                r_rcpt["replacement"]["worker_run_id"], live_run_id
                            )
                            self.assertEqual(
                                r_rcpt["replacement"]["queue_event_id"], event_id
                            )

                            started_evs = [
                                ev
                                for ev in events_final
                                if ev.get("type") == "worker_started"
                                and ev.get("task_id") == task_id
                            ]
                            self.assertEqual(len(started_evs), 1)
                            self.assertEqual(
                                started_evs[0].get("worker_run_id"), live_run_id
                            )
                            self.assertEqual(
                                started_evs[0].get("queue_event_id"), event_id
                            )

                            mat_evs = [
                                ev
                                for ev in events_final
                                if ev.get("type")
                                == "worker_lost_lease_recovery_materialized"
                                and ev.get("recovery_receipt_id") == receipt_id
                            ]
                            self.assertEqual(len(mat_evs), 1)
                            mat_rep = (
                                (mat_evs[0].get("worker_recovery_receipt") or {}).get(
                                    "replacement"
                                )
                                or {}
                            )
                            self.assertEqual(
                                mat_rep.get("worker_run_id"), live_run_id
                            )
                            self.assertEqual(
                                mat_rep.get("queue_event_id"), event_id
                            )

                        # Re-entry, restart/backfill idempotency, and mismatch refusal.
                        supervisor.reconcile_pending_worker_recoveries(
                            self.config, rt_final
                        )
                        outcome_extra: dict[str, bool] = {}
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config,
                                scratch,
                                delivery_outcome=outcome_extra,
                            ),
                        )
                        self.assertFalse(outcome_extra.get("launched", False))
                        rt_replayed = runtime_state.load_runtime_state(self.config)
                        self.assertEqual(
                            set(rt_replayed["workers"]), set(rt_final["workers"])
                        )
                        self.assertEqual(
                            {w["task_id"] for w in rt_replayed["workers"].values()},
                            expected_task_ids,
                        )
                        events_replayed = self._read_activity_events()
                        self.assertEqual(
                            len(
                                [
                                    ev
                                    for ev in events_replayed
                                    if ev.get("type") == "worker_started"
                                ]
                            ),
                            len(specs),
                        )
                        self.assertEqual(
                            len(
                                [
                                    ev
                                    for ev in events_replayed
                                    if ev.get("type")
                                    == "worker_lost_lease_recovery_materialized"
                                ]
                            ),
                            len(specs),
                        )

                        # Same identity is idempotent; different identity is refused.
                        task_id, _o, _r, _st = specs[0]
                        receipt_id = f"rcpt-{task_id}"
                        live_run_id = rt_final["queue"]["events"]["evt-restore-1"][
                            "run_id"
                        ]
                        self.assertTrue(
                            supervisor.mark_worker_recovery_materialized(
                                self.config,
                                receipt_id=receipt_id,
                                task_id=task_id,
                                task_generation=1,
                                queue_event_id="evt-restore-1",
                                worker_run_id=live_run_id,
                            )
                        )
                        self.assertIn(
                            supervisor.load_status(self.config).get(
                                "status_activity_outbox"
                            ),
                            (None, {}, []),
                        )
                        self.assertFalse(
                            supervisor.mark_worker_recovery_materialized(
                                self.config,
                                receipt_id=receipt_id,
                                task_id=task_id,
                                task_generation=1,
                                queue_event_id="evt-restore-1",
                                worker_run_id="replacement-wrong-run",
                            )
                        )
                        self.assertFalse(
                            supervisor.mark_worker_recovery_materialized(
                                self.config,
                                receipt_id=receipt_id,
                                task_id=task_id,
                                task_generation=1,
                                queue_event_id="evt-wrong-queue",
                                worker_run_id=live_run_id,
                            )
                        )
                        self.assertFalse(
                            supervisor.mark_worker_recovery_materialized(
                                self.config,
                                receipt_id=receipt_id,
                                task_id=task_id,
                                task_generation=2,
                                queue_event_id="evt-restore-1",
                                worker_run_id=live_run_id,
                            )
                        )
                        self.assertEqual(
                            supervisor.load_status(self.config)[
                                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                            ][receipt_id]["replacement"]["worker_run_id"],
                            live_run_id,
                        )
                        self.assertFalse(
                            supervisor._apply_runtime_worker_recovery_materialized(
                                rt_replayed,
                                receipt_id=receipt_id,
                                task_id=task_id,
                                task_generation=1,
                                queue_event_id="evt-restore-1",
                                worker_run_id="replacement-wrong-run",
                            )
                        )
                        self.assertEqual(
                            rt_replayed[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                                receipt_id
                            ]["replacement"]["worker_run_id"],
                            live_run_id,
                        )

    def test_reserved_recovery_crash_adoption_materializes_receipt_once_for_restart_and_promotion(
        self,
    ) -> None:
        # Sub-case A: restart adoption after reserved-phase exception with durable launch_receipt.
        with self._case_env() as case_processes:
            self._seed_restored_workers(
                [("TASK-CRASH-A", "Codex", "Codex2", "in_progress")]
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                def _launch_then_crash(scratch: dict[str, object]) -> bool:
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    raise RuntimeError("simulated crash after launch receipt")

                with self.assertRaisesRegex(
                    RuntimeError, "simulated crash after launch receipt"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config, "process_queue", _launch_then_crash
                    )

                crashed_proc = case_processes[-1]
                crashed_run_id = f"replacement-{crashed_proc.pid}"
                self.assertTrue(supervisor.pid_is_alive(crashed_proc.pid))
                crashed_rt = runtime_state.load_runtime_state(self.config)
                reservation = crashed_rt["supervisor"]["runtime_phase_reservations"][
                    "process_queue"
                ]
                self.assertIn("launch_receipt", reservation)
                self.assertEqual(
                    supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-CRASH-A"]["status"],
                    "reassigned",
                )

                self.assertTrue(
                    supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=False,
                    )
                )
                adopted_rt = runtime_state.load_runtime_state(self.config)
                self.assertIn(crashed_run_id, adopted_rt["workers"])
                self.assertEqual(
                    adopted_rt["queue"]["events"]["evt-restore-1"]["run_id"],
                    crashed_run_id,
                )
                self.assertEqual(
                    adopted_rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-A"
                    ]["runtime_status"],
                    "materialized",
                )
                adopted_status = supervisor.load_status(self.config)
                self.assertEqual(
                    adopted_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-A"
                    ]["status"],
                    "materialized",
                )
                self.assertEqual(
                    adopted_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-A"
                    ]["replacement"]["worker_run_id"],
                    crashed_run_id,
                )
                self.assertEqual(
                    adopted_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-A"
                    ]["replacement"]["queue_event_id"],
                    "evt-restore-1",
                )
                self.assertIsNone(
                    supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=False,
                    )
                )
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                replay_outcome: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=replay_outcome
                    ),
                )
                self.assertFalse(replay_outcome.get("launched", False))
                self.assertEqual(len(case_processes), 1)
                self.assertEqual(
                    len(
                        [
                            ev
                            for ev in self._read_activity_events()
                            if ev.get("type")
                            == "worker_lost_lease_recovery_materialized"
                        ]
                    ),
                    1,
                )

        # Sub-case B: promotion-drain locked adoption with runtime_admission_locked=True.
        with self._case_env() as case_processes:
            self._seed_restored_workers(
                [("TASK-CRASH-B", "Codex", "Codex2", "in_progress")]
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                def _launch_then_crash_b(scratch: dict[str, object]) -> bool:
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    raise RuntimeError("simulated crash before promotion drain")

                with self.assertRaisesRegex(
                    RuntimeError, "simulated crash before promotion drain"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config, "process_queue", _launch_then_crash_b
                    )

                promo_proc = case_processes[-1]
                promo_run_id = f"replacement-{promo_proc.pid}"
                self.assertTrue(supervisor.pid_is_alive(promo_proc.pid))
                self.assertEqual(
                    supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-CRASH-B"]["status"],
                    "reassigned",
                )

                collected_syncs: list[
                    tuple[dict[str, object], str | None, str | None]
                ] = []
                with (
                    supervisor.runtime_state_lock(self.config),
                    supervisor.deferred_dispatch_status_syncs(collected_syncs),
                ):
                    self.assertTrue(
                        supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=True,
                        )
                    )
                promo_rt = runtime_state.load_runtime_state(self.config)
                self.assertIn(promo_run_id, promo_rt["workers"])
                self.assertEqual(
                    promo_rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-B"
                    ]["runtime_status"],
                    "materialized",
                )
                promo_status = supervisor.load_status(self.config)
                self.assertEqual(
                    promo_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-B"
                    ]["status"],
                    "materialized",
                )
                self.assertEqual(
                    promo_status[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-CRASH-B"
                    ]["replacement"]["worker_run_id"],
                    promo_run_id,
                )
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                replay_outcome_b: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=replay_outcome_b
                    ),
                )
                self.assertFalse(replay_outcome_b.get("launched", False))
                self.assertEqual(len(case_processes), 1)
                self.assertIn(
                    supervisor.load_status(self.config).get("status_activity_outbox"),
                    (None, {}, []),
                )

        # Sub-case C: pre-existing mismatched canonical receipt is preserved, not overwritten.
        with self._case_env():
            self._seed_restored_workers(
                [("TASK-MISMATCH", "Codex", "Codex2", "in_progress")]
            )
            seeded = supervisor.load_status(self.config)
            rcpt = seeded[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                "rcpt-TASK-MISMATCH"
            ]
            rcpt["status"] = "materialized"
            rcpt["replacement"]["worker_run_id"] = "prior-run-other"
            rcpt["replacement"]["queue_event_id"] = "evt-restore-1"
            seeded["tasks"][0][supervisor.WORKER_RECOVERY_TASK_KEY]["status"] = (
                "materialized"
            )
            self._seed_canonical(seeded)
            self.assertFalse(
                supervisor.mark_worker_recovery_materialized(
                    self.config,
                    receipt_id="rcpt-TASK-MISMATCH",
                    task_id="TASK-MISMATCH",
                    task_generation=1,
                    queue_event_id="evt-restore-1",
                    worker_run_id="replacement-new-run",
                )
            )
            preserved = supervisor.load_status(self.config)[
                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
            ]["rcpt-TASK-MISMATCH"]
            self.assertEqual(
                preserved["replacement"]["worker_run_id"], "prior-run-other"
            )

    def test_recovery_conflict_preserves_existing_binding_across_normal_restart_promotion_and_replay(
        self,
    ) -> None:
        # Scenario 1 & 2: crash after launch_receipt, mutate runtime receipt before adoption.
        for mode_label, locked in (("restart", False), ("promotion", True)):
            for conflict_kind in ("actor_mismatch", "prior_worker"):
                with (
                    self.subTest(
                        phase="crash_adopt",
                        mode=mode_label,
                        conflict=conflict_kind,
                    ),
                    self._case_env() as case_processes,
                ):
                    task_id = f"TASK-CONF-{mode_label.upper()}"
                    receipt_id = f"rcpt-{task_id}"
                    self._seed_restored_workers(
                        [(task_id, "Codex", "Codex2", "in_progress")]
                    )
                    stack, fake_drain, fake_batch = self._run_cycle_patches()
                    with (
                        stack,
                        mock.patch.object(
                            supervisor,
                            "build_adapter",
                            side_effect=self._adapter_factory(case_processes),
                        ),
                        mock.patch.object(
                            supervisor, "sync_status_pipeline", side_effect=fake_drain
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_dispatched_task_status_batch",
                            side_effect=fake_batch,
                        ),
                    ):
                        def _launch_then_crash(scratch: dict[str, object]) -> bool:
                            self.assertTrue(
                                supervisor.process_queue(self.config, scratch)
                            )
                            raise RuntimeError("simulated crash before adoption")

                        with self.assertRaisesRegex(
                            RuntimeError, "simulated crash before adoption"
                        ):
                            supervisor._run_reserved_runtime_phase(
                                self.config, "process_queue", _launch_then_crash
                            )

                        self.assertEqual(len(case_processes), 1)
                        with runtime_state.runtime_state_update(self.config) as rt:
                            r_rcpt = rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                                receipt_id
                            ]
                            if conflict_kind == "actor_mismatch":
                                r_rcpt["replacement"]["agent"] = "Codex2"
                                r_rcpt["replacement"]["owner"] = "Codex2"
                                r_rcpt["replacement"]["reviewer"] = "Codex"
                            else:
                                r_rcpt["runtime_status"] = "materialized"
                                r_rcpt["replacement"]["queue_event_id"] = (
                                    "evt-restore-1"
                                )
                                r_rcpt["replacement"]["worker_run_id"] = (
                                    "prior-worker"
                                )

                        if locked:
                            collected: list[
                                tuple[dict[str, object], str | None, str | None]
                            ] = []
                            with (
                                supervisor.runtime_state_lock(self.config),
                                supervisor.deferred_dispatch_status_syncs(collected),
                            ):
                                adopted = supervisor._recover_runtime_phase_reservation(
                                    self.config,
                                    "process_queue",
                                    runtime_admission_locked=True,
                                )
                        else:
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=False,
                            )
                        self.assertFalse(adopted)

                        rt_after = runtime_state.load_runtime_state(self.config)
                        self.assertIn(
                            "process_queue",
                            (rt_after.get("supervisor") or {}).get(
                                "runtime_phase_reservations"
                            )
                            or {},
                        )
                        c_after = supervisor.load_status(self.config)[
                            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                        ][receipt_id]
                        self.assertEqual(c_after["status"], "reassigned")
                        self.assertFalse(
                            (c_after.get("replacement") or {}).get("worker_run_id")
                        )

                        # Replay reconcile_pending_worker_recoveries & process_queue on disk.
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "reconcile_pending_worker_recoveries",
                            lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                                self.config, scratch
                            ),
                        )
                        replay_outcome: dict[str, bool] = {}
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=replay_outcome
                            ),
                        )
                        self.assertFalse(replay_outcome.get("launched", False))
                        self.assertEqual(len(case_processes), 1)

                        rt_disk = runtime_state.load_runtime_state(self.config)
                        r_disk = rt_disk[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            receipt_id
                        ]
                        c_disk = supervisor.load_status(self.config)[
                            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                        ][receipt_id]
                        self.assertEqual(c_disk["status"], "reassigned")
                        self.assertEqual(
                            c_disk["replacement"]["owner"], "Codex"
                        )
                        self.assertEqual(
                            c_disk["replacement"]["reviewer"], "Codex2"
                        )
                        self.assertFalse(
                            (c_disk.get("replacement") or {}).get("worker_run_id")
                        )
                        if conflict_kind == "actor_mismatch":
                            self.assertNotEqual(
                                r_disk.get("runtime_status"), "materialized"
                            )
                            self.assertEqual(
                                r_disk["replacement"]["agent"], "Codex2"
                            )
                            self.assertEqual(
                                r_disk["replacement"]["owner"], "Codex2"
                            )
                            self.assertEqual(
                                r_disk["replacement"]["reviewer"], "Codex"
                            )
                            self.assertFalse(
                                (r_disk.get("replacement") or {}).get("worker_run_id")
                            )
                        else:
                            self.assertEqual(
                                r_disk.get("runtime_status"), "materialized"
                            )
                            self.assertEqual(
                                r_disk["replacement"]["worker_run_id"],
                                "prior-worker",
                            )
                            self.assertEqual(
                                r_disk["replacement"]["queue_event_id"],
                                "evt-restore-1",
                            )

        # Scenario 3: normal non-crash process_queue + reconcile with pre-existing runtime conflict.
        for conflict_kind in ("actor_mismatch", "prior_worker"):
            with (
                self.subTest(phase="normal_dispatch", conflict=conflict_kind),
                self._case_env() as case_processes,
            ):
                task_id = "TASK-NORM-CONF"
                receipt_id = f"rcpt-{task_id}"
                self._seed_restored_workers(
                    [(task_id, "Codex", "Codex2", "in_progress")]
                )
                with runtime_state.runtime_state_update(self.config) as rt:
                    r_rcpt = rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][receipt_id]
                    if conflict_kind == "actor_mismatch":
                        r_rcpt["replacement"]["agent"] = "Codex2"
                        r_rcpt["replacement"]["owner"] = "Codex2"
                        r_rcpt["replacement"]["reviewer"] = "Codex"
                    else:
                        r_rcpt["runtime_status"] = "materialized"
                        r_rcpt["replacement"]["queue_event_id"] = "evt-restore-1"
                        r_rcpt["replacement"]["worker_run_id"] = "prior-worker"

                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome: dict[str, bool] = {}
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch, delivery_outcome=outcome
                        ),
                    )
                    self.assertFalse(outcome.get("launched", False))
                    self.assertEqual(len(case_processes), 0)

                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "reconcile_pending_worker_recoveries",
                        lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                            self.config, scratch
                        ),
                    )
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch, delivery_outcome=outcome
                        ),
                    )
                    self.assertFalse(outcome.get("launched", False))
                    self.assertEqual(len(case_processes), 0)

                    rt_disk = runtime_state.load_runtime_state(self.config)
                    r_disk = rt_disk[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        receipt_id
                    ]
                    c_disk = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ][receipt_id]
                    self.assertEqual(c_disk["status"], "reassigned")
                    self.assertFalse(
                        (c_disk.get("replacement") or {}).get("worker_run_id")
                    )
                    if conflict_kind == "actor_mismatch":
                        self.assertEqual(r_disk["replacement"]["agent"], "Codex2")
                        self.assertEqual(r_disk["replacement"]["owner"], "Codex2")
                        self.assertEqual(r_disk["replacement"]["reviewer"], "Codex")
                    else:
                        self.assertEqual(
                            r_disk.get("runtime_status"), "materialized"
                        )
                        self.assertEqual(
                            r_disk["replacement"]["worker_run_id"], "prior-worker"
                        )

        # Scenario 4: mismatched worker/queue during reconcile_pending_worker_recoveries backfill.
        for conflict_kind in ("wrong_worker_agent", "conflicts_with_prior_worker"):
            with (
                self.subTest(phase="backfill_mismatch", conflict=conflict_kind),
                self._case_env() as case_processes,
            ):
                task_id = "TASK-BF-CONF"
                receipt_id = f"rcpt-{task_id}"
                self._seed_restored_workers(
                    [(task_id, "Codex", "Codex2", "in_progress")]
                )
                with runtime_state.runtime_state_update(self.config) as rt:
                    rt.setdefault("workers", {})["run-other"] = {
                        "run_id": "run-other",
                        "task_id": task_id,
                        "task_generation": 1,
                        "agent_id": (
                            "codex2"
                            if conflict_kind == "wrong_worker_agent"
                            else "codex"
                        ),
                        "provider": (
                            "codex2"
                            if conflict_kind == "wrong_worker_agent"
                            else "codex"
                        ),
                        "queue_event_id": "evt-restore-1",
                        "recovery_receipt_id": receipt_id,
                        "status": "running",
                        "pid": os.getpid(),
                        "lease_acquired_at": supervisor.utc_now(),
                        "lease_expires_at": supervisor.worker_lease_expiry(
                            self.config
                        ),
                    }
                    if conflict_kind == "conflicts_with_prior_worker":
                        r_rcpt = rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            receipt_id
                        ]
                        r_rcpt["runtime_status"] = "materialized"
                        r_rcpt["replacement"]["queue_event_id"] = "evt-restore-1"
                        r_rcpt["replacement"]["worker_run_id"] = "prior-worker"

                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "reconcile_pending_worker_recoveries",
                        lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                            self.config, scratch
                        ),
                    )
                    self.assertEqual(len(case_processes), 0)
                    c_disk = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ][receipt_id]
                    self.assertEqual(c_disk["status"], "reassigned")
                    self.assertFalse(
                        (c_disk.get("replacement") or {}).get("worker_run_id")
                    )
                    r_disk = runtime_state.load_runtime_state(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ][receipt_id]
                    if conflict_kind == "conflicts_with_prior_worker":
                        self.assertEqual(
                            r_disk.get("runtime_status"), "materialized"
                        )
                        self.assertEqual(
                            r_disk["replacement"]["worker_run_id"], "prior-worker"
                        )
                    else:
                        self.assertNotEqual(
                            r_disk.get("runtime_status"), "materialized"
                        )
                        self.assertFalse(
                            (r_disk.get("replacement") or {}).get("worker_run_id")
                        )

    def test_materialized_recovery_allows_subsequent_review_handoff_and_blocks_same_event_replay(
        self,
    ) -> None:
        for mode in ("planned_handoff", "legacy_queued_review_handoff"):
            with (
                self.subTest(mode=mode),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome: dict[str, bool] = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=outcome
                            ),
                        )
                    )
                    self.assertTrue(outcome.get("launched"))
                    self.assertEqual(len(case_processes), 1)
                    owner_proc = case_processes[0]
                    owner_run_id = f"replacement-{owner_proc.pid}"

                    # Finish owner work cleanly while retaining materialized recovery pointer.
                    self._terminate_and_reap([owner_proc])
                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt["workers"][owner_run_id]["status"] = "completed"
                        rt["queue"]["events"]["evt-restore-1"]["status"] = "completed"

                    status = supervisor.load_status(self.config)
                    task = next(t for t in status["tasks"] if t["id"] == "TASK-1")
                    self.assertEqual(
                        task[supervisor.WORKER_RECOVERY_TASK_KEY]["status"],
                        "materialized",
                    )
                    task["status"] = "review"
                    task["delivery_binding"] = test_supervisor.review_admission_binding()
                    self._seed_canonical(status)

                    rt_for_plan = runtime_state.load_runtime_state(self.config)
                    status_for_plan = supervisor.load_status(self.config)
                    plan = supervisor.build_dispatch_plan(
                        self.config,
                        rt_for_plan,
                        status_for_plan,
                        supervisor.queue_events(rt_for_plan),
                        live_total=0,
                    )
                    self.assertEqual(len(plan["events"]), 1)
                    planned_event = plan["events"][0]
                    self.assertEqual(
                        planned_event["reason"], supervisor.REASON_REVIEW_READY
                    )
                    self.assertEqual(planned_event["target_agent"], "Codex2")
                    if mode == "planned_handoff":
                        self.assertNotIn("recovery_receipt_id", planned_event)
                    self.assertEqual(
                        planned_event["task"][supervisor.WORKER_RECOVERY_TASK_KEY][
                            "receipt_id"
                        ],
                        "rcpt-TASK-1",
                    )
                    self.assertTrue(
                        supervisor.reserve_dispatch_plan(
                            self.config, rt_for_plan, plan
                        )
                    )
                    review_event_id = next(
                        eid
                        for eid in rt_for_plan["queue"]["events"]
                        if eid != "evt-restore-1"
                    )
                    if mode == "legacy_queued_review_handoff":
                        q_rec = rt_for_plan["queue"]["events"][review_event_id]
                        q_rec["recovery_receipt_id"] = "rcpt-TASK-1"
                        q_rec["intent"]["recovery_receipt_id"] = "rcpt-TASK-1"
                    runtime_state.save_runtime_state(self.config, rt_for_plan)

                    review_outcome: dict[str, bool] = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=review_outcome
                            ),
                        )
                    )
                    self.assertTrue(review_outcome.get("launched"))
                    self.assertEqual(len(case_processes), 2)
                    reviewer_proc = case_processes[1]
                    reviewer_run_id = f"replacement-{reviewer_proc.pid}"
                    self.assertTrue(supervisor.pid_is_alive(reviewer_proc.pid))

                    rt_after_review = runtime_state.load_runtime_state(self.config)
                    review_q = rt_after_review["queue"]["events"][review_event_id]
                    self.assertEqual(review_q["status"], "started")
                    self.assertEqual(review_q["run_id"], reviewer_run_id)
                    if mode == "legacy_queued_review_handoff":
                        self.assertIsNone(
                            rt_after_review["workers"][reviewer_run_id].get(
                                "recovery_receipt_id"
                            )
                        )
                    r_rcpt = rt_after_review[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    self.assertEqual(r_rcpt["runtime_status"], "materialized")
                    self.assertEqual(
                        r_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        r_rcpt["replacement"]["worker_run_id"], owner_run_id
                    )

                    c_rcpt = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_rcpt["status"], "materialized")
                    self.assertEqual(
                        c_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        c_rcpt["replacement"]["worker_run_id"], owner_run_id
                    )

                    if mode == "planned_handoff":
                        # Same-event replay must still be blocked.
                        self._terminate_and_reap([reviewer_proc])
                        with runtime_state.runtime_state_update(self.config) as rt:
                            rt["workers"][reviewer_run_id]["status"] = "completed"
                            rt["queue"]["events"][review_event_id]["status"] = (
                                "completed"
                            )
                            q_old = rt["queue"]["events"]["evt-restore-1"]
                            q_old["status"] = "queued"
                            q_old["run_id"] = None
                            q_old["lease_owner"] = None
                            q_old["recovery_receipt_id"] = "rcpt-TASK-1"
                        status_replay = supervisor.load_status(self.config)
                        task_replay = next(
                            t for t in status_replay["tasks"] if t["id"] == "TASK-1"
                        )
                        task_replay["status"] = "in_progress"
                        task_replay.pop("delivery_binding", None)
                        self._seed_canonical(status_replay)

                        replay_outcome: dict[str, bool] = {}
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=replay_outcome
                            ),
                        )
                        self.assertFalse(replay_outcome.get("launched", False))
                        self.assertEqual(len(case_processes), 2)
                        rt_final = runtime_state.load_runtime_state(self.config)
                        q_replayed = rt_final["queue"]["events"]["evt-restore-1"]
                        self.assertEqual(q_replayed["status"], "completed")
                        self.assertEqual(
                            q_replayed.get("skip_reason"),
                            "task_generation_changed_before_launch",
                        )
                        r_final = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]
                        self.assertEqual(r_final["runtime_status"], "materialized")
                        self.assertEqual(
                            r_final["replacement"]["queue_event_id"], "evt-restore-1"
                        )
                        self.assertEqual(
                            r_final["replacement"]["worker_run_id"], owner_run_id
                        )
                        c_final = supervisor.load_status(self.config)[
                            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                        ]["rcpt-TASK-1"]
                        self.assertEqual(c_final["status"], "materialized")
                        self.assertEqual(
                            c_final["replacement"]["queue_event_id"], "evt-restore-1"
                        )
                        self.assertEqual(
                            c_final["replacement"]["worker_run_id"], owner_run_id
                        )

    def test_runtime_status_and_receipt_status_both_materialized_preserved_without_redispatch(
        self,
    ) -> None:
        # Sub-case 1: reserved reconcile_pending_worker_recoveries + process_queue.
        with (
            self.subTest(phase="reconcile_and_process_queue"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            with runtime_state.runtime_state_update(self.config) as rt:
                r_rcpt = rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"]
                r_rcpt["status"] = "materialized"
                r_rcpt["runtime_status"] = "materialized"
                r_rcpt["replacement"]["queue_event_id"] = "evt-restore-1"
                r_rcpt["replacement"]["worker_run_id"] = "prior-worker"

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                outcome: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=outcome
                    ),
                )
                self.assertFalse(outcome.get("launched", False))
                self.assertEqual(len(case_processes), 0)

                r_after = runtime_state.load_runtime_state(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(r_after["status"], "materialized")
                self.assertEqual(r_after["runtime_status"], "materialized")
                self.assertEqual(
                    r_after["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    r_after["replacement"]["worker_run_id"], "prior-worker"
                )
                c_after = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_after["status"], "reassigned")
                self.assertFalse(
                    (c_after.get("replacement") or {}).get("worker_run_id")
                )
                self.assertFalse(
                    (c_after.get("replacement") or {}).get("queue_event_id")
                )

        # Sub-cases 2 & 3: crash adoption (restart and promotion) + replay.
        for mode_label, locked in (("restart", False), ("promotion", True)):
            with (
                self.subTest(phase=f"crash_adopt_{mode_label}"),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    def _launch_then_crash(scratch: dict[str, object]) -> bool:
                        self.assertTrue(supervisor.process_queue(self.config, scratch))
                        raise RuntimeError("simulated crash before adoption")

                    with self.assertRaisesRegex(
                        RuntimeError, "simulated crash before adoption"
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config, "process_queue", _launch_then_crash
                        )
                    self.assertEqual(len(case_processes), 1)

                    with runtime_state.runtime_state_update(self.config) as rt:
                        r_rcpt = rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]
                        r_rcpt["status"] = "materialized"
                        r_rcpt["runtime_status"] = "materialized"
                        r_rcpt["replacement"]["queue_event_id"] = "evt-restore-1"
                        r_rcpt["replacement"]["worker_run_id"] = "prior-worker"

                    if locked:
                        collected: list[
                            tuple[dict[str, object], str | None, str | None]
                        ] = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(collected),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                    else:
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=False,
                        )
                    self.assertFalse(adopted)

                    rt_after = runtime_state.load_runtime_state(self.config)
                    self.assertIn(
                        "process_queue",
                        (rt_after.get("supervisor") or {}).get(
                            "runtime_phase_reservations"
                        )
                        or {},
                    )
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "reconcile_pending_worker_recoveries",
                        lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                            self.config, scratch
                        ),
                    )
                    replay_outcome: dict[str, bool] = {}
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch, delivery_outcome=replay_outcome
                        ),
                    )
                    self.assertFalse(replay_outcome.get("launched", False))
                    self.assertEqual(len(case_processes), 1)

                    r_disk = runtime_state.load_runtime_state(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(r_disk["status"], "materialized")
                    self.assertEqual(r_disk["runtime_status"], "materialized")
                    self.assertEqual(
                        r_disk["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        r_disk["replacement"]["worker_run_id"], "prior-worker"
                    )

    def test_crash_adoption_refuses_foreign_persisted_worker_collision_for_restart_and_promotion(
        self,
    ) -> None:
        for mode_label, locked in (("restart", False), ("promotion", True)):
            with (
                self.subTest(mode=mode_label),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    def _launch_then_crash(scratch: dict[str, object]) -> bool:
                        self.assertTrue(supervisor.process_queue(self.config, scratch))
                        raise RuntimeError("simulated crash after launch receipt")

                    with self.assertRaisesRegex(
                        RuntimeError, "simulated crash after launch receipt"
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config, "process_queue", _launch_then_crash
                        )

                    self.assertEqual(len(case_processes), 1)
                    crashed_proc = case_processes[0]
                    crashed_run_id = f"replacement-{crashed_proc.pid}"

                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt.setdefault("queue", {}).setdefault("events", {})[
                            "evt-other"
                        ] = {
                            "event_id": "evt-other",
                            "status": "started",
                            "run_id": crashed_run_id,
                            "lease_owner": crashed_run_id,
                            "recovery_receipt_id": "other-rcpt",
                            "intent": {
                                "event_id": "evt-other",
                                "task_id": "OTHER",
                                "task_generation": 5,
                                "target_agent": "codex2",
                                "provider": "codex2",
                                "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                                "recovery_receipt_id": "other-rcpt",
                            },
                        }
                        rt.setdefault("workers", {})[crashed_run_id] = {
                            "run_id": crashed_run_id,
                            "task_id": "OTHER",
                            "task_generation": 5,
                            "agent_id": "codex2",
                            "logical_agent_id": "codex2",
                            "provider": "codex2",
                            "queue_event_id": "evt-other",
                            "recovery_receipt_id": "other-rcpt",
                            "status": "running",
                            "pid": crashed_proc.pid,
                            "lease_acquired_at": supervisor.utc_now(),
                            "lease_expires_at": supervisor.worker_lease_expiry(
                                self.config
                            ),
                        }

                    if locked:
                        collected: list[
                            tuple[dict[str, object], str | None, str | None]
                        ] = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(collected),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                    else:
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=False,
                        )
                    self.assertFalse(adopted)

                    rt_after = runtime_state.load_runtime_state(self.config)
                    self.assertIn(
                        "process_queue",
                        (rt_after.get("supervisor") or {}).get(
                            "runtime_phase_reservations"
                        )
                        or {},
                    )
                    foreign = rt_after["workers"][crashed_run_id]
                    self.assertEqual(foreign["task_id"], "OTHER")
                    self.assertEqual(foreign["task_generation"], 5)
                    self.assertEqual(foreign["agent_id"], "codex2")
                    self.assertEqual(foreign["recovery_receipt_id"], "other-rcpt")

                    q_after = rt_after["queue"]["events"]["evt-restore-1"]
                    self.assertEqual(q_after["status"], "queued")
                    self.assertFalse(q_after.get("run_id"))
                    self.assertFalse(q_after.get("lease_owner"))

                    r_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    self.assertNotEqual(r_after.get("runtime_status"), "materialized")
                    self.assertFalse(
                        (r_after.get("replacement") or {}).get("worker_run_id")
                    )

                    c_after = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_after["status"], "reassigned")
                    self.assertFalse(
                        (c_after.get("replacement") or {}).get("worker_run_id")
                    )
                    self.assertFalse(
                        (c_after.get("replacement") or {}).get("queue_event_id")
                    )

                    events = self._read_activity_events()
                    self.assertEqual(
                        [
                            ev
                            for ev in events
                            if ev.get("type")
                            in {
                                "worker_started",
                                "worker_lost_lease_recovery_materialized",
                            }
                        ],
                        [],
                    )

    def test_adopt_recovery_receipt_preserves_materialized_binding_across_case_and_missing_status(
        self,
    ) -> None:
        for variant in ("lowercase_agent", "missing_status"):
            with (
                self.subTest(variant=variant),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                with runtime_state.runtime_state_update(self.config) as rt:
                    r_rcpt = rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    r_rcpt["runtime_status"] = "materialized"
                    r_rcpt["replacement"]["queue_event_id"] = "evt-restore-1"
                    r_rcpt["replacement"]["worker_run_id"] = "prior-worker"
                    if variant == "lowercase_agent":
                        r_rcpt["replacement"]["agent"] = "codex"
                    else:
                        r_rcpt.pop("status", None)

                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "reconcile_pending_worker_recoveries",
                        lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                            self.config, scratch
                        ),
                    )
                    outcome: dict[str, bool] = {}
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch, delivery_outcome=outcome
                        ),
                    )
                    self.assertFalse(outcome.get("launched", False))
                    self.assertEqual(len(case_processes), 0)

                    r_after = runtime_state.load_runtime_state(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(r_after.get("runtime_status"), "materialized")
                    self.assertEqual(
                        r_after["replacement"].get("queue_event_id"), "evt-restore-1"
                    )
                    self.assertEqual(
                        r_after["replacement"].get("worker_run_id"), "prior-worker"
                    )
                    c_after = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_after["status"], "reassigned")
                    self.assertFalse(
                        (c_after.get("replacement") or {}).get("worker_run_id")
                    )

    def test_reconcile_preserves_started_queue_with_valid_lease_and_respects_lost_lease_path(
        self,
    ) -> None:
        with (
            self.subTest(case="started_valid_lease_no_worker"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            future_expiry = (
                datetime.now(timezone.utc) + timedelta(minutes=30)
            ).isoformat().replace("+00:00", "Z")
            with runtime_state.runtime_state_update(self.config) as rt:
                q_rec = rt["queue"]["events"]["evt-restore-1"]
                q_rec["status"] = "started"
                q_rec["run_id"] = "prior-worker"
                q_rec["lease_owner"] = "prior-worker"
                q_rec["lease_expires_at"] = future_expiry

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                outcome: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=outcome
                    ),
                )
                self.assertEqual(len(case_processes), 0)
                self.assertFalse(outcome.get("launched", False))

                rt_after = runtime_state.load_runtime_state(self.config)
                q_after = rt_after["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_after.get("status"), "started")
                self.assertEqual(q_after.get("run_id"), "prior-worker")
                self.assertEqual(q_after.get("lease_owner"), "prior-worker")
                self.assertEqual(q_after.get("lease_expires_at"), future_expiry)
                c_after = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_after["status"], "reassigned")
                self.assertFalse(
                    (c_after.get("replacement") or {}).get("worker_run_id")
                )

        with (
            self.subTest(case="started_with_expired_worker_uses_lost_lease_path"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            expired_at = (
                datetime.now(timezone.utc) - timedelta(minutes=30)
            ).isoformat().replace("+00:00", "Z")
            acquired_at = (
                datetime.now(timezone.utc) - timedelta(minutes=90)
            ).isoformat().replace("+00:00", "Z")
            with runtime_state.runtime_state_update(self.config) as rt:
                q_rec = rt["queue"]["events"]["evt-restore-1"]
                q_rec["status"] = "started"
                q_rec["run_id"] = "prior-worker"
                q_rec["lease_owner"] = "prior-worker"
                q_rec["lease_acquired_at"] = acquired_at
                q_rec["lease_expires_at"] = expired_at
                rt.setdefault("workers", {})["prior-worker"] = {
                    "run_id": "prior-worker",
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "agent_id": "codex",
                    "logical_agent_id": "codex",
                    "provider": "codex",
                    "queue_event_id": "evt-restore-1",
                    "status": "running",
                    "pid": os.getpid(),
                    "lease_acquired_at": acquired_at,
                    "lease_expires_at": expired_at,
                    "request_snapshot": {
                        "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                        "task_generation": 1,
                    },
                }

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                self.assertEqual(len(case_processes), 0)
                rt_mid = runtime_state.load_runtime_state(self.config)
                q_mid = rt_mid["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_mid.get("status"), "started")
                self.assertEqual(q_mid.get("run_id"), "prior-worker")
                self.assertEqual(q_mid.get("lease_owner"), "prior-worker")

                worker = rt_mid["workers"]["prior-worker"]
                recovered = supervisor.recover_lost_worker_lease(
                    self.config,
                    rt_mid,
                    worker,
                    reason_kind="worker_lease_expired",
                    reason="worker lease expired",
                    status=supervisor.load_status(self.config),
                )
                self.assertTrue(recovered)
                runtime_state.save_runtime_state(self.config, rt_mid)
                # Because the task already has an active reassigned recovery receipt
                # (rcpt-TASK-1), recover_lost_worker_lease supersedes the stale worker
                # and completes its queue event while preserving the active receipt.
                self.assertEqual(
                    rt_mid["queue"]["events"]["evt-restore-1"]["status"], "completed"
                )
                self.assertEqual(
                    rt_mid["workers"]["prior-worker"]["status"],
                    "superseded",
                )
                c_after_lost = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_after_lost["status"], "reassigned")
                self.assertFalse(
                    (c_after_lost.get("replacement") or {}).get("worker_run_id")
                )

    def test_runtime_receipt_inner_outer_id_mismatch_blocks_launch_adoption_and_overwrite(
        self,
    ) -> None:
        with (
            self.subTest(phase="direct_process_queue_and_reconcile"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            with runtime_state.runtime_state_update(self.config) as rt:
                rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                    "receipt_id"
                ] = "other-receipt"

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                outcome: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=outcome
                    ),
                )
                self.assertFalse(outcome.get("launched", False))
                self.assertEqual(len(case_processes), 0)

                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                outcome_2: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=outcome_2
                    ),
                )
                self.assertFalse(outcome_2.get("launched", False))
                self.assertEqual(len(case_processes), 0)

                r_after = runtime_state.load_runtime_state(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(r_after.get("receipt_id"), "other-receipt")
                self.assertNotEqual(r_after.get("runtime_status"), "materialized")
                self.assertFalse(
                    (r_after.get("replacement") or {}).get("worker_run_id")
                )
                c_after = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_after["status"], "reassigned")
                self.assertFalse(
                    (c_after.get("replacement") or {}).get("worker_run_id")
                )

        for mode_label, locked in (("restart", False), ("promotion", True)):
            with (
                self.subTest(phase=f"crash_adopt_{mode_label}"),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    def _launch_then_crash(scratch: dict[str, object]) -> bool:
                        self.assertTrue(
                            supervisor.process_queue(self.config, scratch)
                        )
                        raise RuntimeError("simulated crash before adoption")

                    with self.assertRaisesRegex(
                        RuntimeError, "simulated crash before adoption"
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config, "process_queue", _launch_then_crash
                        )
                    self.assertEqual(len(case_processes), 1)

                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                            "receipt_id"
                        ] = "other-receipt"

                    if locked:
                        collected: list[
                            tuple[dict[str, object], str | None, str | None]
                        ] = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(collected),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                    else:
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=False,
                        )
                    self.assertFalse(adopted)

                    rt_after = runtime_state.load_runtime_state(self.config)
                    self.assertIn(
                        "process_queue",
                        (rt_after.get("supervisor") or {}).get(
                            "runtime_phase_reservations"
                        )
                        or {},
                    )
                    r_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    self.assertEqual(r_after.get("receipt_id"), "other-receipt")
                    self.assertNotEqual(
                        r_after.get("runtime_status"), "materialized"
                    )
                    self.assertFalse(
                        (r_after.get("replacement") or {}).get("worker_run_id")
                    )

                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "reconcile_pending_worker_recoveries",
                        lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                            self.config, scratch
                        ),
                    )
                    replay_outcome: dict[str, bool] = {}
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch, delivery_outcome=replay_outcome
                        ),
                    )
                    self.assertFalse(replay_outcome.get("launched", False))
                    self.assertEqual(len(case_processes), 1)
                    c_after = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_after["status"], "reassigned")
                    self.assertFalse(
                        (c_after.get("replacement") or {}).get("worker_run_id")
                    )

    def test_legacy_queued_review_handoff_spawn_crash_marker_adoption_restart_and_promotion(
        self,
    ) -> None:
        from adapters.base import BaseAdapter, DeliveryCapability

        def _make_spawn_crash_adapter_factory(
            wrapper: Path,
            case_processes: list[subprocess.Popen[bytes]],
            run_id_holder: list[str],
        ):
            outer = self

            class _SpawnCrashRunnerAdapter(BaseAdapter):
                name = "process"

                def __init__(self, *, config, provider_capabilities=None) -> None:
                    super().__init__(
                        config=config,
                        provider_capabilities=provider_capabilities or {},
                    )

                def capability(self, agent_id: str) -> DeliveryCapability:
                    return DeliveryCapability(
                        adapter=self.name,
                        supported=True,
                        requires_manual_confirmation=False,
                        can_auto_deliver=True,
                        can_auto_approve_edits=True,
                        delivery_mode=self.name,
                        verified="test",
                    )

                def deliver(self, request):
                    env = os.environ.copy()
                    run_id = f"review-crash-{len(case_processes) + 1}-{os.getpid()}"
                    env.update(
                        {
                            "ORCH_TASK_ID": str(request.task_id or ""),
                            "ORCH_AGENT_ID": str(request.agent_id or ""),
                            "ORCH_PROVIDER": str(request.provider or ""),
                            "ORCH_RUN_ID": run_id,
                        }
                    )
                    proc = subprocess.Popen(
                        [sys.executable, str(wrapper)],
                        env=env,
                        start_new_session=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    case_processes.append(proc)
                    outer._all_spawned_processes.append(proc)
                    run_id_holder.append(run_id)
                    raise RuntimeError(
                        "simulated crash after spawn before launch_receipt"
                    )

            return lambda *_args, **kwargs: _SpawnCrashRunnerAdapter(
                config=kwargs.get("config", outer.config),
                provider_capabilities=kwargs.get("provider_capabilities") or {},
            )

        review_cases = (
            ("legacy_queued_review_handoff", False),
            ("legacy_queued_review_handoff", True),
            ("legacy_persisted_intent_review_handoff", False),
            ("legacy_persisted_intent_review_handoff", True),
            ("planned_handoff", False),
        )
        for mode, locked in review_cases:
            with (
                self.subTest(mode=mode, locked=locked),
                self._case_env() as case_processes,
            ):
                wrapper = Path(self.root) / ".orchestrator" / "worker_runner.py"
                wrapper.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome: dict[str, bool] = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=outcome
                            ),
                        )
                    )
                    self.assertTrue(outcome.get("launched"))
                    owner_proc = case_processes[0]
                    owner_run_id = f"replacement-{owner_proc.pid}"
                    self._terminate_and_reap([owner_proc])
                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt["workers"][owner_run_id]["status"] = "completed"
                        rt["queue"]["events"]["evt-restore-1"]["status"] = "completed"

                    status = supervisor.load_status(self.config)
                    task = next(t for t in status["tasks"] if t["id"] == "TASK-1")
                    task["status"] = "review"
                    task["delivery_binding"] = (
                        test_supervisor.review_admission_binding()
                    )
                    self._seed_canonical(status)

                    rt_for_plan = runtime_state.load_runtime_state(self.config)
                    status_for_plan = supervisor.load_status(self.config)
                    plan = supervisor.build_dispatch_plan(
                        self.config,
                        rt_for_plan,
                        status_for_plan,
                        supervisor.queue_events(rt_for_plan),
                        live_total=0,
                    )
                    self.assertEqual(len(plan["events"]), 1)
                    self.assertTrue(
                        supervisor.reserve_dispatch_plan(
                            self.config, rt_for_plan, plan
                        )
                    )
                    review_event_id = next(
                        eid
                        for eid in rt_for_plan["queue"]["events"]
                        if eid != "evt-restore-1"
                    )
                    if mode in (
                        "legacy_queued_review_handoff",
                        "legacy_persisted_intent_review_handoff",
                    ):
                        q_rec = rt_for_plan["queue"]["events"][review_event_id]
                        q_rec["recovery_receipt_id"] = "rcpt-TASK-1"
                        q_rec["intent"]["recovery_receipt_id"] = "rcpt-TASK-1"
                    runtime_state.save_runtime_state(self.config, rt_for_plan)

                run_ids: list[str] = []
                stack2, fake_drain2, fake_batch2 = self._run_cycle_patches()
                with (
                    stack2,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=_make_spawn_crash_adapter_factory(
                            wrapper, case_processes, run_ids
                        ),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain2
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch2,
                    ),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "simulated crash after spawn before launch_receipt",
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch
                            ),
                        )
                    self.assertEqual(len(run_ids), 1)
                    reviewer_run_id = run_ids[0]
                    reviewer_proc = case_processes[-1]
                    self.assertTrue(supervisor.pid_is_alive(reviewer_proc.pid))

                    crashed_rt = runtime_state.load_runtime_state(self.config)
                    reservation = crashed_rt["supervisor"][
                        "runtime_phase_reservations"
                    ]["process_queue"]
                    self.assertIn("launch_intent", reservation)
                    self.assertNotIn("launch_receipt", reservation)
                    if mode == "legacy_persisted_intent_review_handoff":
                        intent = reservation["launch_intent"]
                        intent["recovery_receipt_id"] = "rcpt-TASK-1"
                        intent.setdefault("event", {})[
                            "recovery_receipt_id"
                        ] = "rcpt-TASK-1"
                        intent.setdefault("request_snapshot", {}).setdefault(
                            "metadata", {}
                        )["recovery_receipt_id"] = "rcpt-TASK-1"
                        runtime_state.save_runtime_state(self.config, crashed_rt)

                    if locked:
                        collected: list[
                            tuple[dict[str, object], str | None, str | None]
                        ] = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(collected),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                    else:
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=False,
                        )
                    self.assertTrue(adopted)

                    rt_after = runtime_state.load_runtime_state(self.config)
                    self.assertNotIn(
                        "process_queue",
                        (rt_after.get("supervisor") or {}).get(
                            "runtime_phase_reservations"
                        )
                        or {},
                    )
                    self.assertIn(reviewer_run_id, rt_after["workers"])
                    rev_worker = rt_after["workers"][reviewer_run_id]
                    self.assertEqual(rev_worker["pid"], reviewer_proc.pid)
                    self.assertEqual(rev_worker["status"], "running")
                    self.assertIsNone(rev_worker.get("recovery_receipt_id"))
                    review_q = rt_after["queue"]["events"][review_event_id]
                    self.assertEqual(review_q["status"], "started")
                    self.assertEqual(review_q["run_id"], reviewer_run_id)

                    r_rcpt = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    self.assertEqual(r_rcpt["runtime_status"], "materialized")
                    self.assertEqual(
                        r_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        r_rcpt["replacement"]["worker_run_id"], owner_run_id
                    )
                    c_rcpt = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_rcpt["status"], "materialized")
                    self.assertEqual(
                        c_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        c_rcpt["replacement"]["worker_run_id"], owner_run_id
                    )

        for locked in (False, True):
            with (
                self.subTest(mode="same_event_replay_blocked", locked=locked),
                self._case_env() as case_processes,
            ):
                wrapper = Path(self.root) / ".orchestrator" / "worker_runner.py"
                wrapper.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome: dict[str, bool] = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=outcome
                            ),
                        )
                    )
                    owner_proc = case_processes[0]
                    owner_run_id = f"replacement-{owner_proc.pid}"
                    self._terminate_and_reap([owner_proc])
                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt["workers"][owner_run_id]["status"] = "completed"
                        rt["queue"]["events"]["evt-restore-1"]["status"] = "completed"

                env = os.environ.copy()
                replay_run_id = f"replay-crash-{os.getpid()}"
                env.update(
                    {
                        "ORCH_TASK_ID": "TASK-1",
                        "ORCH_AGENT_ID": "codex",
                        "ORCH_PROVIDER": "codex",
                        "ORCH_RUN_ID": replay_run_id,
                    }
                )
                prepared_epoch = time.time()
                prepared_ticks = (
                    supervisor._runtime_launch_prepared_boottime_ticks()
                )
                replay_proc = subprocess.Popen(
                    [sys.executable, str(wrapper)],
                    env=env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                case_processes.append(replay_proc)
                self._all_spawned_processes.append(replay_proc)
                with runtime_state.runtime_state_update(self.config) as rt:
                    intent: dict[str, object] = {
                        "schema_version": 1,
                        "status": "prepared",
                        "prepared_at": supervisor.utc_now(),
                        "prepared_epoch_seconds": prepared_epoch,
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "queue_event_id": "evt-restore-1",
                        "event_id_for_log": "evt-restore-1",
                        "agent_id": "codex",
                        "provider": "codex",
                        "attempt_count": 2,
                        "adapter_name": "process",
                        "activity_type": "worker_started",
                        "recovery_receipt_id": "rcpt-TASK-1",
                        "event": {
                            "event_id": "evt-restore-1",
                            "task_id": "TASK-1",
                            "task_generation": 1,
                            "target_agent": "codex",
                            "provider": "codex",
                            "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                        "request_snapshot": {
                            "task_id": "TASK-1",
                            "agent_id": "codex",
                            "provider": "codex",
                            "delivery_mode": "process",
                            "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                            "task_generation": 1,
                            "metadata": {
                                "task_generation": 1,
                                "logical_agent_id": "codex",
                                "recovery_receipt_id": "rcpt-TASK-1",
                            },
                        },
                    }
                    if prepared_ticks is not None:
                        intent["prepared_boottime_ticks"] = prepared_ticks
                    rt.setdefault("supervisor", {}).setdefault(
                        "runtime_phase_reservations", {}
                    )["process_queue"] = {
                        "token": "replay-token",
                        "launch_intent": intent,
                    }

                if locked:
                    collected = []
                    with (
                        supervisor.runtime_state_lock(self.config),
                        supervisor.deferred_dispatch_status_syncs(collected),
                    ):
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=True,
                        )
                else:
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=False,
                    )
                self.assertFalse(adopted)

                rt_final = runtime_state.load_runtime_state(self.config)
                self.assertIn(
                    "process_queue",
                    (rt_final.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                r_final = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_final["runtime_status"], "materialized")
                self.assertEqual(
                    r_final["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    r_final["replacement"]["worker_run_id"], owner_run_id
                )
                c_final = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_final["status"], "materialized")
                self.assertEqual(
                    c_final["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    c_final["replacement"]["worker_run_id"], owner_run_id
                )

    def test_boot_reconciliation_protects_recovery_lease_and_marker_preserves_lost_lease(
        self,
    ) -> None:
        with (
            self.subTest(case="boot_started_valid_lease_and_live_marker"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            future_expiry = (
                datetime.now(timezone.utc) + timedelta(minutes=30)
            ).isoformat().replace("+00:00", "Z")
            live_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            case_processes.append(live_proc)
            self._all_spawned_processes.append(live_proc)
            marker_path = supervisor.worker_runtime_paths(self.config, "prior-worker")[
                "status_path"
            ]
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(
                json.dumps(
                    {
                        "run_id": "prior-worker",
                        "task_id": "TASK-1",
                        "status": "running",
                        "pid": live_proc.pid,
                        "started_at": supervisor.utc_now(),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with runtime_state.runtime_state_update(self.config) as rt:
                q_rec = rt["queue"]["events"]["evt-restore-1"]
                q_rec["status"] = "started"
                q_rec["run_id"] = "prior-worker"
                q_rec["lease_owner"] = "prior-worker"
                q_rec["lease_expires_at"] = future_expiry

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_runtime_on_boot",
                    lambda scratch: supervisor.reconcile_runtime_on_boot(
                        self.config, scratch
                    ),
                )
                outcome: dict[str, bool] = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=outcome
                    ),
                )
                self.assertFalse(outcome.get("launched", False))
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(live_proc.pid))

                rt_after = runtime_state.load_runtime_state(self.config)
                q_after = rt_after["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_after.get("status"), "started")
                self.assertEqual(q_after.get("run_id"), "prior-worker")
                self.assertEqual(q_after.get("lease_owner"), "prior-worker")
                self.assertEqual(q_after.get("lease_expires_at"), future_expiry)
                c_after = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_after["status"], "reassigned")
                self.assertFalse(
                    (c_after.get("replacement") or {}).get("worker_run_id")
                )

        with (
            self.subTest(case="boot_expired_lease_with_live_marker"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            expired_at = (
                datetime.now(timezone.utc) - timedelta(minutes=30)
            ).isoformat().replace("+00:00", "Z")
            live_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            case_processes.append(live_proc)
            self._all_spawned_processes.append(live_proc)
            marker_path = supervisor.worker_runtime_paths(self.config, "prior-worker")[
                "status_path"
            ]
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(
                json.dumps(
                    {
                        "run_id": "prior-worker",
                        "task_id": "TASK-1",
                        "status": "running",
                        "pid": live_proc.pid,
                        "started_at": supervisor.utc_now(),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with runtime_state.runtime_state_update(self.config) as rt:
                q_rec = rt["queue"]["events"]["evt-restore-1"]
                q_rec["status"] = "started"
                q_rec["run_id"] = "prior-worker"
                q_rec["lease_owner"] = "prior-worker"
                q_rec["lease_expires_at"] = expired_at

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_runtime_on_boot",
                    lambda scratch: supervisor.reconcile_runtime_on_boot(
                        self.config, scratch
                    ),
                )
                outcome = {}
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch, delivery_outcome=outcome
                    ),
                )
                self.assertFalse(outcome.get("launched", False))
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(live_proc.pid))

                rt_after = runtime_state.load_runtime_state(self.config)
                q_after = rt_after["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_after.get("status"), "started")
                self.assertEqual(q_after.get("run_id"), "prior-worker")
                self.assertEqual(q_after.get("lease_owner"), "prior-worker")
                c_after = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_after["status"], "reassigned")
                self.assertFalse(
                    (c_after.get("replacement") or {}).get("worker_run_id")
                )

        with (
            self.subTest(case="boot_expired_lease_no_live_marker_preserves_lost_lease_path"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            expired_at = (
                datetime.now(timezone.utc) - timedelta(minutes=30)
            ).isoformat().replace("+00:00", "Z")
            dead_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._terminate_and_reap([dead_proc])
            marker_path = supervisor.worker_runtime_paths(self.config, "prior-worker")[
                "status_path"
            ]
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(
                json.dumps(
                    {
                        "run_id": "prior-worker",
                        "task_id": "TASK-1",
                        "status": "terminated",
                        "pid": dead_proc.pid,
                        "started_at": supervisor.utc_now(),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with runtime_state.runtime_state_update(self.config) as rt:
                q_rec = rt["queue"]["events"]["evt-restore-1"]
                q_rec["status"] = "started"
                q_rec["run_id"] = "prior-worker"
                q_rec["lease_owner"] = "prior-worker"
                q_rec["lease_expires_at"] = expired_at

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_runtime_on_boot",
                    lambda scratch: supervisor.reconcile_runtime_on_boot(
                        self.config, scratch
                    ),
                )
                rt_after = runtime_state.load_runtime_state(self.config)
                q_after = rt_after["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_after.get("status"), "queued")
                self.assertIsNone(q_after.get("run_id"))
                self.assertIsNone(q_after.get("lease_owner"))

    def test_legacy_persisted_launch_receipt_review_handoff_adoption_restart_and_promotion(
        self,
    ) -> None:
        for locked in (False, True):
            with (
                self.subTest(mode="legacy_durable_launch_receipt_review", locked=locked),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome: dict[str, bool] = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=outcome
                            ),
                        )
                    )
                    self.assertTrue(outcome.get("launched"))
                    owner_proc = case_processes[0]
                    owner_run_id = f"replacement-{owner_proc.pid}"
                    self._terminate_and_reap([owner_proc])
                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt["workers"][owner_run_id]["status"] = "completed"
                        rt["queue"]["events"]["evt-restore-1"]["status"] = "completed"

                    status = supervisor.load_status(self.config)
                    task = next(t for t in status["tasks"] if t["id"] == "TASK-1")
                    task["status"] = "review"
                    task["delivery_binding"] = (
                        test_supervisor.review_admission_binding()
                    )
                    self._seed_canonical(status)

                    rt_for_plan = runtime_state.load_runtime_state(self.config)
                    status_for_plan = supervisor.load_status(self.config)
                    plan = supervisor.build_dispatch_plan(
                        self.config,
                        rt_for_plan,
                        status_for_plan,
                        supervisor.queue_events(rt_for_plan),
                        live_total=0,
                    )
                    self.assertEqual(len(plan["events"]), 1)
                    self.assertTrue(
                        supervisor.reserve_dispatch_plan(
                            self.config, rt_for_plan, plan
                        )
                    )
                    review_event_id = next(
                        eid
                        for eid in rt_for_plan["queue"]["events"]
                        if eid != "evt-restore-1"
                    )
                    q_rec = rt_for_plan["queue"]["events"][review_event_id]
                    q_rec["recovery_receipt_id"] = "rcpt-TASK-1"
                    q_rec["intent"]["recovery_receipt_id"] = "rcpt-TASK-1"
                    runtime_state.save_runtime_state(self.config, rt_for_plan)

                reviewer_proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(300)"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                case_processes.append(reviewer_proc)
                self._all_spawned_processes.append(reviewer_proc)
                reviewer_run_id = f"replacement-{reviewer_proc.pid}"
                rev_ticks = supervisor.worker_pid_start_ticks(reviewer_proc.pid)
                self.assertIsNotNone(rev_ticks)
                rev_gen = supervisor.worker_process_generation_id(
                    task_id="TASK-1",
                    worker_run_id=reviewer_run_id,
                    queue_event_id=review_event_id,
                    pid=reviewer_proc.pid,
                    pid_start_ticks=rev_ticks,
                )
                now_iso = supervisor.utc_now()
                legacy_worker = {
                    "run_id": reviewer_run_id,
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "agent_id": "codex2",
                    "logical_agent_id": "codex2",
                    "provider": "codex2",
                    "mode": "process_e2e",
                    "status": "running",
                    "queue_event_id": review_event_id,
                    "recovery_receipt_id": "rcpt-TASK-1",
                    "pid": reviewer_proc.pid,
                    "pid_start_ticks": rev_ticks,
                    "process_generation": rev_gen,
                    "lease_acquired_at": now_iso,
                    "lease_expires_at": supervisor.worker_lease_expiry(self.config),
                    "metadata": {
                        "task_generation": 1,
                        "logical_agent_id": "codex2",
                        "recovery_receipt_id": "rcpt-TASK-1",
                    },
                    "request_snapshot": {
                        "task_id": "TASK-1",
                        "agent_id": "codex2",
                        "provider": "codex2",
                        "delivery_mode": "process_e2e",
                        "reason": supervisor.REASON_REVIEW_READY,
                        "task_generation": 1,
                        "metadata": {
                            "task_generation": 1,
                            "logical_agent_id": "codex2",
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                    },
                }
                legacy_intent = {
                    "schema_version": 1,
                    "status": "prepared",
                    "prepared_at": now_iso,
                    "prepared_epoch_seconds": time.time(),
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "queue_event_id": review_event_id,
                    "event_id_for_log": review_event_id,
                    "agent_id": "codex2",
                    "provider": "codex2",
                    "attempt_count": 1,
                    "adapter_name": "process_e2e",
                    "activity_type": "worker_started",
                    "event": {
                        "event_id": review_event_id,
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "target_agent": "codex2",
                        "target_display_name": "Codex2",
                        "provider": "codex2",
                        "reason": supervisor.REASON_REVIEW_READY,
                        "recovery_receipt_id": "rcpt-TASK-1",
                    },
                    "request_snapshot": {
                        "task_id": "TASK-1",
                        "agent_id": "codex2",
                        "provider": "codex2",
                        "delivery_mode": "process_e2e",
                        "reason": supervisor.REASON_REVIEW_READY,
                        "task_generation": 1,
                        "metadata": {
                            "task_generation": 1,
                            "logical_agent_id": "codex2",
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                    },
                }
                with runtime_state.runtime_state_update(self.config) as rt:
                    rt.setdefault("supervisor", {}).setdefault(
                        "runtime_phase_reservations", {}
                    )["process_queue"] = {
                        "token": "legacy-review-token",
                        "launch_intent": legacy_intent,
                        "launch_receipt": {
                            "schema_version": 1,
                            "recorded_at": now_iso,
                            "worker": legacy_worker,
                        },
                    }

                if locked:
                    collected: list[
                        tuple[dict[str, object], str | None, str | None]
                    ] = []
                    with (
                        supervisor.runtime_state_lock(self.config),
                        supervisor.deferred_dispatch_status_syncs(collected),
                    ):
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=True,
                        )
                else:
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=False,
                    )
                self.assertTrue(adopted)

                rt_after = runtime_state.load_runtime_state(self.config)
                self.assertNotIn(
                    "process_queue",
                    (rt_after.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                self.assertIn(reviewer_run_id, rt_after["workers"])
                rev_worker = rt_after["workers"][reviewer_run_id]
                self.assertEqual(rev_worker["status"], "running")
                self.assertEqual(rev_worker["pid"], reviewer_proc.pid)
                self.assertIsNone(rev_worker.get("recovery_receipt_id"))
                review_q = rt_after["queue"]["events"][review_event_id]
                self.assertEqual(review_q["status"], "started")
                self.assertEqual(review_q["run_id"], reviewer_run_id)
                self.assertNotIn("recovery_receipt_id", review_q)
                self.assertNotIn("recovery_receipt_id", review_q.get("intent") or {})

                r_rcpt = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_rcpt["runtime_status"], "materialized")
                self.assertEqual(
                    r_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    r_rcpt["replacement"]["worker_run_id"], owner_run_id
                )
                c_rcpt = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_rcpt["status"], "materialized")
                self.assertEqual(
                    c_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    c_rcpt["replacement"]["worker_run_id"], owner_run_id
                )

        for locked in (False, True):
            with (
                self.subTest(mode="same_event_replay_durable_receipt", locked=locked),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=outcome
                            ),
                        )
                    )
                    owner_proc = case_processes[0]
                    owner_run_id = f"replacement-{owner_proc.pid}"
                    self._terminate_and_reap([owner_proc])
                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt["workers"][owner_run_id]["status"] = "completed"
                        rt["queue"]["events"]["evt-restore-1"]["status"] = "completed"

                replay_proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(300)"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                case_processes.append(replay_proc)
                self._all_spawned_processes.append(replay_proc)
                replay_run_id = f"replacement-{replay_proc.pid}"
                rep_ticks = supervisor.worker_pid_start_ticks(replay_proc.pid)
                self.assertIsNotNone(rep_ticks)
                rep_gen = supervisor.worker_process_generation_id(
                    task_id="TASK-1",
                    worker_run_id=replay_run_id,
                    queue_event_id="evt-restore-1",
                    pid=replay_proc.pid,
                    pid_start_ticks=rep_ticks,
                )
                now_iso = supervisor.utc_now()
                replay_worker = {
                    "run_id": replay_run_id,
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "agent_id": "codex",
                    "logical_agent_id": "codex",
                    "provider": "codex",
                    "mode": "process_e2e",
                    "status": "running",
                    "queue_event_id": "evt-restore-1",
                    "recovery_receipt_id": "rcpt-TASK-1",
                    "pid": replay_proc.pid,
                    "pid_start_ticks": rep_ticks,
                    "process_generation": rep_gen,
                    "lease_acquired_at": now_iso,
                    "lease_expires_at": supervisor.worker_lease_expiry(self.config),
                    "metadata": {
                        "task_generation": 1,
                        "logical_agent_id": "codex",
                        "recovery_receipt_id": "rcpt-TASK-1",
                    },
                    "request_snapshot": {
                        "task_id": "TASK-1",
                        "agent_id": "codex",
                        "provider": "codex",
                        "delivery_mode": "process_e2e",
                        "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                        "task_generation": 1,
                        "metadata": {
                            "task_generation": 1,
                            "logical_agent_id": "codex",
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                    },
                }
                replay_intent = {
                    "schema_version": 1,
                    "status": "prepared",
                    "prepared_at": now_iso,
                    "prepared_epoch_seconds": time.time(),
                    "task_id": "TASK-1",
                    "task_generation": 1,
                    "queue_event_id": "evt-restore-1",
                    "event_id_for_log": "evt-restore-1",
                    "agent_id": "codex",
                    "provider": "codex",
                    "attempt_count": 2,
                    "adapter_name": "process_e2e",
                    "activity_type": "worker_started",
                    "recovery_receipt_id": "rcpt-TASK-1",
                    "event": {
                        "event_id": "evt-restore-1",
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "target_agent": "codex",
                        "provider": "codex",
                        "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                        "recovery_receipt_id": "rcpt-TASK-1",
                    },
                    "request_snapshot": {
                        "task_id": "TASK-1",
                        "agent_id": "codex",
                        "provider": "codex",
                        "delivery_mode": "process_e2e",
                        "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                        "task_generation": 1,
                        "metadata": {
                            "task_generation": 1,
                            "logical_agent_id": "codex",
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                    },
                }
                with runtime_state.runtime_state_update(self.config) as rt:
                    rt.setdefault("supervisor", {}).setdefault(
                        "runtime_phase_reservations", {}
                    )["process_queue"] = {
                        "token": "replay-durable-token",
                        "launch_intent": replay_intent,
                        "launch_receipt": {
                            "schema_version": 1,
                            "recorded_at": now_iso,
                            "worker": replay_worker,
                        },
                    }

                if locked:
                    collected = []
                    with (
                        supervisor.runtime_state_lock(self.config),
                        supervisor.deferred_dispatch_status_syncs(collected),
                    ):
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=True,
                        )
                else:
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=False,
                    )
                self.assertFalse(adopted)

                rt_final = runtime_state.load_runtime_state(self.config)
                self.assertIn(
                    "process_queue",
                    (rt_final.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                self.assertNotIn(replay_run_id, rt_final.get("workers") or {})
                r_final = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_final["runtime_status"], "materialized")
                self.assertEqual(
                    r_final["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    r_final["replacement"]["worker_run_id"], owner_run_id
                )
                c_final = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_final["status"], "materialized")
                self.assertEqual(
                    c_final["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    c_final["replacement"]["worker_run_id"], owner_run_id
                )

    def test_todo_post_cas_materialization_failure_backfills_in_progress_idempotently(
        self,
    ) -> None:
        with (
            self.subTest(case="mark_materialized_raises_once"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "todo")]
            )
            real_mark = supervisor.mark_worker_recovery_materialized
            call_count = {"n": 0}

            def _fail_first_mark(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise RuntimeError("injected post-CAS materialization error")
                return real_mark(*args, **kwargs)

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
                mock.patch.object(
                    supervisor,
                    "mark_worker_recovery_materialized",
                    side_effect=_fail_first_mark,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected post-CAS materialization error"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch
                        ),
                    )
                self.assertEqual(len(case_processes), 1)
                owner_proc = case_processes[0]
                owner_run_id = f"replacement-{owner_proc.pid}"
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))

                rt_mid = runtime_state.load_runtime_state(self.config)
                self.assertEqual(
                    rt_mid["workers"][owner_run_id]["status"], "running"
                )
                q_mid = rt_mid["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_mid["status"], "started")
                self.assertEqual(q_mid["run_id"], owner_run_id)
                self.assertEqual(q_mid["lease_owner"], owner_run_id)
                started_mid = [
                    ev
                    for ev in self._read_activity_events()
                    if ev.get("type") == "worker_started"
                ]
                self.assertEqual(len(started_mid), 1)
                c_mid = supervisor.load_status(self.config)
                task_mid = next(t for t in c_mid["tasks"] if t["id"] == "TASK-1")
                self.assertEqual(task_mid["status"], "todo")
                self.assertEqual(
                    c_mid[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "status"
                    ],
                    "reassigned",
                )

                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_runtime_on_boot",
                    lambda scratch: supervisor.reconcile_runtime_on_boot(
                        self.config, scratch
                    ),
                )
                for _ in range(2):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "reconcile_pending_worker_recoveries",
                        lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                            self.config, scratch
                        ),
                    )
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch
                        ),
                    )
                supervisor.run_once(self.config, quiet=True)

                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))
                rt_final = runtime_state.load_runtime_state(self.config)
                q_final = rt_final["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_final["status"], "started")
                self.assertEqual(q_final["run_id"], owner_run_id)
                started_final = [
                    ev
                    for ev in self._read_activity_events()
                    if ev.get("type") == "worker_started"
                ]
                self.assertEqual(len(started_final), 1)
                r_rcpt = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_rcpt["runtime_status"], "materialized")
                self.assertEqual(
                    r_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    r_rcpt["replacement"]["worker_run_id"], owner_run_id
                )
                c_final = supervisor.load_status(self.config)
                c_rcpt = c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(c_rcpt["status"], "materialized")
                self.assertEqual(
                    c_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    c_rcpt["replacement"]["worker_run_id"], owner_run_id
                )
                task_final = next(
                    t for t in c_final["tasks"] if t["id"] == "TASK-1"
                )
                self.assertEqual(task_final["status"], "in_progress")

        with (
            self.subTest(case="batch_sync_fails_round1_then_recovers_round2"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "todo")]
            )
            real_mark = supervisor.mark_worker_recovery_materialized
            call_count = {"n": 0}

            def _fail_first_mark_b(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise RuntimeError("injected post-CAS materialization error")
                return real_mark(*args, **kwargs)

            stack_fail, fake_drain_fail, fake_batch_fail = self._run_cycle_patches(
                fail_batch_sync=True
            )
            with (
                stack_fail,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain_fail
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch_fail,
                ),
                mock.patch.object(
                    supervisor,
                    "mark_worker_recovery_materialized",
                    side_effect=_fail_first_mark_b,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected post-CAS materialization error"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch
                        ),
                    )
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                c_r1 = supervisor.load_status(self.config)
                self.assertEqual(
                    c_r1[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "status"
                    ],
                    "materialized",
                )
                task_r1 = next(t for t in c_r1["tasks"] if t["id"] == "TASK-1")
                self.assertEqual(task_r1["status"], "todo")

            stack_ok, fake_drain_ok, fake_batch_ok = self._run_cycle_patches(
                fail_batch_sync=False
            )
            with (
                stack_ok,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain_ok
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch_ok,
                ),
            ):
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch
                    ),
                )
                supervisor.run_once(self.config, quiet=True)
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(case_processes[0].pid))
                started_events = [
                    ev
                    for ev in self._read_activity_events()
                    if ev.get("type") == "worker_started"
                ]
                self.assertEqual(len(started_events), 1)
                c_r2 = supervisor.load_status(self.config)
                task_r2 = next(t for t in c_r2["tasks"] if t["id"] == "TASK-1")
                self.assertEqual(task_r2["status"], "in_progress")

        with (
            self.subTest(case="stale_generation_does_not_backfill_todo"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "todo")]
            )
            real_mark = supervisor.mark_worker_recovery_materialized
            call_count = {"n": 0}

            def _fail_first_mark_s(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise RuntimeError("injected post-CAS materialization error")
                return real_mark(*args, **kwargs)

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
                mock.patch.object(
                    supervisor,
                    "mark_worker_recovery_materialized",
                    side_effect=_fail_first_mark_s,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected post-CAS materialization error"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch
                        ),
                    )
                status_bumped = supervisor.load_status(self.config)
                task_bumped = next(
                    t for t in status_bumped["tasks"] if t["id"] == "TASK-1"
                )
                task_bumped["generation"] = 2
                task_bumped["owner"] = "Codex2"
                task_bumped["reviewer"] = "Codex"
                self._seed_canonical(status_bumped)

                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch
                    ),
                )
                c_bumped = supervisor.load_status(self.config)
                task_after = next(
                    t for t in c_bumped["tasks"] if t["id"] == "TASK-1"
                )
                self.assertEqual(task_after["status"], "todo")

    def test_direct_reentry_with_stale_snapshot_cannot_override_committed_recovery_run(
        self,
    ) -> None:
        with (
            self.subTest(case="stale_snapshot_direct_process_queue_and_start_worker"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            stale_state = runtime_state.load_runtime_state(self.config)
            real_mark = supervisor.mark_worker_recovery_materialized
            call_count = {"n": 0}

            def _fail_first_mark(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    raise RuntimeError("injected first post-CAS failure")
                return real_mark(*args, **kwargs)

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
                mock.patch.object(
                    supervisor,
                    "mark_worker_recovery_materialized",
                    side_effect=_fail_first_mark,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected first post-CAS failure"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch
                        ),
                    )
                self.assertEqual(len(case_processes), 1)
                owner_proc = case_processes[0]
                owner_run_id = f"replacement-{owner_proc.pid}"
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))

                rt_mid = runtime_state.load_runtime_state(self.config)
                self.assertEqual(
                    rt_mid["workers"][owner_run_id]["status"], "running"
                )
                q_mid = rt_mid["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_mid["status"], "started")
                self.assertEqual(q_mid["run_id"], owner_run_id)
                self.assertEqual(q_mid["lease_owner"], owner_run_id)
                self.assertEqual(
                    rt_mid[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "runtime_status"
                    ],
                    "materialized",
                )
                self.assertEqual(
                    rt_mid[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "replacement"
                    ]["worker_run_id"],
                    owner_run_id,
                )
                c_mid = supervisor.load_status(self.config)
                self.assertEqual(
                    c_mid[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "status"
                    ],
                    "reassigned",
                )

                # Direct process_queue with stale snapshot must not relaunch or clobber.
                outcome: dict[str, bool] = {}
                self.assertFalse(
                    supervisor.process_queue(
                        self.config,
                        copy.deepcopy(stale_state),
                        delivery_outcome=outcome,
                    )
                )
                self.assertFalse(outcome.get("launched"))
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))

                rt_after_pq = runtime_state.load_runtime_state(self.config)
                self.assertEqual(list(rt_after_pq["workers"].keys()), [owner_run_id])
                self.assertEqual(
                    rt_after_pq["queue"]["events"]["evt-restore-1"]["run_id"],
                    owner_run_id,
                )
                self.assertEqual(
                    rt_after_pq[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["replacement"]["worker_run_id"],
                    owner_run_id,
                )
                c_after_pq = supervisor.load_status(self.config)
                self.assertEqual(
                    c_after_pq[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["status"],
                    "reassigned",
                )

                # Direct start_worker_for_request with stale snapshot must reject before spawn.
                q_event = next(
                    ev
                    for ev in supervisor.queue_events(stale_state)
                    if ev.get("event_id") == "evt-restore-1"
                )
                req = supervisor.build_request(self.config, q_event)
                req.metadata["workspace_path"] = str(self.root)
                req.metadata["status_root"] = str(self.root)
                with self.assertRaises(supervisor.StaleDispatchBeforeLaunch):
                    supervisor.start_worker_for_request(
                        self.config,
                        copy.deepcopy(stale_state),
                        req,
                        dispatch_event=q_event,
                        queue_event_id="evt-restore-1",
                        attempt_count=1,
                        event_id_for_log="evt-restore-1",
                    )
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))
                rt_after_sw = runtime_state.load_runtime_state(self.config)
                self.assertEqual(list(rt_after_sw["workers"].keys()), [owner_run_id])
                self.assertEqual(
                    rt_after_sw["queue"]["events"]["evt-restore-1"]["run_id"],
                    owner_run_id,
                )
                self.assertEqual(
                    rt_after_sw[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["replacement"]["worker_run_id"],
                    owner_run_id,
                )
                c_after_sw = supervisor.load_status(self.config)
                self.assertEqual(
                    c_after_sw[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["status"],
                    "reassigned",
                )

                # Subsequent reconcile, process_queue, and run_once backfill without redispatch.
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "reconcile_pending_worker_recoveries",
                    lambda scratch: supervisor.reconcile_pending_worker_recoveries(
                        self.config, scratch
                    ),
                )
                supervisor._run_reserved_runtime_phase(
                    self.config,
                    "process_queue",
                    lambda scratch: supervisor.process_queue(
                        self.config, scratch
                    ),
                )
                supervisor.run_once(self.config, quiet=True)

                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))
                started_events = [
                    ev
                    for ev in self._read_activity_events()
                    if ev.get("type") == "worker_started"
                ]
                self.assertEqual(len(started_events), 1)
                rt_final = runtime_state.load_runtime_state(self.config)
                r_rcpt = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_rcpt["runtime_status"], "materialized")
                self.assertEqual(
                    r_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    r_rcpt["replacement"]["worker_run_id"], owner_run_id
                )
                c_final = supervisor.load_status(self.config)
                c_rcpt = c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(c_rcpt["status"], "materialized")
                self.assertEqual(
                    c_rcpt["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(
                    c_rcpt["replacement"]["worker_run_id"], owner_run_id
                )

        with (
            self.subTest(
                case="direct_first_launch_preserves_unrelated_committed_runtime_state"
            ),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            snap = runtime_state.load_runtime_state(self.config)
            with runtime_state.runtime_state_update(self.config) as rt:
                runtime_state.store_queue_event(
                    rt,
                    {
                        "event_id": "evt-unrelated-1",
                        "event_key": "key-evt-unrelated-1",
                        "task_id": "TASK-OTHER",
                        "task_generation": 1,
                        "target_agent": "codex2",
                        "target_display_name": "Codex2",
                        "delivery_endpoint_id": "codex2",
                        "provider": "codex2",
                        "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                        "message": "unrelated active worker",
                    },
                )
                rt["queue"]["events"]["evt-unrelated-1"].update(
                    {
                        "status": "started",
                        "run_id": "unrelated-run-1",
                        "lease_owner": "unrelated-run-1",
                        "lease_expires_at": supervisor.worker_lease_expiry(
                            self.config
                        ),
                    }
                )
                rt.setdefault("workers", {})["unrelated-run-1"] = {
                    "run_id": "unrelated-run-1",
                    "task_id": "TASK-OTHER",
                    "task_generation": 1,
                    "agent_id": "codex2",
                    "provider": "codex2",
                    "queue_event_id": "evt-unrelated-1",
                    "status": "running",
                }
                rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                    "TASK-OTHER"
                ] = {
                    "task_id": "TASK-OTHER",
                    "workspace_task_id": "TASK-OTHER",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root / "worktrees" / "task-other"),
                    "branch": "task/TASK-OTHER",
                }
                rt.setdefault("supervisor", {})[
                    "last_heartbeat_at"
                ] = "2026-12-31T06:00:00Z"

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                outcome = {}
                self.assertTrue(
                    supervisor.process_queue(
                        self.config, snap, delivery_outcome=outcome
                    )
                )
                self.assertTrue(outcome.get("launched"))
                self.assertEqual(len(case_processes), 1)
                owner_run_id = f"replacement-{case_processes[0].pid}"
                self.assertTrue(supervisor.pid_is_alive(case_processes[0].pid))

                rt_final = runtime_state.load_runtime_state(self.config)
                self.assertIn("unrelated-run-1", rt_final["workers"])
                self.assertIn(owner_run_id, rt_final["workers"])
                self.assertEqual(
                    rt_final["supervisor"]["last_heartbeat_at"],
                    "2026-12-31T06:00:00Z",
                )
                snap_leases = (snap.get("worker_worktrees") or {}).get("leases") or {}
                final_leases = (rt_final.get("worker_worktrees") or {}).get(
                    "leases"
                ) or {}
                self.assertIn("TASK-1", snap_leases)
                self.assertIn("TASK-1", final_leases)
                self.assertEqual(final_leases["TASK-1"], snap_leases["TASK-1"])
                self.assertEqual(
                    final_leases.get("TASK-OTHER"),
                    {
                        "task_id": "TASK-OTHER",
                        "workspace_task_id": "TASK-OTHER",
                        "status_root": str(self.root),
                        "repository_id": "pantheon",
                        "path": str(self.root / "worktrees" / "task-other"),
                        "branch": "task/TASK-OTHER",
                    },
                )
                r_rcpt = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_rcpt["runtime_status"], "materialized")
                self.assertEqual(
                    r_rcpt["replacement"]["worker_run_id"], owner_run_id
                )
                c_rcpt = supervisor.load_status(self.config)[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_rcpt["status"], "materialized")
                self.assertEqual(
                    c_rcpt["replacement"]["worker_run_id"], owner_run_id
                )

    def test_direct_reentry_blocked_by_unadopted_reservation_preserves_adoption(
        self,
    ) -> None:
        with (
            self.subTest(
                case="unadopted_launch_receipt_blocks_direct_reentry_and_adopts"
            ),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )

            def _launch_then_raise(scratch):
                self.assertTrue(supervisor.process_queue(self.config, scratch))
                raise RuntimeError("injected post-launch crash")

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected post-launch crash"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        _launch_then_raise,
                    )
                self.assertEqual(len(case_processes), 1)
                owner_proc = case_processes[0]
                owner_run_id = f"replacement-{owner_proc.pid}"
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))

                rt_crashed = runtime_state.load_runtime_state(self.config)
                reservation = rt_crashed["supervisor"][
                    "runtime_phase_reservations"
                ]["process_queue"]
                self.assertIn("launch_intent", reservation)
                self.assertIn("launch_receipt", reservation)
                self.assertEqual(
                    reservation["launch_receipt"]["worker"]["run_id"],
                    owner_run_id,
                )
                self.assertEqual(rt_crashed.get("workers") or {}, {})
                c_crashed = supervisor.load_status(self.config)
                self.assertEqual(
                    c_crashed[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["status"],
                    "reassigned",
                )

                fresh_state = runtime_state.load_runtime_state(self.config)
                outcome: dict[str, bool] = {}
                self.assertFalse(
                    supervisor.process_queue(
                        self.config,
                        copy.deepcopy(fresh_state),
                        delivery_outcome=outcome,
                    )
                )
                self.assertFalse(outcome.get("launched"))
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))
                self.assertIn(
                    "process_queue",
                    runtime_state.load_runtime_state(self.config)["supervisor"][
                        "runtime_phase_reservations"
                    ],
                )

                q_event = next(
                    ev
                    for ev in supervisor.queue_events(fresh_state)
                    if ev.get("event_id") == "evt-restore-1"
                )
                req = supervisor.build_request(self.config, q_event)
                req.metadata["workspace_path"] = str(self.root)
                req.metadata["status_root"] = str(self.root)
                with self.assertRaises(supervisor.StaleDispatchBeforeLaunch):
                    supervisor.start_worker_for_request(
                        self.config,
                        copy.deepcopy(fresh_state),
                        req,
                        dispatch_event=q_event,
                        queue_event_id="evt-restore-1",
                        attempt_count=1,
                        event_id_for_log="evt-restore-1",
                    )
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))
                self.assertIn(
                    "process_queue",
                    runtime_state.load_runtime_state(self.config)["supervisor"][
                        "runtime_phase_reservations"
                    ],
                )

                adopted = supervisor._recover_runtime_phase_reservation(
                    self.config, "process_queue"
                )
                self.assertTrue(adopted)
                rt_adopted = runtime_state.load_runtime_state(self.config)
                self.assertNotIn(
                    "process_queue",
                    (rt_adopted.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                self.assertEqual(list(rt_adopted["workers"].keys()), [owner_run_id])
                self.assertEqual(
                    rt_adopted["queue"]["events"]["evt-restore-1"]["run_id"],
                    owner_run_id,
                )
                self.assertEqual(
                    rt_adopted[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["runtime_status"],
                    "materialized",
                )
                self.assertEqual(
                    rt_adopted[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["replacement"]["worker_run_id"],
                    owner_run_id,
                )
                c_adopted = supervisor.load_status(self.config)
                self.assertEqual(
                    c_adopted[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["status"],
                    "materialized",
                )
                self.assertEqual(
                    c_adopted[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]["replacement"]["worker_run_id"],
                    owner_run_id,
                )

                self.assertFalse(
                    supervisor.process_queue(
                        self.config,
                        runtime_state.load_runtime_state(self.config),
                        delivery_outcome={},
                    )
                )
                supervisor.run_once(self.config, quiet=True)
                self.assertEqual(len(case_processes), 1)
                self.assertTrue(supervisor.pid_is_alive(owner_proc.pid))

        with (
            self.subTest(case="unadopted_launch_intent_only_blocks_direct_reentry"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            now_iso = supervisor.utc_now()
            with runtime_state.runtime_state_update(self.config) as rt:
                rt.setdefault("supervisor", {}).setdefault(
                    "runtime_phase_reservations", {}
                )["process_queue"] = {
                    "token": "intent-only-token",
                    "reserved_at": now_iso,
                    "launch_intent": {
                        "schema_version": 1,
                        "status": "prepared",
                        "prepared_at": now_iso,
                        "prepared_epoch_seconds": time.time(),
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "queue_event_id": "evt-restore-1",
                        "event_id_for_log": "evt-restore-1",
                        "agent_id": "codex",
                        "provider": "codex",
                        "attempt_count": 1,
                        "adapter_name": "process_e2e",
                        "activity_type": "worker_started",
                        "recovery_receipt_id": "rcpt-TASK-1",
                    },
                }

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                fresh_state = runtime_state.load_runtime_state(self.config)
                outcome = {}
                self.assertFalse(
                    supervisor.process_queue(
                        self.config,
                        copy.deepcopy(fresh_state),
                        delivery_outcome=outcome,
                    )
                )
                self.assertFalse(outcome.get("launched"))
                self.assertEqual(len(case_processes), 0)

                q_event = next(
                    ev
                    for ev in supervisor.queue_events(fresh_state)
                    if ev.get("event_id") == "evt-restore-1"
                )
                req = supervisor.build_request(self.config, q_event)
                req.metadata["workspace_path"] = str(self.root)
                req.metadata["status_root"] = str(self.root)
                with self.assertRaises(supervisor.StaleDispatchBeforeLaunch):
                    supervisor.start_worker_for_request(
                        self.config,
                        copy.deepcopy(fresh_state),
                        req,
                        dispatch_event=q_event,
                        queue_event_id="evt-restore-1",
                        attempt_count=1,
                        event_id_for_log="evt-restore-1",
                    )
                self.assertEqual(len(case_processes), 0)
                rt_after = runtime_state.load_runtime_state(self.config)
                reservation = rt_after["supervisor"][
                    "runtime_phase_reservations"
                ]["process_queue"]
                self.assertEqual(reservation["token"], "intent-only-token")
                self.assertIn("launch_intent", reservation)
                self.assertNotIn("launch_receipt", reservation)

    def test_direct_launch_workspace_lease_conflicts_rejected_before_spawn(
        self,
    ) -> None:
        with (
            self.subTest(case="concurrent_task_lease_mutation_rejected_before_spawn"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            snap = runtime_state.load_runtime_state(self.config)
            concurrent_lease = {
                "task_id": "TASK-1",
                "workspace_task_id": "TASK-1",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": str(self.root / "worktrees" / "concurrent-task-1"),
                "branch": "task/TASK-1",
                "last_queue_event_id": "evt-concurrent-1",
            }
            stack, fake_drain, fake_batch = self._run_cycle_patches()

            def _prepare_then_concurrent_mutate(config, state, request, **_kwargs):
                request.metadata.setdefault("workspace_mode", "shared")
                request.metadata.setdefault("workspace_path", str(self.root))
                request.metadata.setdefault("status_root", str(self.root))
                request.metadata.setdefault("workspace_repository_id", "pantheon")
                state.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                    "TASK-1"
                ] = {
                    "task_id": "TASK-1",
                    "workspace_task_id": "TASK-1",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root),
                    "last_queue_event_id": "evt-restore-1",
                }
                with runtime_state.runtime_state_update(config) as rt:
                    rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                        "TASK-1"
                    ] = copy.deepcopy(concurrent_lease)
                return True, None

            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor,
                    "prepare_worker_workspace",
                    side_effect=_prepare_then_concurrent_mutate,
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                outcome: dict[str, bool] = {}
                self.assertFalse(
                    supervisor.process_queue(
                        self.config, snap, delivery_outcome=outcome
                    )
                )
                self.assertFalse(outcome.get("launched"))
                self.assertEqual(len(case_processes), 0)
                rt_after = runtime_state.load_runtime_state(self.config)
                self.assertEqual(
                    ((rt_after.get("worker_worktrees") or {}).get("leases") or {}).get(
                        "TASK-1"
                    ),
                    concurrent_lease,
                )
                self.assertNotIn(
                    "TASK-1",
                    ((snap.get("worker_worktrees") or {}).get("leases") or {}),
                )

        with (
            self.subTest(
                case="isolated_worktree_path_or_branch_collision_rejected_before_spawn"
            ),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            snap = runtime_state.load_runtime_state(self.config)
            wt_path = str(self.root / "wt-isolated-1")
            other_lease = {
                "task_id": "TASK-OTHER",
                "workspace_task_id": "TASK-OTHER",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": wt_path,
                "branch": "task/TASK-1",
            }
            with runtime_state.runtime_state_update(self.config) as rt:
                rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                    "TASK-OTHER"
                ] = copy.deepcopy(other_lease)
            disk_before = runtime_state.load_runtime_state(self.config)

            q_event = next(
                ev
                for ev in supervisor.queue_events(snap)
                if ev.get("event_id") == "evt-restore-1"
            )
            req = supervisor.build_request(self.config, q_event)
            req.metadata["workspace_mode"] = "worktree"
            req.metadata["workspace_path"] = wt_path
            req.metadata["workspace_branch"] = "task/TASK-1"
            req.metadata["workspace_repository_id"] = "pantheon"
            req.metadata["status_root"] = str(self.root)
            snap.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                "TASK-1"
            ] = {
                "task_id": "TASK-1",
                "workspace_task_id": "TASK-1",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": wt_path,
                "branch": "task/TASK-1",
                "last_queue_event_id": "evt-restore-1",
            }

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                with self.assertRaises(supervisor.DirectLaunchRuntimeConflict):
                    supervisor.start_worker_for_request(
                        self.config,
                        snap,
                        req,
                        dispatch_event=q_event,
                        queue_event_id="evt-restore-1",
                        attempt_count=1,
                        event_id_for_log="evt-restore-1",
                    )
                self.assertEqual(len(case_processes), 0)
                self.assertEqual(
                    runtime_state.load_runtime_state(self.config), disk_before
                )

        with (
            self.subTest(
                case="malformed_committed_worker_worktrees_rejected_before_spawn"
            ),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            snap = runtime_state.load_runtime_state(self.config)
            q_event = next(
                ev
                for ev in supervisor.queue_events(snap)
                if ev.get("event_id") == "evt-restore-1"
            )
            req = supervisor.build_request(self.config, q_event)
            req.metadata["workspace_path"] = str(self.root)
            req.metadata["status_root"] = str(self.root)

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                disk_before = runtime_state.load_runtime_state(self.config)
                canonical_before = supervisor.load_status(self.config)
                # Inject malformed committed worker_worktrees in memory so
                # supervisor defensive checks run without assuming formal
                # runtime_state storage accepts schema-invalid leases.
                malformed_committed_payloads = (
                    ("leases_str", {"leases": "corrupted"}),
                    ("task_lease_str", {"leases": {"TASK-1": "corrupted"}}),
                    ("other_lease_str", {"leases": {"TASK-OTHER": "corrupted"}}),
                    ("worktrees_str", "corrupted"),
                )
                for malformed_name, malformed_worktrees in malformed_committed_payloads:
                    with self.subTest(malformed_committed=malformed_name):

                        def _load_malformed(
                            _cfg, _bad=malformed_worktrees
                        ):
                            injected = copy.deepcopy(disk_before)
                            injected["worker_worktrees"] = copy.deepcopy(_bad)
                            return injected

                        with mock.patch.object(
                            supervisor,
                            "load_runtime_state",
                            side_effect=_load_malformed,
                        ):
                            with self.assertRaises(
                                supervisor.DirectLaunchRuntimeConflict
                            ):
                                supervisor.start_worker_for_request(
                                    self.config,
                                    copy.deepcopy(snap),
                                    copy.deepcopy(req),
                                    dispatch_event=q_event,
                                    queue_event_id="evt-restore-1",
                                    attempt_count=1,
                                    event_id_for_log="evt-restore-1",
                                )
                        self.assertEqual(len(case_processes), 0)
                        self.assertEqual(
                            runtime_state.load_runtime_state(self.config),
                            disk_before,
                        )
                        self.assertEqual(
                            supervisor.load_status(self.config),
                            canonical_before,
                        )

                # Caller-side malformed top-level worker_worktrees with valid committed state.
                snap_bad = copy.deepcopy(snap)
                snap_bad["worker_worktrees"] = "corrupted"
                with self.assertRaises(supervisor.DirectLaunchRuntimeConflict):
                    supervisor.start_worker_for_request(
                        self.config,
                        snap_bad,
                        copy.deepcopy(req),
                        dispatch_event=q_event,
                        queue_event_id="evt-restore-1",
                        attempt_count=1,
                        event_id_for_log="evt-restore-1",
                    )
                self.assertEqual(len(case_processes), 0)
                self.assertEqual(
                    runtime_state.load_runtime_state(self.config), disk_before
                )
                self.assertEqual(
                    supervisor.load_status(self.config), canonical_before
                )

                # Valid committed and caller state still launches and binds normally.
                ok, run_id, _ = supervisor.start_worker_for_request(
                    self.config,
                    copy.deepcopy(snap),
                    copy.deepcopy(req),
                    dispatch_event=q_event,
                    queue_event_id="evt-restore-1",
                    attempt_count=1,
                    event_id_for_log="evt-restore-1",
                )
                self.assertTrue(ok)
                self.assertEqual(len(case_processes), 1)
                expected_run_id = f"replacement-{case_processes[0].pid}"
                self.assertEqual(run_id, expected_run_id)
                rt_after_ok = runtime_state.load_runtime_state(self.config)
                self.assertIn(expected_run_id, rt_after_ok.get("workers") or {})
                q_after_ok = rt_after_ok["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_after_ok["status"], "started")
                self.assertEqual(q_after_ok["run_id"], expected_run_id)
                r_rcpt_ok = rt_after_ok[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(r_rcpt_ok.get("runtime_status"), "materialized")
                self.assertEqual(
                    (r_rcpt_ok.get("replacement") or {}).get("worker_run_id"),
                    expected_run_id,
                )
                c_after_ok = supervisor.load_status(self.config)
                c_rcpt_ok = c_after_ok[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                self.assertEqual(c_rcpt_ok["status"], "materialized")
                self.assertEqual(
                    (c_rcpt_ok.get("replacement") or {}).get("worker_run_id"),
                    expected_run_id,
                )

    def _configure_codex3_fallback(self) -> None:
        test_supervisor.DurableWorkerRecoveryTests._add_agent(  # type: ignore[arg-type]
            self, "codex3", "Codex3"
        )
        self.config["worker_reassignment"]["owner_fallbacks"] = {"Codex": ["Codex3"]}
        with runtime_state.runtime_state_update(self.config) as rt:
            rt["delivery_health"] = healthy_delivery_health(self.config)
            rt["delivery_health"]["authority"] = {
                "topology_fingerprint": supervisor._delivery_health_topology_fingerprint(
                    self.config
                )
            }

    def test_restart_and_promotion_adopt_pending_launch_before_unavailable_reassignment(
        self,
    ) -> None:
        with (
            self.subTest(case="restart_with_launch_receipt_and_unavailable_codex"),
            self._case_env() as case_processes,
        ):
            self._configure_codex3_fallback()
            self._seed_restored_workers(
                [
                    ("TASK-1", "Codex", "Codex2", "in_progress"),
                    ("TASK-2", "Codex2", "Codex", "todo"),
                ]
            )

            def _launch_then_raise(scratch):
                self.assertTrue(supervisor.process_queue(self.config, scratch))
                raise RuntimeError("injected crash keeping launch_receipt")

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected crash keeping launch_receipt"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        _launch_then_raise,
                    )
                self.assertEqual(len(case_processes), 1)
                proc1 = case_processes[0]
                run1 = f"replacement-{proc1.pid}"
                self.assertTrue(supervisor.pid_is_alive(proc1.pid))
                rt_crashed = runtime_state.load_runtime_state(self.config)
                self.assertEqual(rt_crashed.get("workers") or {}, {})
                self.assertEqual(
                    rt_crashed["supervisor"]["runtime_phase_reservations"][
                        "process_queue"
                    ]["launch_receipt"]["worker"]["run_id"],
                    run1,
                )

                with runtime_state.runtime_state_update(self.config) as rt:
                    rt["delivery_health"]["endpoints"]["codex"]["state"] = "unavailable"

                for _ in range(3):
                    supervisor.run_once(self.config, quiet=True)

                self.assertEqual(len(case_processes), 2)
                proc2 = case_processes[1]
                run2 = f"replacement-{proc2.pid}"
                self.assertTrue(supervisor.pid_is_alive(proc1.pid))
                self.assertTrue(supervisor.pid_is_alive(proc2.pid))

                rt_final = runtime_state.load_runtime_state(self.config)
                self.assertNotIn(
                    "process_queue",
                    (rt_final.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                self.assertEqual(rt_final["workers"][run1]["task_id"], "TASK-1")
                self.assertEqual(rt_final["workers"][run1]["agent_id"], "codex")
                self.assertEqual(rt_final["workers"][run1]["task_generation"], 1)
                self.assertEqual(rt_final["workers"][run1]["status"], "running")
                self.assertEqual(rt_final["workers"][run2]["task_id"], "TASK-2")
                self.assertEqual(rt_final["workers"][run2]["agent_id"], "codex2")
                self.assertEqual(rt_final["workers"][run2]["task_generation"], 1)
                self.assertEqual(rt_final["workers"][run2]["status"], "running")
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-1"]["status"], "started"
                )
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-1"]["run_id"], run1
                )
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-2"]["status"], "started"
                )
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-2"]["run_id"], run2
                )
                r_rcpt1 = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                r_rcpt2 = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-2"
                ]
                self.assertEqual(r_rcpt1["runtime_status"], "materialized")
                self.assertEqual(r_rcpt1["replacement"]["worker_run_id"], run1)
                self.assertEqual(
                    r_rcpt1["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(r_rcpt2["runtime_status"], "materialized")
                self.assertEqual(r_rcpt2["replacement"]["worker_run_id"], run2)
                self.assertEqual(
                    r_rcpt2["replacement"]["queue_event_id"], "evt-restore-2"
                )

                c_final = supervisor.load_status(self.config)
                tasks_by_id = {t["id"]: t for t in c_final["tasks"]}
                self.assertEqual(tasks_by_id["TASK-1"]["owner"], "Codex")
                self.assertEqual(tasks_by_id["TASK-1"]["reviewer"], "Codex2")
                self.assertEqual(tasks_by_id["TASK-1"]["generation"], 1)
                self.assertEqual(tasks_by_id["TASK-1"]["status"], "in_progress")
                self.assertEqual(tasks_by_id["TASK-2"]["owner"], "Codex2")
                self.assertEqual(tasks_by_id["TASK-2"]["reviewer"], "Codex")
                self.assertEqual(tasks_by_id["TASK-2"]["generation"], 1)
                self.assertEqual(tasks_by_id["TASK-2"]["status"], "in_progress")
                c_rcpt1 = c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-1"
                ]
                c_rcpt2 = c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                    "rcpt-TASK-2"
                ]
                self.assertEqual(c_rcpt1["status"], "materialized")
                self.assertEqual(c_rcpt1["replacement"]["worker_run_id"], run1)
                self.assertEqual(
                    c_rcpt1["replacement"]["queue_event_id"], "evt-restore-1"
                )
                self.assertEqual(c_rcpt2["status"], "materialized")
                self.assertEqual(c_rcpt2["replacement"]["worker_run_id"], run2)
                self.assertEqual(
                    c_rcpt2["replacement"]["queue_event_id"], "evt-restore-2"
                )
                final_leases = (rt_final.get("worker_worktrees") or {}).get(
                    "leases"
                ) or {}
                self.assertIn("TASK-1", final_leases)
                self.assertIn("TASK-2", final_leases)
                self.assertEqual(final_leases["TASK-1"]["task_id"], "TASK-1")
                self.assertEqual(final_leases["TASK-2"]["task_id"], "TASK-2")
                self.assertEqual(final_leases["TASK-1"]["path"], str(self.root))
                self.assertEqual(final_leases["TASK-2"]["path"], str(self.root))

        with (
            self.subTest(
                case="pending_launch_intent_only_within_grace_protected_from_rearm_and_unavailable_reassignment"
            ),
            self._case_env() as case_processes,
        ):
            self._configure_codex3_fallback()
            self._seed_restored_workers(
                [
                    ("TASK-1", "Codex", "Codex2", "in_progress"),
                    ("TASK-2", "Codex2", "Codex", "todo"),
                ]
            )
            now_iso = supervisor.utc_now()
            with runtime_state.runtime_state_update(self.config) as rt:
                rt["delivery_health"]["endpoints"]["codex"]["state"] = "unavailable"
                rt["delivery_health"]["endpoints"]["codex"]["reason_kind"] = "auth"
                rt.setdefault("supervisor", {}).setdefault(
                    "runtime_phase_reservations", {}
                )["process_queue"] = {
                    "token": "intent-grace-token",
                    "reserved_at": now_iso,
                    "launch_intent": {
                        "schema_version": 1,
                        "status": "prepared",
                        "prepared_at": now_iso,
                        "prepared_epoch_seconds": time.time(),
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "queue_event_id": "evt-restore-1",
                        "event_id_for_log": "evt-restore-1",
                        "agent_id": "codex",
                        "provider": "codex",
                        "attempt_count": 1,
                        "adapter_name": "process_e2e",
                        "activity_type": "worker_started",
                        "recovery_receipt_id": "rcpt-TASK-1",
                        "event": {
                            "event_id": "evt-restore-1",
                            "task_id": "TASK-1",
                            "task_generation": 1,
                            "target_agent": "codex",
                            "provider": "codex",
                            "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                    },
                }

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                rt_state = runtime_state.load_runtime_state(self.config)
                supervisor.poll_workers(
                    self.config,
                    rt_state,
                    activity_events=[],
                    governance_activity_events=[],
                )
                supervisor.reconcile_unavailable_assignments(self.config, rt_state)
                supervisor.reconcile_runtime_on_boot(self.config, rt_state)
                runtime_state.save_runtime_state(self.config, rt_state)

                c_after = supervisor.load_status(self.config)
                task1 = next(t for t in c_after["tasks"] if t["id"] == "TASK-1")
                self.assertEqual(task1["owner"], "Codex")
                self.assertEqual(task1["generation"], 1)
                self.assertEqual(
                    c_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "status"
                    ],
                    "reassigned",
                )
                rt_after = runtime_state.load_runtime_state(self.config)
                self.assertEqual(
                    rt_after["queue"]["events"]["evt-restore-1"]["status"], "queued"
                )
                self.assertEqual(
                    rt_after["supervisor"]["runtime_phase_reservations"][
                        "process_queue"
                    ]["token"],
                    "intent-grace-token",
                )

        with (
            self.subTest(
                case="mismatched_generation_or_owner_launch_reservation_stays_fail_closed"
            ),
            self._case_env() as case_processes,
        ):
            self._configure_codex3_fallback()
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            now_iso = supervisor.utc_now()
            stale_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            case_processes.append(stale_proc)
            self._all_spawned_processes.append(stale_proc)
            stale_run_id = f"replacement-{stale_proc.pid}"
            stale_ticks = supervisor.worker_pid_start_ticks(stale_proc.pid)
            self.assertIsNotNone(stale_ticks)
            stale_gen_id = supervisor.worker_process_generation_id(
                task_id="TASK-1",
                worker_run_id=stale_run_id,
                queue_event_id="evt-restore-1",
                pid=stale_proc.pid,
                pid_start_ticks=stale_ticks,
            )
            with runtime_state.runtime_state_update(self.config) as rt:
                rt.setdefault("supervisor", {}).setdefault(
                    "runtime_phase_reservations", {}
                )["process_queue"] = {
                    "token": "stale-gen1-token",
                    "reserved_at": now_iso,
                    "launch_intent": {
                        "schema_version": 1,
                        "status": "prepared",
                        "prepared_at": now_iso,
                        "prepared_epoch_seconds": time.time(),
                        "task_id": "TASK-1",
                        "task_generation": 1,
                        "queue_event_id": "evt-restore-1",
                        "event_id_for_log": "evt-restore-1",
                        "agent_id": "codex",
                        "provider": "codex",
                        "attempt_count": 1,
                        "adapter_name": "process_e2e",
                        "activity_type": "worker_started",
                        "recovery_receipt_id": "rcpt-TASK-1",
                        "event": {
                            "event_id": "evt-restore-1",
                            "task_id": "TASK-1",
                            "task_generation": 1,
                            "target_agent": "codex",
                            "provider": "codex",
                            "reason": supervisor.REASON_OWNED_IN_PROGRESS,
                            "recovery_receipt_id": "rcpt-TASK-1",
                        },
                    },
                    "launch_receipt": {
                        "schema_version": 1,
                        "recorded_at": now_iso,
                        "worker": {
                            "run_id": stale_run_id,
                            "task_id": "TASK-1",
                            "task_generation": 1,
                            "agent_id": "codex",
                            "logical_agent_id": "codex",
                            "provider": "codex",
                            "mode": "process_e2e",
                            "status": "running",
                            "queue_event_id": "evt-restore-1",
                            "recovery_receipt_id": "rcpt-TASK-1",
                            "pid": stale_proc.pid,
                            "pid_start_ticks": stale_ticks,
                            "process_generation": stale_gen_id,
                            "lease_acquired_at": now_iso,
                            "lease_expires_at": supervisor.worker_lease_expiry(
                                self.config
                            ),
                        },
                    },
                }

            status_bumped = supervisor.load_status(self.config)
            task_bumped = next(
                t for t in status_bumped["tasks"] if t["id"] == "TASK-1"
            )
            task_bumped["generation"] = 2
            task_bumped["owner"] = "Codex3"
            task_bumped["reviewer"] = "Codex2"
            rcpt_bumped = status_bumped[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                "rcpt-TASK-1"
            ]
            rcpt_bumped["task_generation"] = 2
            rcpt_bumped["replacement"]["task_generation"] = 2
            rcpt_bumped["replacement"]["agent"] = "Codex3"
            rcpt_bumped["replacement"]["owner"] = "Codex3"
            self._seed_canonical(status_bumped)

            adopted = supervisor._recover_runtime_phase_reservation(
                self.config, "process_queue"
            )
            self.assertFalse(adopted)
            rt_after = runtime_state.load_runtime_state(self.config)
            self.assertEqual(rt_after.get("workers") or {}, {})
            self.assertIn(
                "process_queue",
                (rt_after.get("supervisor") or {}).get("runtime_phase_reservations")
                or {},
            )
            if hasattr(supervisor, "_pending_launch_reservation_matches_recovery_receipt"):
                self.assertFalse(
                    supervisor._pending_launch_reservation_matches_recovery_receipt(
                        self.config,
                        rt_after,
                        task=task_bumped,
                        receipt=rcpt_bumped,
                    )
                )

        with (
            self.subTest(
                case="promotion_with_launch_receipt_and_unavailable_codex_adopts_and_advances_independent_work"
            ),
            self._case_env() as case_processes,
        ):
            self._configure_codex3_fallback()
            self._seed_restored_workers(
                [
                    ("TASK-1", "Codex", "Codex2", "in_progress"),
                    ("TASK-2", "Codex2", "Codex", "todo"),
                ]
            )

            def _launch_then_raise_promo(scratch):
                self.assertTrue(supervisor.process_queue(self.config, scratch))
                raise RuntimeError("injected crash before promotion")

            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "injected crash before promotion"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        _launch_then_raise_promo,
                    )
                self.assertEqual(len(case_processes), 1)
                proc1 = case_processes[0]
                run1 = f"replacement-{proc1.pid}"
                self.assertTrue(supervisor.pid_is_alive(proc1.pid))

                with runtime_state.runtime_state_update(self.config) as rt:
                    rt["delivery_health"]["endpoints"]["codex"]["state"] = "unavailable"

                adopted_syncs = []
                with (
                    supervisor.runtime_state_lock(self.config),
                    supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                ):
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=True,
                    )
                self.assertTrue(adopted)
                supervisor.sync_dispatched_task_status_batch(
                    self.config, adopted_syncs
                )

                for _ in range(3):
                    supervisor.run_once(self.config, quiet=True)

                self.assertEqual(len(case_processes), 2)
                proc2 = case_processes[1]
                run2 = f"replacement-{proc2.pid}"
                self.assertTrue(supervisor.pid_is_alive(proc1.pid))
                self.assertTrue(supervisor.pid_is_alive(proc2.pid))

                rt_final = runtime_state.load_runtime_state(self.config)
                self.assertNotIn(
                    "process_queue",
                    (rt_final.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                self.assertEqual(rt_final["workers"][run1]["task_id"], "TASK-1")
                self.assertEqual(rt_final["workers"][run1]["agent_id"], "codex")
                self.assertEqual(rt_final["workers"][run1]["task_generation"], 1)
                self.assertEqual(rt_final["workers"][run2]["task_id"], "TASK-2")
                self.assertEqual(rt_final["workers"][run2]["agent_id"], "codex2")
                self.assertEqual(rt_final["workers"][run2]["task_generation"], 1)
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-1"]["status"], "started"
                )
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-1"]["run_id"], run1
                )
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-2"]["status"], "started"
                )
                self.assertEqual(
                    rt_final["queue"]["events"]["evt-restore-2"]["run_id"], run2
                )
                self.assertEqual(
                    rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "runtime_status"
                    ],
                    "materialized",
                )
                self.assertEqual(
                    rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "replacement"
                    ]["worker_run_id"],
                    run1,
                )
                self.assertEqual(
                    rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-2"][
                        "runtime_status"
                    ],
                    "materialized",
                )
                self.assertEqual(
                    rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-2"][
                        "replacement"
                    ]["worker_run_id"],
                    run2,
                )

                c_final = supervisor.load_status(self.config)
                tasks_by_id = {t["id"]: t for t in c_final["tasks"]}
                self.assertEqual(tasks_by_id["TASK-1"]["owner"], "Codex")
                self.assertEqual(tasks_by_id["TASK-1"]["generation"], 1)
                self.assertEqual(tasks_by_id["TASK-1"]["status"], "in_progress")
                self.assertEqual(tasks_by_id["TASK-2"]["owner"], "Codex2")
                self.assertEqual(tasks_by_id["TASK-2"]["generation"], 1)
                self.assertEqual(tasks_by_id["TASK-2"]["status"], "in_progress")
                self.assertEqual(
                    c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "status"
                    ],
                    "materialized",
                )
                self.assertEqual(
                    c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                        "replacement"
                    ]["worker_run_id"],
                    run1,
                )
                self.assertEqual(
                    c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-2"][
                        "status"
                    ],
                    "materialized",
                )
                self.assertEqual(
                    c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-2"][
                        "replacement"
                    ]["worker_run_id"],
                    run2,
                )
                final_leases = (rt_final.get("worker_worktrees") or {}).get(
                    "leases"
                ) or {}
                self.assertIn("TASK-1", final_leases)
                self.assertIn("TASK-2", final_leases)
                self.assertEqual(final_leases["TASK-1"]["task_id"], "TASK-1")
                self.assertEqual(final_leases["TASK-2"]["task_id"], "TASK-2")
                self.assertEqual(final_leases["TASK-1"]["path"], str(self.root))
                self.assertEqual(final_leases["TASK-2"]["path"], str(self.root))

    def _make_isolated_prepare_fixture(
        self,
        *,
        task_id: str = "TASK-1",
        path: Path | None = None,
        branch: str | None = None,
        queue_event_id: str = "evt-restore-1",
        captured_leases: dict[str, dict[str, object]] | None = None,
    ):
        root = self.root
        wt_path = str(path or (root / f"wt-{task_id.lower()}"))
        wt_branch = branch or f"task/{task_id}"

        def _prepare(config, state, request, **_kwargs):
            req_tid = str(request.task_id or "")
            cur_path = wt_path if req_tid == task_id else str(root / f"wt-{req_tid.lower()}")
            Path(cur_path).mkdir(parents=True, exist_ok=True)
            cur_branch = wt_branch if req_tid == task_id else f"task/{req_tid}"
            cur_event = _kwargs.get("queue_event_id") or queue_event_id
            request.metadata["workspace_mode"] = "worktree"
            request.metadata["workspace_path"] = cur_path
            request.metadata["workspace_branch"] = cur_branch
            request.metadata["workspace_repository_id"] = "pantheon"
            request.metadata["status_root"] = str(root)
            lease = {
                "task_id": req_tid,
                "workspace_task_id": req_tid,
                "status_root": str(root),
                "repository_id": "pantheon",
                "path": cur_path,
                "branch": cur_branch,
                "last_queue_event_id": str(cur_event or ""),
            }
            state.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                req_tid
            ] = copy.deepcopy(lease)
            if captured_leases is not None:
                captured_leases[req_tid] = copy.deepcopy(lease)
            return True, None

        return _prepare

    def _make_intent_only_crash_adapter_factory(
        self,
        wrapper: Path,
        case_processes: list[subprocess.Popen[bytes]],
        run_id_holder: list[str],
    ):
        from adapters.base import BaseAdapter, DeliveryCapability

        outer = self

        class _SpawnCrashRunnerAdapter(BaseAdapter):
            name = "process"

            def __init__(self, *, config, provider_capabilities=None) -> None:
                super().__init__(
                    config=config,
                    provider_capabilities=provider_capabilities or {},
                )

            def capability(self, agent_id: str) -> DeliveryCapability:
                return DeliveryCapability(
                    adapter=self.name,
                    supported=True,
                    requires_manual_confirmation=False,
                    can_auto_deliver=True,
                    can_auto_approve_edits=True,
                    delivery_mode=self.name,
                    verified="test",
                )

            def deliver(self, request):
                env = os.environ.copy()
                run_id = f"intent-crash-{len(case_processes) + 1}-{os.getpid()}"
                env.update(
                    {
                        "ORCH_TASK_ID": str(request.task_id or ""),
                        "ORCH_AGENT_ID": str(request.agent_id or ""),
                        "ORCH_PROVIDER": str(request.provider or ""),
                        "ORCH_RUN_ID": run_id,
                    }
                )
                proc = subprocess.Popen(
                    [sys.executable, str(wrapper)],
                    env=env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                case_processes.append(proc)
                outer._all_spawned_processes.append(proc)
                run_id_holder.append(run_id)
                raise RuntimeError(
                    "simulated crash after spawn before launch_receipt"
                )

        return lambda *_args, **kwargs: _SpawnCrashRunnerAdapter(
            config=kwargs.get("config", outer.config),
            provider_capabilities=kwargs.get("provider_capabilities") or {},
        )

    def test_reserved_phase_launch_adoption_preserves_and_merges_workspace_leases(
        self,
    ) -> None:
        with self.subTest(case="no_crash_control"), self._case_env() as case_processes:
            self._configure_codex3_fallback()
            self._seed_restored_workers(
                [
                    ("TASK-1", "Codex", "Codex2", "in_progress"),
                    ("TASK-2", "Codex2", "Codex", "todo"),
                ]
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                for _ in range(3):
                    supervisor.run_once(self.config, quiet=True)
                self.assertEqual(len(case_processes), 2)
                rt_final = runtime_state.load_runtime_state(self.config)
                final_leases = (rt_final.get("worker_worktrees") or {}).get(
                    "leases"
                ) or {}
                self.assertIn("TASK-1", final_leases)
                self.assertIn("TASK-2", final_leases)

        modes = (
            "healthy_restart",
            "codex_unavailable_restart",
            "codex_unavailable_boot_reconcile_then_restart",
            "locked_promotion",
        )
        for mode in modes:
            with self.subTest(case=mode), self._case_env() as case_processes:
                self._configure_codex3_fallback()
                self._seed_restored_workers(
                    [
                        ("TASK-1", "Codex", "Codex2", "in_progress"),
                        ("TASK-2", "Codex2", "Codex", "todo"),
                    ]
                )
                captured_task1_lease: dict[str, object] = {}

                def _launch_then_crash(scratch):
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    scratch_leases = (scratch.get("worker_worktrees") or {}).get(
                        "leases"
                    ) or {}
                    self.assertIn("TASK-1", scratch_leases)
                    captured_task1_lease.update(
                        copy.deepcopy(scratch_leases["TASK-1"])
                    )
                    raise RuntimeError("injected crash keeping launch_receipt")

                unrelated_lease = {
                    "task_id": "TASK-OTHER",
                    "workspace_task_id": "TASK-OTHER",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root / "wt-other"),
                    "branch": "task/TASK-OTHER",
                    "last_queue_event_id": "evt-other-1",
                }

                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "injected crash keeping launch_receipt"
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            _launch_then_crash,
                        )
                    self.assertEqual(len(case_processes), 1)
                    proc1 = case_processes[0]
                    run1 = f"replacement-{proc1.pid}"
                    self.assertTrue(supervisor.pid_is_alive(proc1.pid))

                    crashed_rt = runtime_state.load_runtime_state(self.config)
                    reservation = crashed_rt["supervisor"][
                        "runtime_phase_reservations"
                    ]["process_queue"]
                    expected_ws_record = {
                        "schema_version": 1,
                        "task_id": "TASK-1",
                        "workspace_task_id": "TASK-1",
                        "queue_event_id": "evt-restore-1",
                        "lease": captured_task1_lease,
                        "prior_lease_present": False,
                        "prior_lease": None,
                    }
                    self.assertEqual(
                        reservation["launch_intent"].get("workspace_lease"),
                        expected_ws_record,
                    )
                    self.assertEqual(
                        reservation["launch_receipt"].get("workspace_lease"),
                        expected_ws_record,
                    )

                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                            "TASK-OTHER"
                        ] = copy.deepcopy(unrelated_lease)
                        if mode != "healthy_restart":
                            rt["delivery_health"]["endpoints"]["codex"][
                                "state"
                            ] = "unavailable"

                    if mode == "codex_unavailable_boot_reconcile_then_restart":
                        boot_rt = runtime_state.load_runtime_state(self.config)
                        supervisor.reconcile_runtime_on_boot(self.config, boot_rt)
                        runtime_state.save_runtime_state(self.config, boot_rt)
                    elif mode == "locked_promotion":
                        adopted_syncs: list[
                            tuple[dict[str, object], str | None, str | None]
                        ] = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                        self.assertTrue(adopted)
                        supervisor.sync_dispatched_task_status_batch(
                            self.config, adopted_syncs
                        )

                    for _ in range(3):
                        supervisor.run_once(self.config, quiet=True)

                    self.assertEqual(len(case_processes), 2)
                    proc2 = case_processes[1]
                    run2 = f"replacement-{proc2.pid}"
                    self.assertTrue(supervisor.pid_is_alive(proc1.pid))
                    self.assertTrue(supervisor.pid_is_alive(proc2.pid))

                    rt_final = runtime_state.load_runtime_state(self.config)
                    self.assertNotIn(
                        "process_queue",
                        (rt_final.get("supervisor") or {}).get(
                            "runtime_phase_reservations"
                        )
                        or {},
                    )
                    self.assertEqual(rt_final["workers"][run1]["task_id"], "TASK-1")
                    self.assertEqual(rt_final["workers"][run2]["task_id"], "TASK-2")
                    self.assertEqual(
                        rt_final["workers"][run1]["pid"], proc1.pid
                    )
                    self.assertEqual(
                        rt_final["workers"][run2]["pid"], proc2.pid
                    )
                    self.assertEqual(
                        rt_final["queue"]["events"]["evt-restore-1"]["status"],
                        "started",
                    )
                    self.assertEqual(
                        rt_final["queue"]["events"]["evt-restore-1"]["lease_owner"],
                        run1,
                    )
                    self.assertEqual(
                        rt_final["queue"]["events"]["evt-restore-2"]["status"],
                        "started",
                    )
                    self.assertEqual(
                        rt_final["queue"]["events"]["evt-restore-2"]["lease_owner"],
                        run2,
                    )
                    self.assertEqual(
                        rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["runtime_status"],
                        "materialized",
                    )
                    self.assertEqual(
                        rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["replacement"]["worker_run_id"],
                        run1,
                    )
                    self.assertEqual(
                        rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-2"
                        ]["runtime_status"],
                        "materialized",
                    )
                    self.assertEqual(
                        rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-2"
                        ]["replacement"]["worker_run_id"],
                        run2,
                    )

                    c_final = supervisor.load_status(self.config)
                    self.assertEqual(
                        c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["status"],
                        "materialized",
                    )
                    self.assertEqual(
                        c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["replacement"]["worker_run_id"],
                        run1,
                    )
                    self.assertEqual(
                        c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-2"
                        ]["status"],
                        "materialized",
                    )
                    self.assertEqual(
                        c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-2"
                        ]["replacement"]["worker_run_id"],
                        run2,
                    )

                    final_leases = (rt_final.get("worker_worktrees") or {}).get(
                        "leases"
                    ) or {}
                    self.assertEqual(
                        final_leases.get("TASK-1"), captured_task1_lease
                    )
                    self.assertIn("TASK-2", final_leases)
                    self.assertEqual(
                        final_leases.get("TASK-OTHER"), unrelated_lease
                    )

        for locked in (False, True):
            with (
                self.subTest(
                    case="intent_only_crash_preserves_and_merges_workspace_lease",
                    locked=locked,
                ),
                self._case_env() as case_processes,
            ):
                wrapper = Path(self.root) / ".orchestrator" / "worker_runner.py"
                wrapper.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                captured_leases: dict[str, dict[str, object]] = {}
                prepare_fixture = self._make_isolated_prepare_fixture(
                    captured_leases=captured_leases
                )
                run_ids: list[str] = []
                unrelated_lease = {
                    "task_id": "TASK-OTHER",
                    "workspace_task_id": "TASK-OTHER",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root / "wt-other"),
                    "branch": "task/TASK-OTHER",
                    "last_queue_event_id": "evt-other-1",
                }
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "prepare_worker_workspace",
                        side_effect=prepare_fixture,
                    ),
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._make_intent_only_crash_adapter_factory(
                            wrapper, case_processes, run_ids
                        ),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "simulated crash after spawn before launch_receipt",
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch
                            ),
                        )
                    self.assertEqual(len(run_ids), 1)
                    run1 = run_ids[0]
                    crashed_rt = runtime_state.load_runtime_state(self.config)
                    reservation = crashed_rt["supervisor"][
                        "runtime_phase_reservations"
                    ]["process_queue"]
                    self.assertIn("workspace_lease", reservation["launch_intent"])
                    self.assertNotIn("launch_receipt", reservation)

                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                            "TASK-OTHER"
                        ] = copy.deepcopy(unrelated_lease)

                    if locked:
                        adopted_syncs = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                        self.assertTrue(adopted)
                        supervisor.sync_dispatched_task_status_batch(
                            self.config, adopted_syncs
                        )
                    else:
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config, "process_queue"
                        )
                        self.assertTrue(adopted)

                    rt_final = runtime_state.load_runtime_state(self.config)
                    self.assertEqual(rt_final["workers"][run1]["task_id"], "TASK-1")
                    self.assertEqual(
                        rt_final["queue"]["events"]["evt-restore-1"]["status"],
                        "started",
                    )
                    self.assertEqual(
                        rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["runtime_status"],
                        "materialized",
                    )
                    c_final = supervisor.load_status(self.config)
                    self.assertEqual(
                        c_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["status"],
                        "materialized",
                    )
                    final_leases = (rt_final.get("worker_worktrees") or {}).get(
                        "leases"
                    ) or {}
                    self.assertEqual(
                        final_leases.get("TASK-1"), captured_leases["TASK-1"]
                    )
                    self.assertEqual(
                        final_leases.get("TASK-OTHER"), unrelated_lease
                    )

        with (
            self.subTest(case="prior_lease_present_update_preserves_unrelated_writer"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            prior_lease = {
                "task_id": "TASK-1",
                "workspace_task_id": "TASK-1",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": str(self.root / "wt-task-1"),
                "branch": "task/TASK-1",
                "last_queue_event_id": "evt-old-completed",
            }
            unrelated_lease = {
                "task_id": "TASK-OTHER",
                "workspace_task_id": "TASK-OTHER",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": str(self.root / "wt-other"),
                "branch": "task/TASK-OTHER",
                "last_queue_event_id": "evt-other-1",
            }
            with runtime_state.runtime_state_update(self.config) as rt:
                runtime_state.store_queue_event(
                    rt,
                    {
                        "event_id": "evt-old-completed",
                        "task_id": "TASK-1",
                        "status": "completed",
                    },
                )
                rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                    "TASK-1"
                ] = copy.deepcopy(prior_lease)
            captured_leases = {}
            prepare_fixture = self._make_isolated_prepare_fixture(
                captured_leases=captured_leases
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "prepare_worker_workspace",
                    side_effect=prepare_fixture,
                ),
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                def _launch_then_crash_prior(scratch):
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    raise RuntimeError("injected crash keeping prior lease update")

                with self.assertRaisesRegex(
                    RuntimeError, "injected crash keeping prior lease update"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        _launch_then_crash_prior,
                    )
                crashed_rt = runtime_state.load_runtime_state(self.config)
                ws_rec = crashed_rt["supervisor"]["runtime_phase_reservations"][
                    "process_queue"
                ]["launch_receipt"]["workspace_lease"]
                self.assertTrue(ws_rec["prior_lease_present"])
                self.assertEqual(ws_rec["prior_lease"], prior_lease)
                self.assertEqual(ws_rec["lease"], captured_leases["TASK-1"])

                with runtime_state.runtime_state_update(self.config) as rt:
                    rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                        "TASK-OTHER"
                    ] = copy.deepcopy(unrelated_lease)

                adopted_syncs = []
                with (
                    supervisor.runtime_state_lock(self.config),
                    supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                ):
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=True,
                    )
                self.assertTrue(adopted)
                supervisor.sync_dispatched_task_status_batch(
                    self.config, adopted_syncs
                )
                rt_final = runtime_state.load_runtime_state(self.config)
                final_leases = (rt_final.get("worker_worktrees") or {}).get(
                    "leases"
                ) or {}
                self.assertEqual(
                    final_leases.get("TASK-1"), captured_leases["TASK-1"]
                )
                self.assertEqual(
                    final_leases.get("TASK-OTHER"), unrelated_lease
                )

        for locked in (False, True):
            with (
                self.subTest(
                    case="legacy_reservation_without_workspace_lease_does_not_fabricate",
                    locked=locked,
                ),
                self._case_env() as case_processes,
            ):
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                unrelated_lease = {
                    "task_id": "TASK-OTHER",
                    "workspace_task_id": "TASK-OTHER",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root / "wt-other"),
                    "branch": "task/TASK-OTHER",
                    "last_queue_event_id": "evt-other-1",
                }
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    def _launch_then_crash_legacy(scratch):
                        self.assertTrue(supervisor.process_queue(self.config, scratch))
                        raise RuntimeError("injected crash for legacy reservation")

                    with self.assertRaisesRegex(
                        RuntimeError, "injected crash for legacy reservation"
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            _launch_then_crash_legacy,
                        )
                    with runtime_state.runtime_state_update(self.config) as rt:
                        res = rt["supervisor"]["runtime_phase_reservations"][
                            "process_queue"
                        ]
                        res["launch_intent"].pop("workspace_lease", None)
                        res["launch_receipt"].pop("workspace_lease", None)
                        rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                            "TASK-OTHER"
                        ] = copy.deepcopy(unrelated_lease)

                    if locked:
                        adopted_syncs = []
                        with (
                            supervisor.runtime_state_lock(self.config),
                            supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                        ):
                            adopted = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=True,
                            )
                        self.assertTrue(adopted)
                        supervisor.sync_dispatched_task_status_batch(
                            self.config, adopted_syncs
                        )
                    else:
                        adopted = supervisor._recover_runtime_phase_reservation(
                            self.config, "process_queue"
                        )
                        self.assertTrue(adopted)

                    rt_final = runtime_state.load_runtime_state(self.config)
                    final_leases = (rt_final.get("worker_worktrees") or {}).get(
                        "leases"
                    ) or {}
                    self.assertNotIn("TASK-1", final_leases)
                    self.assertEqual(
                        final_leases.get("TASK-OTHER"), unrelated_lease
                    )
                    self.assertEqual(
                        rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]["runtime_status"],
                        "materialized",
                    )

    def test_reserved_phase_launch_adoption_rejects_workspace_lease_conflicts(
        self,
    ) -> None:
        def _assert_rejected(
            *,
            locked: bool,
            expected_leases: dict[str, object],
        ) -> None:
            if locked:
                adopted_syncs: list[
                    tuple[dict[str, object], str | None, str | None]
                ] = []
                with (
                    supervisor.runtime_state_lock(self.config),
                    supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                ):
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=True,
                    )
            else:
                adopted = supervisor._recover_runtime_phase_reservation(
                    self.config, "process_queue"
                )
            self.assertFalse(adopted)
            rt_after = runtime_state.load_runtime_state(self.config)
            self.assertEqual(rt_after.get("workers") or {}, {})
            self.assertNotEqual(
                rt_after["queue"]["events"]["evt-restore-1"]["status"],
                "started",
            )
            r_rcpt_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                "rcpt-TASK-1"
            ]
            self.assertEqual(r_rcpt_after["status"], "reassigned")
            self.assertNotEqual(r_rcpt_after.get("runtime_status"), "materialized")
            self.assertFalse(
                (r_rcpt_after.get("replacement") or {}).get("worker_run_id")
            )
            self.assertIn(
                "process_queue",
                (rt_after.get("supervisor") or {}).get("runtime_phase_reservations")
                or {},
            )
            self.assertEqual(
                (rt_after.get("worker_worktrees") or {}).get("leases"),
                expected_leases,
            )
            c_after = supervisor.load_status(self.config)
            self.assertEqual(
                c_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"][
                    "status"
                ],
                "reassigned",
            )

        conflict_modes = (
            "same_key_different_event_and_path",
            "other_task_same_isolated_path",
            "other_task_same_branch",
        )
        for mode in conflict_modes:
            for locked in (True, False):
                with (
                    self.subTest(case=mode, locked=locked),
                    self._case_env() as case_processes,
                ):
                    self._seed_restored_workers(
                        [("TASK-1", "Codex", "Codex2", "in_progress")]
                    )
                    wt_path = self.root / "wt-task-1"
                    prepare_fixture = self._make_isolated_prepare_fixture(
                        task_id="TASK-1",
                        path=wt_path,
                        branch="task/TASK-1",
                    )
                    unrelated_lease = {
                        "task_id": "TASK-OTHER",
                        "workspace_task_id": "TASK-OTHER",
                        "status_root": str(self.root),
                        "repository_id": "pantheon",
                        "path": str(self.root / "wt-unrelated"),
                        "branch": "task/TASK-OTHER",
                        "last_queue_event_id": "evt-unrelated-1",
                    }
                    if mode == "same_key_different_event_and_path":
                        conflict_key = "TASK-1"
                        conflict_lease = {
                            "task_id": "TASK-1",
                            "workspace_task_id": "TASK-1",
                            "status_root": str(self.root),
                            "repository_id": "pantheon",
                            "path": str(self.root / "wt-concurrent-1"),
                            "branch": "task/TASK-1",
                            "last_queue_event_id": "evt-concurrent-9",
                        }
                    elif mode == "other_task_same_isolated_path":
                        conflict_key = "TASK-CONFLICT"
                        conflict_lease = {
                            "task_id": "TASK-CONFLICT",
                            "workspace_task_id": "TASK-CONFLICT",
                            "status_root": str(self.root),
                            "repository_id": "pantheon",
                            "path": str(wt_path),
                            "branch": "task/TASK-CONFLICT",
                            "last_queue_event_id": "evt-conflict-9",
                        }
                    else:
                        conflict_key = "TASK-CONFLICT"
                        conflict_lease = {
                            "task_id": "TASK-CONFLICT",
                            "workspace_task_id": "TASK-CONFLICT",
                            "status_root": str(self.root),
                            "repository_id": "pantheon",
                            "path": str(self.root / "wt-conflict-other"),
                            "branch": "task/TASK-1",
                            "last_queue_event_id": "evt-conflict-9",
                        }
                    expected_leases = {
                        "TASK-OTHER": unrelated_lease,
                        conflict_key: conflict_lease,
                    }

                    stack, fake_drain, fake_batch = self._run_cycle_patches()
                    with (
                        stack,
                        mock.patch.object(
                            supervisor,
                            "prepare_worker_workspace",
                            side_effect=prepare_fixture,
                        ),
                        mock.patch.object(
                            supervisor,
                            "build_adapter",
                            side_effect=self._adapter_factory(case_processes),
                        ),
                        mock.patch.object(
                            supervisor, "sync_status_pipeline", side_effect=fake_drain
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_dispatched_task_status_batch",
                            side_effect=fake_batch,
                        ),
                    ):
                        def _launch_then_crash_conflict(scratch):
                            self.assertTrue(
                                supervisor.process_queue(self.config, scratch)
                            )
                            raise RuntimeError("injected crash for lease conflict")

                        with self.assertRaisesRegex(
                            RuntimeError, "injected crash for lease conflict"
                        ):
                            supervisor._run_reserved_runtime_phase(
                                self.config,
                                "process_queue",
                                _launch_then_crash_conflict,
                            )
                        with runtime_state.runtime_state_update(self.config) as rt:
                            rt.setdefault("worker_worktrees", {}).setdefault(
                                "leases", {}
                            ).update(copy.deepcopy(expected_leases))

                        _assert_rejected(
                            locked=locked, expected_leases=expected_leases
                        )

        with (
            self.subTest(case="intent_only_same_key_and_path_conflict"),
            self._case_env() as case_processes,
        ):
            wrapper = Path(self.root) / ".orchestrator" / "worker_runner.py"
            wrapper.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            prepare_fixture = self._make_isolated_prepare_fixture(
                task_id="TASK-1",
                path=self.root / "wt-task-1",
                branch="task/TASK-1",
            )
            run_ids: list[str] = []
            expected_leases = {
                "TASK-OTHER": {
                    "task_id": "TASK-OTHER",
                    "workspace_task_id": "TASK-OTHER",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root / "wt-unrelated"),
                    "branch": "task/TASK-OTHER",
                    "last_queue_event_id": "evt-unrelated-1",
                },
                "TASK-1": {
                    "task_id": "TASK-1",
                    "workspace_task_id": "TASK-1",
                    "status_root": str(self.root),
                    "repository_id": "pantheon",
                    "path": str(self.root / "wt-concurrent-1"),
                    "branch": "task/TASK-1",
                    "last_queue_event_id": "evt-concurrent-9",
                },
            }
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "prepare_worker_workspace",
                    side_effect=prepare_fixture,
                ),
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._make_intent_only_crash_adapter_factory(
                        wrapper, case_processes, run_ids
                    ),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "simulated crash after spawn before launch_receipt",
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        lambda scratch: supervisor.process_queue(
                            self.config, scratch
                        ),
                    )
                with runtime_state.runtime_state_update(self.config) as rt:
                    rt.setdefault("worker_worktrees", {}).setdefault(
                        "leases", {}
                    ).update(copy.deepcopy(expected_leases))

                _assert_rejected(locked=True, expected_leases=expected_leases)

        with (
            self.subTest(case="prior_lease_deleted_after_crash"),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            prior_lease = {
                "task_id": "TASK-1",
                "workspace_task_id": "TASK-1",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": str(self.root / "wt-task-1"),
                "branch": "task/TASK-1",
                "last_queue_event_id": "evt-old-completed",
            }
            unrelated_lease = {
                "task_id": "TASK-OTHER",
                "workspace_task_id": "TASK-OTHER",
                "status_root": str(self.root),
                "repository_id": "pantheon",
                "path": str(self.root / "wt-unrelated"),
                "branch": "task/TASK-OTHER",
                "last_queue_event_id": "evt-unrelated-1",
            }
            with runtime_state.runtime_state_update(self.config) as rt:
                runtime_state.store_queue_event(
                    rt,
                    {
                        "event_id": "evt-old-completed",
                        "task_id": "TASK-1",
                        "status": "completed",
                    },
                )
                rt.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                    "TASK-1"
                ] = copy.deepcopy(prior_lease)
            prepare_fixture = self._make_isolated_prepare_fixture(
                task_id="TASK-1",
                path=self.root / "wt-task-1",
                branch="task/TASK-1",
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "prepare_worker_workspace",
                    side_effect=prepare_fixture,
                ),
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                def _launch_then_crash_deleted(scratch):
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    raise RuntimeError("injected crash before prior deletion")

                with self.assertRaisesRegex(
                    RuntimeError, "injected crash before prior deletion"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        _launch_then_crash_deleted,
                    )
                with runtime_state.runtime_state_update(self.config) as rt:
                    leases = rt.setdefault("worker_worktrees", {}).setdefault(
                        "leases", {}
                    )
                    leases.pop("TASK-1", None)
                    leases["TASK-OTHER"] = copy.deepcopy(unrelated_lease)

                _assert_rejected(
                    locked=True, expected_leases={"TASK-OTHER": unrelated_lease}
                )

        with (
            self.subTest(
                case="contradictory_workspace_lease_and_corrupted_committed_worktrees"
            ),
            self._case_env() as case_processes,
        ):
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            prepare_fixture = self._make_isolated_prepare_fixture(
                task_id="TASK-1",
                path=self.root / "wt-task-1",
                branch="task/TASK-1",
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "prepare_worker_workspace",
                    side_effect=prepare_fixture,
                ),
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                def _launch_then_crash_tamper(scratch):
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    raise RuntimeError("injected crash for tampered lease")

                with self.assertRaisesRegex(
                    RuntimeError, "injected crash for tampered lease"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config,
                        "process_queue",
                        _launch_then_crash_tamper,
                    )
                with runtime_state.runtime_state_update(self.config) as rt:
                    res = rt["supervisor"]["runtime_phase_reservations"][
                        "process_queue"
                    ]
                    tampered = copy.deepcopy(
                        res["launch_receipt"]["workspace_lease"]
                    )
                    tampered["lease"]["path"] = str(self.root / "wt-tampered")
                    res["launch_receipt"]["workspace_lease"] = tampered

                _assert_rejected(locked=True, expected_leases={})
                self.assertEqual(len(case_processes), 1)

                with runtime_state.runtime_state_update(self.config) as rt:
                    res = rt["supervisor"]["runtime_phase_reservations"][
                        "process_queue"
                    ]
                    res["launch_receipt"]["workspace_lease"] = copy.deepcopy(
                        res["launch_intent"]["workspace_lease"]
                    )

                disk_before = runtime_state.load_runtime_state(self.config)
                canonical_before = supervisor.load_status(self.config)
                # Inject malformed committed worker_worktrees in memory so
                # adoption defensive checks run without assuming formal
                # runtime_state storage accepts schema-invalid leases.
                malformed_committed_payloads = (
                    ("leases_str", {"leases": "corrupted"}),
                    ("task_lease_str", {"leases": {"TASK-1": "corrupted"}}),
                    ("other_lease_str", {"leases": {"TASK-OTHER": "corrupted"}}),
                    ("worktrees_str", "corrupted"),
                )
                for malformed_name, malformed_worktrees in malformed_committed_payloads:
                    for locked in (True, False):
                        with self.subTest(
                            malformed_committed=malformed_name,
                            locked=locked,
                        ):

                            def _load_malformed(
                                _cfg, _bad=malformed_worktrees
                            ):
                                injected = copy.deepcopy(disk_before)
                                injected["worker_worktrees"] = copy.deepcopy(_bad)
                                return injected

                            with mock.patch.object(
                                supervisor,
                                "load_runtime_state",
                                side_effect=_load_malformed,
                            ):
                                _assert_rejected(
                                    locked=locked, expected_leases={}
                                )
                            self.assertEqual(len(case_processes), 1)
                            self.assertEqual(
                                runtime_state.load_runtime_state(self.config),
                                disk_before,
                            )
                            self.assertEqual(
                                supervisor.load_status(self.config),
                                canonical_before,
                            )

                # With the reservation preserved and valid committed state on
                # disk, legitimate adoption succeeds without respawning.
                adopted_syncs: list[
                    tuple[dict[str, object], str | None, str | None]
                ] = []
                with (
                    supervisor.runtime_state_lock(self.config),
                    supervisor.deferred_dispatch_status_syncs(adopted_syncs),
                ):
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=True,
                    )
                self.assertTrue(adopted)
                supervisor.sync_dispatched_task_status_batch(
                    self.config, adopted_syncs
                )
                self.assertEqual(len(case_processes), 1)
                expected_run_id = f"replacement-{case_processes[0].pid}"
                rt_adopted = runtime_state.load_runtime_state(self.config)
                self.assertNotIn(
                    "process_queue",
                    (rt_adopted.get("supervisor") or {}).get(
                        "runtime_phase_reservations"
                    )
                    or {},
                )
                self.assertIn(expected_run_id, rt_adopted.get("workers") or {})
                q_adopted = rt_adopted["queue"]["events"]["evt-restore-1"]
                self.assertEqual(q_adopted["status"], "started")
                self.assertEqual(q_adopted["run_id"], expected_run_id)
                r_rcpt_adopted = rt_adopted[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(
                    r_rcpt_adopted.get("runtime_status"), "materialized"
                )
                self.assertEqual(
                    (r_rcpt_adopted.get("replacement") or {}).get(
                        "worker_run_id"
                    ),
                    expected_run_id,
                )
                self.assertEqual(
                    (
                        ((rt_adopted.get("worker_worktrees") or {}).get("leases") or {}).get(
                            "TASK-1"
                        )
                        or {}
                    ).get("path"),
                    str(self.root / "wt-task-1"),
                )
                c_adopted = supervisor.load_status(self.config)
                c_rcpt_adopted = c_adopted[
                    supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                ]["rcpt-TASK-1"]
                self.assertEqual(c_rcpt_adopted["status"], "materialized")
                self.assertEqual(
                    (c_rcpt_adopted.get("replacement") or {}).get(
                        "worker_run_id"
                    ),
                    expected_run_id,
                )

    def test_receipt_only_reservation_adoption_and_legacy_cleanup_restart_and_promotion(
        self,
    ) -> None:
        def _crash_with_receipt_only(case_processes: list[subprocess.Popen[bytes]]) -> tuple[subprocess.Popen[bytes], str]:
            self._seed_restored_workers(
                [("TASK-1", "Codex", "Codex2", "in_progress")]
            )
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                def _launch_then_crash(scratch: dict[str, object]) -> bool:
                    self.assertTrue(supervisor.process_queue(self.config, scratch))
                    raise RuntimeError("simulated crash retaining launch receipt")

                with self.assertRaisesRegex(
                    RuntimeError, "simulated crash retaining launch receipt"
                ):
                    supervisor._run_reserved_runtime_phase(
                        self.config, "process_queue", _launch_then_crash
                    )

            self.assertEqual(len(case_processes), 1)
            crashed_proc = case_processes[0]
            crashed_run_id = f"replacement-{crashed_proc.pid}"
            self.assertTrue(supervisor.pid_is_alive(crashed_proc.pid))
            with runtime_state.runtime_state_update(self.config) as rt:
                res = rt["supervisor"]["runtime_phase_reservations"]["process_queue"]
                self.assertIn("launch_receipt", res)
                res.pop("launch_intent", None)
            return crashed_proc, crashed_run_id

        with (
            self.subTest(case="valid_receipt_only_restart"),
            self._case_env() as case_processes,
        ):
            crashed_proc, crashed_run_id = _crash_with_receipt_only(case_processes)
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                supervisor.run_once(self.config, quiet=True)
                supervisor.run_once(self.config, quiet=True)

            self.assertEqual(len(case_processes), 1)
            self.assertTrue(supervisor.pid_is_alive(crashed_proc.pid))
            rt_after = runtime_state.load_runtime_state(self.config)
            self.assertNotIn(
                "process_queue",
                (rt_after.get("supervisor") or {}).get("runtime_phase_reservations")
                or {},
            )
            self.assertEqual(set((rt_after.get("workers") or {}).keys()), {crashed_run_id})
            q_after = rt_after["queue"]["events"]["evt-restore-1"]
            self.assertEqual(q_after["status"], "started")
            self.assertEqual(q_after["run_id"], crashed_run_id)
            self.assertEqual(q_after["lease_owner"], crashed_run_id)
            r_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"]
            self.assertEqual(r_after["runtime_status"], "materialized")
            self.assertEqual(r_after["replacement"]["worker_run_id"], crashed_run_id)
            self.assertEqual(r_after["replacement"]["queue_event_id"], "evt-restore-1")
            c_after = supervisor.load_status(self.config)[
                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
            ]["rcpt-TASK-1"]
            self.assertEqual(c_after["status"], "materialized")
            self.assertEqual(c_after["replacement"]["worker_run_id"], crashed_run_id)
            self.assertEqual(c_after["replacement"]["queue_event_id"], "evt-restore-1")

        with (
            self.subTest(case="valid_receipt_only_locked_promotion"),
            self._case_env() as case_processes,
        ):
            crashed_proc, crashed_run_id = _crash_with_receipt_only(case_processes)
            stack, fake_drain, fake_batch = self._run_cycle_patches()
            with (
                stack,
                mock.patch.object(
                    supervisor,
                    "build_adapter",
                    side_effect=self._adapter_factory(case_processes),
                ),
                mock.patch.object(
                    supervisor, "sync_status_pipeline", side_effect=fake_drain
                ),
                mock.patch.object(
                    supervisor,
                    "sync_dispatched_task_status_batch",
                    side_effect=fake_batch,
                ),
            ):
                collected: list[tuple[dict[str, object], str | None, str | None]] = []
                with (
                    supervisor.runtime_state_lock(self.config),
                    supervisor.deferred_dispatch_status_syncs(collected),
                ):
                    adopted = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=True,
                    )
                self.assertIs(adopted, True)
                supervisor.run_once(self.config, quiet=True)
                supervisor.run_once(self.config, quiet=True)

            self.assertEqual(len(case_processes), 1)
            self.assertTrue(supervisor.pid_is_alive(crashed_proc.pid))
            rt_after = runtime_state.load_runtime_state(self.config)
            self.assertNotIn(
                "process_queue",
                (rt_after.get("supervisor") or {}).get("runtime_phase_reservations")
                or {},
            )
            self.assertEqual(set((rt_after.get("workers") or {}).keys()), {crashed_run_id})
            q_after = rt_after["queue"]["events"]["evt-restore-1"]
            self.assertEqual(q_after["status"], "started")
            self.assertEqual(q_after["run_id"], crashed_run_id)
            self.assertEqual(q_after["lease_owner"], crashed_run_id)
            r_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]["rcpt-TASK-1"]
            self.assertEqual(r_after["runtime_status"], "materialized")
            self.assertEqual(r_after["replacement"]["worker_run_id"], crashed_run_id)
            self.assertEqual(r_after["replacement"]["queue_event_id"], "evt-restore-1")
            c_after = supervisor.load_status(self.config)[
                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
            ]["rcpt-TASK-1"]
            self.assertEqual(c_after["status"], "materialized")
            self.assertEqual(c_after["replacement"]["worker_run_id"], crashed_run_id)
            self.assertEqual(c_after["replacement"]["queue_event_id"], "evt-restore-1")

        for locked in (False, True):
            for corruption in ("worker_none", "task_id_mismatch"):
                with (
                    self.subTest(
                        case="invalid_receipt_only_retained_blocks_redispatch",
                        locked=locked,
                        corruption=corruption,
                    ),
                    self._case_env() as case_processes,
                ):
                    crashed_proc, crashed_run_id = _crash_with_receipt_only(
                        case_processes
                    )
                    with runtime_state.runtime_state_update(self.config) as rt:
                        res = rt["supervisor"]["runtime_phase_reservations"][
                            "process_queue"
                        ]
                        if corruption == "worker_none":
                            res["launch_receipt"] = {"worker": None}
                        else:
                            res["launch_receipt"]["worker"]["task_id"] = "OTHER"

                    stack, fake_drain, fake_batch = self._run_cycle_patches()
                    with (
                        stack,
                        mock.patch.object(
                            supervisor,
                            "build_adapter",
                            side_effect=self._adapter_factory(case_processes),
                        ),
                        mock.patch.object(
                            supervisor, "sync_status_pipeline", side_effect=fake_drain
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_dispatched_task_status_batch",
                            side_effect=fake_batch,
                        ),
                    ):
                        if locked:
                            collected = []
                            with (
                                supervisor.runtime_state_lock(self.config),
                                supervisor.deferred_dispatch_status_syncs(collected),
                            ):
                                outcome = supervisor._recover_runtime_phase_reservation(
                                    self.config,
                                    "process_queue",
                                    runtime_admission_locked=True,
                                )
                        else:
                            outcome = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=False,
                            )
                        self.assertIs(outcome, False)
                        supervisor.run_once(self.config, quiet=True)
                        supervisor.run_once(self.config, quiet=True)

                    self.assertEqual(len(case_processes), 1)
                    self.assertTrue(supervisor.pid_is_alive(crashed_proc.pid))
                    rt_after = runtime_state.load_runtime_state(self.config)
                    self.assertIn(
                        "process_queue",
                        (rt_after.get("supervisor") or {}).get(
                            "runtime_phase_reservations"
                        )
                        or {},
                    )
                    self.assertNotIn(crashed_run_id, rt_after.get("workers") or {})
                    q_after = rt_after["queue"]["events"]["evt-restore-1"]
                    self.assertEqual(q_after["status"], "queued")
                    self.assertFalse(q_after.get("run_id"))
                    self.assertFalse(q_after.get("lease_owner"))
                    r_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    self.assertNotEqual(r_after.get("runtime_status"), "materialized")
                    self.assertFalse(
                        (r_after.get("replacement") or {}).get("worker_run_id")
                    )
                    c_after = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_after["status"], "reassigned")
                    self.assertFalse(
                        (c_after.get("replacement") or {}).get("worker_run_id")
                    )
                    self.assertFalse(
                        (c_after.get("replacement") or {}).get("queue_event_id")
                    )

        for locked in (False, True):
            with (
                self.subTest(case="legacy_no_launch_token_cleared", locked=locked),
                self._case_env() as _case_processes,
            ):
                with runtime_state.runtime_state_update(self.config) as rt:
                    rt.setdefault("supervisor", {}).setdefault(
                        "runtime_phase_reservations", {}
                    )["process_queue"] = {
                        "token": "legacy-no-launch",
                        "reserved_at": supervisor.utc_now(),
                    }
                if locked:
                    collected = []
                    with (
                        supervisor.runtime_state_lock(self.config),
                        supervisor.deferred_dispatch_status_syncs(collected),
                    ):
                        outcome = supervisor._recover_runtime_phase_reservation(
                            self.config,
                            "process_queue",
                            runtime_admission_locked=True,
                        )
                else:
                    outcome = supervisor._recover_runtime_phase_reservation(
                        self.config,
                        "process_queue",
                        runtime_admission_locked=False,
                    )
                self.assertIsNone(outcome)
                rt_after = runtime_state.load_runtime_state(self.config)
                self.assertNotIn(
                    "process_queue",
                    (rt_after.get("supervisor") or {}).get("runtime_phase_reservations")
                    or {},
                )

    def test_reservation_adoption_rejects_identity_generation_and_empty_receipt_bypass(
        self,
    ) -> None:
        cases = (
            "worker_snapshot_meta_generation_mismatch",
            "launch_intent_generation_mismatch",
            "launch_intent_recovery_receipt_mismatch",
            "explicit_none_worker_receipt_with_foreign_started_queue",
            "cleared_all_reservation_receipts_with_foreign_started_queue",
        )
        for mode in ("restart", "locked_promotion"):
            locked = mode == "locked_promotion"
            for case in cases:
                with (
                    self.subTest(mode=mode, case=case),
                    self._case_env() as case_processes,
                ):
                    self._seed_restored_workers(
                        [("TASK-1", "Codex", "Codex2", "in_progress")]
                    )
                    stack, fake_drain, fake_batch = self._run_cycle_patches()
                    with (
                        stack,
                        mock.patch.object(
                            supervisor,
                            "build_adapter",
                            side_effect=self._adapter_factory(case_processes),
                        ),
                        mock.patch.object(
                            supervisor, "sync_status_pipeline", side_effect=fake_drain
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_dispatched_task_status_batch",
                            side_effect=fake_batch,
                        ),
                    ):
                        def _launch_then_crash(scratch: dict[str, object]) -> bool:
                            self.assertTrue(
                                supervisor.process_queue(self.config, scratch)
                            )
                            raise RuntimeError(
                                f"simulated crash for {case}"
                            )

                        with self.assertRaisesRegex(
                            RuntimeError, f"simulated crash for {case}"
                        ):
                            supervisor._run_reserved_runtime_phase(
                                self.config, "process_queue", _launch_then_crash
                            )

                        self.assertEqual(len(case_processes), 1)
                        crashed_proc = case_processes[0]
                        crashed_run_id = f"replacement-{crashed_proc.pid}"
                        foreign_queue = case in {
                            "explicit_none_worker_receipt_with_foreign_started_queue",
                            "cleared_all_reservation_receipts_with_foreign_started_queue",
                        }
                        with runtime_state.runtime_state_update(self.config) as rt:
                            res = rt["supervisor"]["runtime_phase_reservations"][
                                "process_queue"
                            ]
                            worker = res["launch_receipt"]["worker"]
                            intent = res["launch_intent"]
                            if case == "worker_snapshot_meta_generation_mismatch":
                                worker["request_snapshot"]["metadata"][
                                    "task_generation"
                                ] += 1
                            elif case == "launch_intent_generation_mismatch":
                                intent["task_generation"] += 1
                            elif case == "launch_intent_recovery_receipt_mismatch":
                                intent["recovery_receipt_id"] = "rcpt-OTHER"
                            elif (
                                case
                                == "explicit_none_worker_receipt_with_foreign_started_queue"
                            ):
                                q = rt["queue"]["events"]["evt-restore-1"]
                                q["status"] = "started"
                                q["run_id"] = "foreign-run"
                                q["lease_owner"] = "foreign-run"
                                worker["recovery_receipt_id"] = None
                            elif (
                                case
                                == "cleared_all_reservation_receipts_with_foreign_started_queue"
                            ):
                                q = rt["queue"]["events"]["evt-restore-1"]
                                q["status"] = "started"
                                q["run_id"] = "foreign-run"
                                q["lease_owner"] = "foreign-run"
                                worker["recovery_receipt_id"] = None
                                if isinstance(worker.get("metadata"), dict):
                                    worker["metadata"].pop(
                                        "recovery_receipt_id", None
                                    )
                                if isinstance(
                                    worker.get("request_snapshot"), dict
                                ) and isinstance(
                                    worker["request_snapshot"].get("metadata"), dict
                                ):
                                    worker["request_snapshot"]["metadata"].pop(
                                        "recovery_receipt_id", None
                                    )
                                intent.pop("recovery_receipt_id", None)
                                if isinstance(intent.get("event"), dict):
                                    intent["event"].pop("recovery_receipt_id", None)
                                if isinstance(
                                    intent.get("request_snapshot"), dict
                                ) and isinstance(
                                    intent["request_snapshot"].get("metadata"), dict
                                ):
                                    intent["request_snapshot"]["metadata"].pop(
                                        "recovery_receipt_id", None
                                    )

                        if locked:
                            collected = []
                            with (
                                supervisor.runtime_state_lock(self.config),
                                supervisor.deferred_dispatch_status_syncs(collected),
                            ):
                                outcome = supervisor._recover_runtime_phase_reservation(
                                    self.config,
                                    "process_queue",
                                    runtime_admission_locked=True,
                                )
                        else:
                            outcome = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=False,
                            )
                        self.assertIs(outcome, False)

                        # Verify rejection itself left queue, workers, reservation, and receipts intact.
                        rt_after_reject = runtime_state.load_runtime_state(self.config)
                        self.assertIn(
                            "process_queue",
                            (rt_after_reject.get("supervisor") or {}).get(
                                "runtime_phase_reservations"
                            )
                            or {},
                        )
                        self.assertNotIn(
                            crashed_run_id, rt_after_reject.get("workers") or {}
                        )
                        q_after_reject = rt_after_reject["queue"]["events"][
                            "evt-restore-1"
                        ]
                        if foreign_queue:
                            self.assertEqual(q_after_reject["status"], "started")
                            self.assertEqual(q_after_reject["run_id"], "foreign-run")
                            self.assertEqual(
                                q_after_reject["lease_owner"], "foreign-run"
                            )
                        else:
                            self.assertEqual(q_after_reject["status"], "queued")
                            self.assertFalse(q_after_reject.get("run_id"))
                            self.assertFalse(q_after_reject.get("lease_owner"))

                        supervisor.run_once(self.config, quiet=True)
                        supervisor.run_once(self.config, quiet=True)

                        self.assertEqual(len(case_processes), 1)
                        rt_after = runtime_state.load_runtime_state(self.config)
                        self.assertIn(
                            "process_queue",
                            (rt_after.get("supervisor") or {}).get(
                                "runtime_phase_reservations"
                            )
                            or {},
                        )
                        self.assertNotIn(crashed_run_id, rt_after.get("workers") or {})
                        q_after = rt_after["queue"]["events"]["evt-restore-1"]
                        if not foreign_queue:
                            self.assertEqual(q_after["status"], "queued")
                            self.assertFalse(q_after.get("run_id"))
                            self.assertFalse(q_after.get("lease_owner"))
                        else:
                            self.assertNotEqual(q_after.get("run_id"), crashed_run_id)
                            self.assertNotEqual(
                                q_after.get("lease_owner"), crashed_run_id
                            )
                        r_after = rt_after[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                            "rcpt-TASK-1"
                        ]
                        self.assertNotEqual(
                            r_after.get("runtime_status"), "materialized"
                        )
                        self.assertFalse(
                            (r_after.get("replacement") or {}).get("worker_run_id")
                        )
                        c_after = supervisor.load_status(self.config)[
                            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                        ]["rcpt-TASK-1"]
                        self.assertEqual(c_after["status"], "reassigned")
                        self.assertFalse(
                            (c_after.get("replacement") or {}).get("worker_run_id")
                        )
                        self.assertFalse(
                            (c_after.get("replacement") or {}).get("queue_event_id")
                        )

    def test_same_event_replay_blocks_missing_empty_or_conflicting_receipt_preserves_handoff(
        self,
    ) -> None:
        cases = (
            "empty_intent_metadata_receipt",
            "removed_intent_and_metadata_receipt",
            "removed_all_queue_and_intent_receipts",
            "conflicting_intent_metadata_receipt",
            "positive_different_event_review_handoff",
        )
        for case in cases:
            with self.subTest(case=case), self._case_env() as case_processes:
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                ):
                    outcome: dict[str, bool] = {}
                    self.assertTrue(
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=outcome
                            ),
                        )
                    )
                    self.assertTrue(outcome.get("launched"))
                    self.assertEqual(len(case_processes), 1)
                    owner_proc = case_processes[0]
                    owner_run_id = f"replacement-{owner_proc.pid}"

                    self._terminate_and_reap([owner_proc])
                    with runtime_state.runtime_state_update(self.config) as rt:
                        rt["workers"][owner_run_id]["status"] = "completed"
                        q_old = rt["queue"]["events"]["evt-restore-1"]
                        q_old["status"] = "completed"

                    if case == "positive_different_event_review_handoff":
                        status = supervisor.load_status(self.config)
                        task = next(t for t in status["tasks"] if t["id"] == "TASK-1")
                        task["status"] = "review"
                        task["delivery_binding"] = (
                            test_supervisor.review_admission_binding()
                        )
                        self._seed_canonical(status)

                        rt_plan = runtime_state.load_runtime_state(self.config)
                        status_plan = supervisor.load_status(self.config)
                        plan = supervisor.build_dispatch_plan(
                            self.config,
                            rt_plan,
                            status_plan,
                            supervisor.queue_events(rt_plan),
                            live_total=0,
                        )
                        self.assertEqual(len(plan["events"]), 1)
                        self.assertEqual(
                            plan["events"][0]["reason"], supervisor.REASON_REVIEW_READY
                        )
                        self.assertEqual(plan["events"][0]["target_agent"], "Codex2")
                        self.assertTrue(
                            supervisor.reserve_dispatch_plan(
                                self.config, rt_plan, plan
                            )
                        )
                        review_event_id = next(
                            eid
                            for eid in rt_plan["queue"]["events"]
                            if eid != "evt-restore-1"
                        )
                        runtime_state.save_runtime_state(self.config, rt_plan)

                        review_outcome: dict[str, bool] = {}
                        self.assertTrue(
                            supervisor._run_reserved_runtime_phase(
                                self.config,
                                "process_queue",
                                lambda scratch: supervisor.process_queue(
                                    self.config, scratch, delivery_outcome=review_outcome
                                ),
                            )
                        )
                        self.assertTrue(review_outcome.get("launched"))
                        self.assertEqual(len(case_processes), 2)
                        reviewer_proc = case_processes[1]
                        reviewer_run_id = f"replacement-{reviewer_proc.pid}"
                        self.assertTrue(supervisor.pid_is_alive(reviewer_proc.pid))
                        rt_after = runtime_state.load_runtime_state(self.config)
                        self.assertEqual(
                            rt_after["queue"]["events"][review_event_id]["run_id"],
                            reviewer_run_id,
                        )
                        self.assertEqual(
                            rt_after["workers"][reviewer_run_id]["agent_id"],
                            "codex2",
                        )
                    else:
                        with runtime_state.runtime_state_update(self.config) as rt:
                            q_old = rt["queue"]["events"]["evt-restore-1"]
                            q_old["status"] = "queued"
                            q_old["run_id"] = None
                            q_old["lease_owner"] = None
                            intent = q_old.setdefault("intent", {})
                            intent_meta = intent.setdefault("metadata", {})
                            if case == "empty_intent_metadata_receipt":
                                q_old["recovery_receipt_id"] = "rcpt-TASK-1"
                                intent["recovery_receipt_id"] = "rcpt-TASK-1"
                                intent_meta["recovery_receipt_id"] = ""
                            elif case == "removed_intent_and_metadata_receipt":
                                q_old["recovery_receipt_id"] = "rcpt-TASK-1"
                                intent.pop("recovery_receipt_id", None)
                                intent_meta.pop("recovery_receipt_id", None)
                            elif case == "removed_all_queue_and_intent_receipts":
                                q_old.pop("recovery_receipt_id", None)
                                intent.pop("recovery_receipt_id", None)
                                intent_meta.pop("recovery_receipt_id", None)
                            elif case == "conflicting_intent_metadata_receipt":
                                q_old["recovery_receipt_id"] = "rcpt-TASK-1"
                                intent["recovery_receipt_id"] = "rcpt-TASK-1"
                                intent_meta["recovery_receipt_id"] = "rcpt-OTHER"

                        replay_outcome: dict[str, bool] = {}
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch, delivery_outcome=replay_outcome
                            ),
                        )
                        self.assertFalse(replay_outcome.get("launched", False))
                        self.assertEqual(len(case_processes), 1)
                        started_events = [
                            ev
                            for ev in self._read_activity_events()
                            if ev.get("type") == "worker_started"
                        ]
                        self.assertEqual(len(started_events), 1)
                        rt_after = runtime_state.load_runtime_state(self.config)
                        q_after = rt_after["queue"]["events"]["evt-restore-1"]
                        self.assertEqual(q_after["status"], "completed")
                        self.assertEqual(
                            q_after.get("skip_reason"),
                            "task_generation_changed_before_launch",
                        )

                    rt_final = runtime_state.load_runtime_state(self.config)
                    r_final = rt_final[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][
                        "rcpt-TASK-1"
                    ]
                    self.assertEqual(r_final["runtime_status"], "materialized")
                    self.assertEqual(
                        r_final["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        r_final["replacement"]["worker_run_id"], owner_run_id
                    )
                    c_final = supervisor.load_status(self.config)[
                        supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                    ]["rcpt-TASK-1"]
                    self.assertEqual(c_final["status"], "materialized")
                    self.assertEqual(
                        c_final["replacement"]["queue_event_id"], "evt-restore-1"
                    )
                    self.assertEqual(
                        c_final["replacement"]["worker_run_id"], owner_run_id
                    )

    def test_reservation_adoption_validates_process_generation_actor_and_active_peer(
        self,
    ) -> None:
        cases = (
            "mutated_run_id_stale_process_generation",
            "mutated_worker_agent_id",
            "concurrent_active_same_task_receipt_other_event",
            "positive_legacy_without_process_fields",
            "positive_terminal_completed_worker_without_process_fields",
        )
        for mode in ("restart", "locked_promotion"):
            locked = mode == "locked_promotion"
            for case in cases:
                with (
                    self.subTest(mode=mode, case=case),
                    self._case_env() as case_processes,
                ):
                    self._seed_restored_workers(
                        [("TASK-1", "Codex", "Codex2", "in_progress")]
                    )
                    stack, fake_drain, fake_batch = self._run_cycle_patches()
                    with (
                        stack,
                        mock.patch.object(
                            supervisor,
                            "build_adapter",
                            side_effect=self._adapter_factory(case_processes),
                        ),
                        mock.patch.object(
                            supervisor, "sync_status_pipeline", side_effect=fake_drain
                        ),
                        mock.patch.object(
                            supervisor,
                            "sync_dispatched_task_status_batch",
                            side_effect=fake_batch,
                        ),
                    ):
                        def _launch_then_crash(scratch: dict[str, object]) -> bool:
                            self.assertTrue(
                                supervisor.process_queue(self.config, scratch)
                            )
                            raise RuntimeError(f"simulated crash for {case}")

                        with self.assertRaisesRegex(
                            RuntimeError, f"simulated crash for {case}"
                        ):
                            supervisor._run_reserved_runtime_phase(
                                self.config, "process_queue", _launch_then_crash
                            )

                        self.assertEqual(len(case_processes), 1)
                        crashed_proc = case_processes[0]
                        crashed_run_id = f"replacement-{crashed_proc.pid}"
                        peer_run_id = ""
                        if case == "concurrent_active_same_task_receipt_other_event":
                            peer_proc = subprocess.Popen(
                                [sys.executable, "-c", "import time; time.sleep(300)"],
                                start_new_session=True,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            case_processes.append(peer_proc)
                            self._all_spawned_processes.append(peer_proc)
                            peer_run_id = f"replacement-{peer_proc.pid}"
                            peer_ticks = supervisor.worker_pid_start_ticks(peer_proc.pid)
                            self.assertIsNotNone(peer_ticks)
                            peer_proc_gen = supervisor.worker_process_generation_id(
                                task_id="TASK-1",
                                worker_run_id=peer_run_id,
                                queue_event_id="evt-restore-other",
                                pid=peer_proc.pid,
                                pid_start_ticks=int(peer_ticks),
                            )
                        elif (
                            case
                            == "positive_terminal_completed_worker_without_process_fields"
                        ):
                            self._terminate_and_reap([crashed_proc])

                        with runtime_state.runtime_state_update(self.config) as rt:
                            res = rt["supervisor"]["runtime_phase_reservations"][
                                "process_queue"
                            ]
                            worker = res["launch_receipt"]["worker"]
                            if case == "mutated_run_id_stale_process_generation":
                                worker["run_id"] = "foreign-run"
                            elif case == "mutated_worker_agent_id":
                                worker["agent_id"] = "codex2"
                            elif (
                                case
                                == "concurrent_active_same_task_receipt_other_event"
                            ):
                                future_expiry = _iso_after(1800)
                                peer_worker = copy.deepcopy(worker)
                                peer_worker.update(
                                    {
                                        "run_id": peer_run_id,
                                        "queue_event_id": "evt-restore-other",
                                        "pid": case_processes[1].pid,
                                        "pid_start_ticks": peer_ticks,
                                        "process_generation": peer_proc_gen,
                                        "status": "running",
                                        "agent_id": "codex",
                                        "logical_agent_id": "codex",
                                        "recovery_receipt_id": "rcpt-TASK-1",
                                        "lease_expires_at": future_expiry,
                                    }
                                )
                                rt.setdefault("workers", {})[peer_run_id] = peer_worker
                                base_q = copy.deepcopy(
                                    rt["queue"]["events"]["evt-restore-1"]
                                )
                                base_q.update(
                                    {
                                        "event_id": "evt-restore-other",
                                        "status": "started",
                                        "run_id": peer_run_id,
                                        "lease_owner": peer_run_id,
                                        "lease_expires_at": future_expiry,
                                        "recovery_receipt_id": "rcpt-TASK-1",
                                    }
                                )
                                if isinstance(base_q.get("intent"), dict):
                                    base_q["intent"]["event_id"] = "evt-restore-other"
                                    base_q["intent"]["recovery_receipt_id"] = (
                                        "rcpt-TASK-1"
                                    )
                                rt["queue"]["events"]["evt-restore-other"] = base_q
                            elif case == "positive_legacy_without_process_fields":
                                worker.pop("pid_start_ticks", None)
                                worker.pop("process_generation", None)
                            elif (
                                case
                                == "positive_terminal_completed_worker_without_process_fields"
                            ):
                                worker["status"] = "completed"
                                worker["pid"] = None
                                worker["pid_start_ticks"] = None
                                worker["process_generation"] = None

                        if locked:
                            collected: list[dict[str, object]] = []
                            with (
                                supervisor.runtime_state_lock(self.config),
                                supervisor.deferred_dispatch_status_syncs(collected),
                            ):
                                outcome = supervisor._recover_runtime_phase_reservation(
                                    self.config,
                                    "process_queue",
                                    runtime_admission_locked=True,
                                )
                        else:
                            outcome = supervisor._recover_runtime_phase_reservation(
                                self.config,
                                "process_queue",
                                runtime_admission_locked=False,
                            )

                        is_positive = case.startswith("positive_")
                        if is_positive:
                            self.assertIs(outcome, True)
                            rt_after = runtime_state.load_runtime_state(self.config)
                            self.assertNotIn(
                                "process_queue",
                                (rt_after.get("supervisor") or {}).get(
                                    "runtime_phase_reservations"
                                )
                                or {},
                            )
                            q_after = rt_after["queue"]["events"]["evt-restore-1"]
                            expected_q_status = (
                                "completed"
                                if case
                                == "positive_terminal_completed_worker_without_process_fields"
                                else "started"
                            )
                            self.assertEqual(q_after["status"], expected_q_status)
                            self.assertEqual(q_after["run_id"], crashed_run_id)
                            if case == "positive_legacy_without_process_fields":
                                self.assertIn(crashed_run_id, rt_after["workers"])
                            c_after = supervisor.load_status(self.config)[
                                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                            ]["rcpt-TASK-1"]
                            self.assertEqual(c_after["status"], "materialized")
                            self.assertEqual(
                                c_after["replacement"]["worker_run_id"], crashed_run_id
                            )
                            self.assertEqual(
                                c_after["replacement"]["queue_event_id"],
                                "evt-restore-1",
                            )
                        else:
                            self.assertIs(outcome, False)
                            c_after_reject = supervisor.load_status(self.config)[
                                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                            ]["rcpt-TASK-1"]
                            self.assertEqual(c_after_reject["status"], "reassigned")
                            self.assertFalse(
                                (c_after_reject.get("replacement") or {}).get(
                                    "worker_run_id"
                                )
                            )
                            expected_proc_count = (
                                2
                                if case
                                == "concurrent_active_same_task_receipt_other_event"
                                else 1
                            )
                            supervisor.run_once(self.config, quiet=True)
                            supervisor.run_once(self.config, quiet=True)
                            self.assertEqual(len(case_processes), expected_proc_count)
                            rt_after = runtime_state.load_runtime_state(self.config)
                            self.assertIn(
                                "process_queue",
                                (rt_after.get("supervisor") or {}).get(
                                    "runtime_phase_reservations"
                                )
                                or {},
                            )
                            self.assertNotIn("foreign-run", rt_after.get("workers") or {})
                            self.assertNotIn(
                                crashed_run_id, rt_after.get("workers") or {}
                            )
                            c_after = supervisor.load_status(self.config)[
                                supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                            ]["rcpt-TASK-1"]
                            if (
                                case
                                == "concurrent_active_same_task_receipt_other_event"
                            ):
                                self.assertEqual(
                                    set(rt_after.get("workers") or {}), {peer_run_id}
                                )
                                self.assertEqual(c_after["status"], "materialized")
                                self.assertEqual(
                                    c_after["replacement"]["worker_run_id"], peer_run_id
                                )
                                self.assertEqual(
                                    c_after["replacement"]["queue_event_id"],
                                    "evt-restore-other",
                                )
                            else:
                                self.assertEqual(c_after["status"], "reassigned")
                                self.assertFalse(
                                    (c_after.get("replacement") or {}).get(
                                        "worker_run_id"
                                    )
                                )

    def test_reconcile_backfill_rejects_contradictory_generation_or_actor_and_allows_valid(
        self,
    ) -> None:
        cases = (
            "worker_snapshot_meta_generation_mismatch",
            "worker_agent_id_mismatch",
            "positive_valid_committed_worker",
        )
        for case in cases:
            with self.subTest(case=case), self._case_env() as case_processes:
                self._seed_restored_workers(
                    [("TASK-1", "Codex", "Codex2", "in_progress")]
                )
                orig_mark = supervisor.mark_worker_recovery_materialized
                calls = {"count": 0}

                def _fail_first_mark(*args, **kwargs):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise RuntimeError("injected post-CAS materialization error")
                    return orig_mark(*args, **kwargs)

                stack, fake_drain, fake_batch = self._run_cycle_patches()
                with (
                    stack,
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        side_effect=self._adapter_factory(case_processes),
                    ),
                    mock.patch.object(
                        supervisor, "sync_status_pipeline", side_effect=fake_drain
                    ),
                    mock.patch.object(
                        supervisor,
                        "sync_dispatched_task_status_batch",
                        side_effect=fake_batch,
                    ),
                    mock.patch.object(
                        supervisor,
                        "mark_worker_recovery_materialized",
                        side_effect=_fail_first_mark,
                    ),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "injected post-CAS materialization error"
                    ):
                        supervisor._run_reserved_runtime_phase(
                            self.config,
                            "process_queue",
                            lambda scratch: supervisor.process_queue(
                                self.config, scratch
                            ),
                        )
                    self.assertEqual(len(case_processes), 1)
                    owner_run_id = f"replacement-{case_processes[0].pid}"

                    with runtime_state.runtime_state_update(self.config) as rt:
                        worker = rt["workers"][owner_run_id]
                        if case == "worker_snapshot_meta_generation_mismatch":
                            worker["request_snapshot"]["metadata"][
                                "task_generation"
                            ] = 2
                        elif case == "worker_agent_id_mismatch":
                            worker["agent_id"] = "codex2"

                    rt_for_reconcile = runtime_state.load_runtime_state(self.config)
                    supervisor.reconcile_pending_worker_recoveries(
                        self.config, rt_for_reconcile
                    )
                    runtime_state.save_runtime_state(self.config, rt_for_reconcile)

                    if case == "positive_valid_committed_worker":
                        c_after = supervisor.load_status(self.config)[
                            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                        ]["rcpt-TASK-1"]
                        self.assertEqual(c_after["status"], "materialized")
                        self.assertEqual(
                            c_after["replacement"]["worker_run_id"], owner_run_id
                        )
                        self.assertEqual(
                            c_after["replacement"]["queue_event_id"], "evt-restore-1"
                        )
                        self.assertEqual(len(case_processes), 1)
                    else:
                        supervisor.run_once(self.config, quiet=True)
                        c_after = supervisor.load_status(self.config)[
                            supervisor.WORKER_RECOVERY_RECEIPTS_KEY
                        ]["rcpt-TASK-1"]
                        self.assertEqual(c_after["status"], "reassigned")
                        self.assertFalse(
                            (c_after.get("replacement") or {}).get("worker_run_id")
                        )
                        self.assertEqual(len(case_processes), 1)


if __name__ == "__main__":
    unittest.main()
