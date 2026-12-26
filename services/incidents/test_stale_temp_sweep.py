"""Stale temp sweep for the incident stores (RC3: killed write leaves a temp)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from services.foundation.reliable_delivery import sweep_stale_temp_siblings
from services.incident.incident import IncidentStore
from services.incidents.consumer import (
    DurableDeliveredIncidentsStore,
    DurableDownstreamWorkStore,
)

HEX = "0123456789abcdef0123456789abcdef"


def _age(path: Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


def _leftover(path: Path, name: str, *, older: bool) -> Path:
    temp = path.with_name(name)
    temp.write_text("partial")
    base = path.stat().st_mtime_ns if path.exists() else 10**18
    _age(temp, base - 10**9 if older else base + 10**9)
    return temp


def _seed(path: Path) -> IncidentStore:
    store = IncidentStore(path=path)
    with store._write_guard():
        store._save(aggregate_type="incident", record_id="x", expected_snapshot=None)
    assert path.exists()
    return store


def _files(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir() if not p.name.endswith((".lock", ".flock"))}


def test_incident_store_restart_sweeps_killed_write(tmp_path):
    path = tmp_path / "incidents.json"
    _seed(path)
    killed = [
        _leftover(path, f".incidents.json.{HEX}.tmp", older=True),
        _leftover(path, ".incidents.json.tmp", older=True),
    ]
    IncidentStore(path=path)
    assert _files(tmp_path) == {"incidents.json"}
    assert not any(p.exists() for p in killed)


def test_incident_store_keeps_newer_temp_and_foreign_and_symlink(tmp_path):
    path = tmp_path / "incidents.json"
    _seed(path)
    newer = _leftover(path, f".incidents.json.{HEX}.tmp", older=False)
    foreign = _leftover(path, f".other.json.{HEX}.tmp", older=True)
    similar = _leftover(path, "incidents.json.bak", older=True)
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    link = tmp_path / f".incidents.json.{'f' * 32}.tmp"
    link.symlink_to(target)
    IncidentStore(path=path)
    assert newer.exists() and foreign.exists() and similar.exists()
    assert link.is_symlink() and target.read_text() == "keep"
    assert path.exists()


def test_incident_store_concurrent_writers_are_not_broken(tmp_path):
    path = tmp_path / "incidents.json"
    stores = [IncidentStore(path=path) for _ in range(4)]
    errors: list[BaseException] = []

    def work(store):
        try:
            for _ in range(20):
                with store._write_guard():
                    store._save(
                        aggregate_type="incident",
                        record_id="x",
                        expected_snapshot=None,
                    )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    json.loads(path.read_text())
    assert _files(tmp_path) == {"incidents.json"}


def _consumer_store_cases(tmp_path):
    delivered = tmp_path / "delivered.json"
    work = tmp_path / "work.json"
    return [
        (delivered, lambda: DurableDeliveredIncidentsStore(delivered), lambda s: s.add("inc-1")),
        (work, lambda: DurableDownstreamWorkStore(work), lambda s: s.record_pending_work({"incident_id": "i"})),
    ]


def test_consumer_stores_killed_write_then_restart_leaves_one_real_file(tmp_path):
    for path, make, write in _consumer_store_cases(tmp_path):
        write(make())
        old_style = _leftover(path, path.with_suffix(".tmp").name, older=True)
        legacy = _leftover(path, f"{path.name}.{HEX}.tmp", older=True)
        write(make())  # restart then write
        assert not old_style.exists() and not legacy.exists()
        assert path.exists()
    assert _files(tmp_path) == {"delivered.json", "work.json"}


def test_consumer_stores_keep_newer_temp_and_foreign_file(tmp_path):
    for path, make, write in _consumer_store_cases(tmp_path):
        write(make())
        newer = _leftover(path, f"{path.name}.{HEX}.tmp", older=False)
        foreign = _leftover(path, f"{path.name}.{HEX}.bak", older=True)
        write(make())
        assert newer.exists() and foreign.exists()


def test_consumer_store_concurrent_writers(tmp_path):
    path = tmp_path / "delivered.json"
    stores = [DurableDeliveredIncidentsStore(path) for _ in range(4)]

    def work(i, store):
        for n in range(15):
            store.add(f"inc-{i}-{n}")

    threads = [threading.Thread(target=work, args=(i, s)) for i, s in enumerate(stores)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert isinstance(json.loads(path.read_text()), list)
    assert _files(tmp_path) == {"delivered.json"}


def test_helper_never_removes_real_file_or_directories(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{}")
    (tmp_path / f".s.json.{HEX}.tmp").mkdir()
    assert sweep_stale_temp_siblings(path, keep_newer=True) == []
    assert path.read_text() == "{}"


def test_incidents_legacy_outbox_startup_sweep(tmp_path, caplog, monkeypatch):
    import logging

    monkeypatch.setenv("INCIDENTS_DATA_DIR", str(tmp_path / "inc_main_boot"))
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime-manager.invalid")
    from services.incidents import main as incidents_main

    outbox = tmp_path / "incidents_outbox.json"
    outbox.write_text("{}")
    old_named = _leftover(outbox, ".incidents_outbox.json.58ihahrj.tmp", older=True)
    old_hex = _leftover(outbox, f".incidents_outbox.json.{HEX}.tmp", older=True)
    newer = _leftover(outbox, f".incidents_outbox.json.{'a' * 32}.tmp", older=False)
    with caplog.at_level(logging.WARNING, logger="services.foundation.reliable_delivery"):
        removed = incidents_main.sweep_legacy_store_stale_temps(tmp_path)
    assert set(removed) == {old_named, old_hex}
    assert outbox.exists() and newer.exists()
    assert str(old_named) in caplog.text and str(newer) in caplog.text


def test_evolution_startup_sweep_removes_legacy_named_temps(tmp_path):
    import importlib
    import os

    os.environ.setdefault("EVOLUTION_DATA_DIR", str(tmp_path / "evo_boot"))
    os.environ.setdefault("INCIDENT_DATA_DIR", str(tmp_path / "inc_boot"))
    evo_main = importlib.import_module("services.evolution.main")

    evo_dir = tmp_path / "evolution"
    evo_dir.mkdir()
    decisions = evo_dir / "decisions.json"
    decisions.write_text("{}")
    inbox = evo_dir / "proposal_delivery_inbox.json"
    inbox.write_text("{}")
    programs = evo_dir / "programs.json"
    programs.write_text("{}")

    old_dec = _leftover(decisions, ".decisions.json.58ihahrj.tmp", older=True)
    newer_dec = _leftover(decisions, ".decisions.json.gdh71twj.tmp", older=False)
    old_inbox = _leftover(inbox, ".proposal_delivery_inbox.json.abcd1234.tmp", older=True)
    old_prog = _leftover(programs, f".programs.json.{HEX}.tmp", older=True)

    removed = evo_main.sweep_evolution_stale_temps(evo_dir)
    assert set(removed) == {old_dec, old_inbox, old_prog}
    assert decisions.exists() and inbox.exists() and programs.exists()
    assert newer_dec.exists()
    assert (evo_dir / ".decisions.json.lock").exists()
    assert (evo_dir / ".programs.json.flock").exists()


def test_deployment_startup_sweep_removes_pid_hex_outbox_lease_temps(tmp_path):
    import importlib
    import os

    os.environ.setdefault("DEPLOYMENT_DATA_DIR", str(tmp_path / "dep_boot"))
    dep_service = importlib.import_module("services.deployment.service")

    gov_dir = tmp_path / "governance"
    gov_dir.mkdir()
    lease = gov_dir / "deployment_outbox_leases.json"
    lease.write_text("{}")
    empty_tmp = _leftover(lease, f".deployment_outbox_leases.json.1.{HEX}.tmp", older=True)
    empty_tmp.write_text("")
    _age(empty_tmp, lease.stat().st_mtime_ns - 10**9)
    nonempty_tmp = _leftover(lease, f".deployment_outbox_leases.json.1.{'b' * 32}.tmp", older=True)
    nonempty_tmp.write_bytes(b"x" * 1024)
    _age(nonempty_tmp, lease.stat().st_mtime_ns - 10**9)
    newer = _leftover(lease, f".deployment_outbox_leases.json.1.{'c' * 32}.tmp", older=False)

    removed = dep_service.sweep_deployment_stale_temps(gov_dir)
    assert set(removed) == {empty_tmp, nonempty_tmp}
    assert lease.exists() and newer.exists()
    assert (gov_dir / "deployment_outbox_leases.json.lock").exists()


def test_reconciliation_drift_store_and_consumer_sweep_on_init(tmp_path):
    import importlib.util
    import sys
    from unittest import mock

    rd_dir = Path(__file__).resolve().parent.parent / "reconciliation-drift"
    for entry in (str(rd_dir),):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    def _load(mod_name: str):
        spec = importlib.util.spec_from_file_location(f"rd_init_sweep_{mod_name}", rd_dir / f"{mod_name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    store_mod = _load("store")
    consumer_mod = _load("consumer")

    # 1. ReconciliationDriftStore JSON init sweeps >24h corrupt legacy leftovers without writing, keeping recent temps
    import time

    evals = tmp_path / "drift_evaluations.json"
    evals.write_text("{}")
    old_eval = _leftover(evals, ".drift_evaluations.json.g_lev0lp.tmp", older=True)
    _age(old_eval, time.time_ns() - 48 * 3600 * 10**9)
    recent_older_eval = _leftover(evals, ".drift_evaluations.json.r1h2o3l4.tmp", older=True)
    _age(recent_older_eval, time.time_ns() - 3600 * 10**9)
    newer_eval = _leftover(evals, ".drift_evaluations.json.z1y2x3w4.tmp", older=False)
    store_mod.ReconciliationDriftStore(tmp_path)
    assert not old_eval.exists() and recent_older_eval.exists() and newer_eval.exists() and evals.exists()

    # 2. PostgresReconciliationDriftStore init also sweeps >24h legacy JSON leftovers
    pg_dir = tmp_path / "pg_rd"
    pg_dir.mkdir()
    pg_evals = pg_dir / "drift_evaluations.json"
    pg_evals.write_text("{}")
    pg_old_eval = _leftover(pg_evals, ".drift_evaluations.json.g_lev0lp.tmp", older=True)
    _age(pg_old_eval, time.time_ns() - 48 * 3600 * 10**9)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=mock.MagicMock()):
        store_mod.PostgresReconciliationDriftStore(pg_dir, dsn="postgresql://unused")
    assert not pg_old_eval.exists() and pg_evals.exists()

    # 3. ConsumerWorkerState init sweeps stale temp without writing
    cstate = tmp_path / "consumer-worker-state.json"
    cstate.write_text(json.dumps({"version": 2, "pending": {}, "dead_letters": {}, "completed": {}}))
    old_cs = _leftover(cstate, ".consumer-worker-state.json.gdh71twj.tmp", older=True)
    newer_cs = _leftover(cstate, ".consumer-worker-state.json.abcd1234.tmp", older=False)
    consumer_mod.ConsumerWorkerState(cstate)
    assert not old_cs.exists() and newer_cs.exists() and cstate.exists()


def test_paper_fleet_reconciler_sweeps_retired_binding_temps_only(tmp_path):
    import time
    from services.paper_fleet_reconciler.paper_fleet_reconciler import (
        PaperFleetReconciler,
        _binding_state_filename,
        paper_account_state_filename,
    )

    old_ns = time.time_ns() - 48 * 3600 * 10**9
    reconciler = PaperFleetReconciler(performance_state_root=str(tmp_path), poll_interval_seconds=999)
    retired_name = "rb-f1a24f4787b54d8285ebd7426e6c2f71-b3128d498c84.json"
    retired_outbox = tmp_path / f"{retired_name}.lifecycle-outbox.json"
    retired_outbox.write_text("{}")
    old_retired_tmp = _leftover(retired_outbox, f"{retired_outbox.name}.{HEX}.tmp", older=True)
    _age(old_retired_tmp, old_ns)
    newer_retired_tmp = _leftover(retired_outbox, f"{retired_outbox.name}.{'d' * 32}.tmp", older=False)

    active_binding = {
        "binding_id": "rb-active",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "capital_pool_id": "pool-1",
        "persona_capital_binding_id": "pcb-1",
        "runtime_id": "rt-1",
        "artifact_id": "art-1",
        "artifact_version": "1",
        "plan_id": "plan-1",
    }
    active_outbox = tmp_path / f"{_binding_state_filename('rb-active')}.lifecycle-outbox.json"
    active_outbox.write_text("{}")
    active_tmp = _leftover(active_outbox, f"{active_outbox.name}.{HEX}.tmp", older=True)
    _age(active_tmp, old_ns)

    acct_file = tmp_path / paper_account_state_filename(active_binding)
    acct_file.write_text("{}")
    acct_tmp = _leftover(acct_file, f"{acct_file.name}.{HEX}.tmp", older=True)
    _age(acct_tmp, old_ns)

    removed = reconciler._sweep_inactive_binding_stale_temps(
        desired_bindings={"rb-active": active_binding},
        active_ids={"rb-active"},
    )
    assert removed == [old_retired_tmp]
    assert not old_retired_tmp.exists()
    assert retired_outbox.exists()
    assert newer_retired_tmp.exists()
    assert active_tmp.exists()
    assert acct_tmp.exists()


def test_paper_fleet_reconciler_preserves_recent_pending_and_unverifiable_temps(tmp_path):
    import time
    from services.paper_fleet_reconciler.paper_fleet_reconciler import (
        PaperFleetReconciler,
    )

    now_ns = time.time_ns()
    recent_ns = now_ns - 3600 * 10**9
    old_ns = now_ns - 48 * 3600 * 10**9
    reconciler = PaperFleetReconciler(performance_state_root=str(tmp_path), poll_interval_seconds=999)

    retired_name = "rb-f1a24f4787b54d8285ebd7426e6c2f71-b3128d498c84.json"
    retired_outbox = tmp_path / f"{retired_name}.lifecycle-outbox.json"
    retired_outbox.write_text(json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": []}))
    _age(retired_outbox, now_ns)

    recent_corrupt = tmp_path / f"{retired_outbox.name}.{HEX}.tmp"
    recent_corrupt.write_text("partial")
    _age(recent_corrupt, recent_ns)

    old_pending = tmp_path / f"{retired_outbox.name}.{'a' * 32}.tmp"
    old_pending.write_text(json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": [{"event_id": "e1"}]}))
    _age(old_pending, old_ns)

    absent_name = "rb-11111111111141118111111111111111-111111111111.json.lifecycle-outbox.json"
    absent_pending = tmp_path / f"{absent_name}.{'b' * 32}.tmp"
    absent_pending.write_text(json.dumps({"schema_version": "paper_lifecycle_telemetry_outbox.v1", "pending": [{"event_id": "e2"}]}))
    _age(absent_pending, old_ns)

    old_unknown = tmp_path / f"{retired_outbox.name}.{'c' * 32}.tmp"
    old_unknown.write_text(json.dumps({"unverifiable": True}))
    _age(old_unknown, old_ns)

    removed = reconciler._sweep_inactive_binding_stale_temps(
        desired_bindings={},
        active_ids=set(),
        now_ns=now_ns,
    )
    assert removed == []
    assert recent_corrupt.exists()
    assert old_pending.exists()
    assert absent_pending.exists()
    assert old_unknown.exists()


def test_removal_report_visible_at_default_log_level_in_deployment_and_drift(tmp_path):
    """deployment and reconciliation-drift never call basicConfig; removals must log at WARNING."""
    import subprocess
    import sys

    # 1. services/deployment/service.py
    gov_dir = tmp_path / "governance"
    gov_dir.mkdir()
    lease = gov_dir / "deployment_outbox_leases.json"
    lease.write_text("{}")
    lease_tmp = _leftover(lease, f".deployment_outbox_leases.json.1.{HEX}.tmp", older=True)
    lease_payload = "lease-stale"
    lease_tmp.write_text(lease_payload)
    _age(lease_tmp, lease.stat().st_mtime_ns - 10**9)

    dep_code = (
        "import logging, os\n"
        f"os.environ.setdefault('DEPLOYMENT_DATA_DIR', {str(tmp_path / 'dep_boot')!r})\n"
        "import services.deployment.service as dep_service\n"
        "assert logging.getLogger().handlers == []\n"
        "assert logging.getLogger().getEffectiveLevel() == logging.WARNING\n"
        f"removed = dep_service.sweep_deployment_stale_temps({str(gov_dir)!r})\n"
        f"assert [str(p) for p in removed] == [{str(lease_tmp)!r}]\n"
    )
    dep_proc = subprocess.run([sys.executable, "-c", dep_code], text=True, capture_output=True, check=False)
    assert dep_proc.returncode == 0, dep_proc.stderr
    assert not lease_tmp.exists()
    assert str(lease_tmp) in dep_proc.stderr
    assert f"({len(lease_payload)} bytes)" in dep_proc.stderr

    # 2. services/reconciliation-drift/store.py and consumer.py
    rd_dir = Path(__file__).resolve().parent.parent / "reconciliation-drift"
    drift_data = tmp_path / "drift"
    drift_data.mkdir()
    evals = drift_data / "drift_evaluations.json"
    evals.write_text("{}")
    import time

    eval_tmp = _leftover(evals, ".drift_evaluations.json.g_lev0lp.tmp", older=True)
    eval_payload = "eval-stale-data"
    eval_tmp.write_text(eval_payload)
    _age(eval_tmp, time.time_ns() - 48 * 3600 * 10**9)

    cstate = drift_data / "consumer-worker-state.json"
    cstate.write_text(json.dumps({"version": 2, "pending": {}, "dead_letters": {}, "completed": {}}))
    cs_tmp = _leftover(cstate, ".consumer-worker-state.json.gdh71twj.tmp", older=True)
    cs_payload = "consumer-stale"
    cs_tmp.write_text(cs_payload)
    _age(cs_tmp, cstate.stat().st_mtime_ns - 10**9)

    rd_code = (
        "import importlib.util, logging, sys\n"
        f"rd_dir = {str(rd_dir)!r}\n"
        "sys.path.insert(0, rd_dir)\n"
        "def load(name):\n"
        "    spec = importlib.util.spec_from_file_location(f'rd_def_{name}', f'{rd_dir}/{name}.py')\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    sys.modules[spec.name] = mod\n"
        "    spec.loader.exec_module(mod)\n"
        "    return mod\n"
        "store_mod = load('store')\n"
        "consumer_mod = load('consumer')\n"
        "assert logging.getLogger().handlers == []\n"
        "assert logging.getLogger().getEffectiveLevel() == logging.WARNING\n"
        f"store_mod.ReconciliationDriftStore({str(drift_data)!r})\n"
        f"consumer_mod.ConsumerWorkerState({str(cstate)!r})\n"
    )
    rd_proc = subprocess.run([sys.executable, "-c", rd_code], text=True, capture_output=True, check=False)
    assert rd_proc.returncode == 0, rd_proc.stderr
    assert not eval_tmp.exists() and not cs_tmp.exists()
    assert str(eval_tmp) in rd_proc.stderr and f"({len(eval_payload)} bytes)" in rd_proc.stderr
    assert str(cs_tmp) in rd_proc.stderr and f"({len(cs_payload)} bytes)" in rd_proc.stderr
