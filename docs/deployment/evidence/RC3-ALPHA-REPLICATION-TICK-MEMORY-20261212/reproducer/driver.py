"""RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212 AC1: one alpha-replication worker process in a 768 MiB cgroup.

Real code under /workspace (dataset loaders, AlphaRevalidationWorker, backtest protocol, ReplicationGate, template
scheduler as ``start_template_evaluation`` wraps it). Synthetic: the daily-bars store, the card spec, the Registry
entry fetch, the research authority and the survivorship attestation. Prints one JSON line per stage and per sample.
usage: driver.py card|card_unscreened|template|card_then_template|card_with_template
"""
import gc, json, os, sys, tempfile, threading, time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

MIB = 1048576
os.environ.update({"GOVERNED_MARKET_STORE_ROOT": "/store", "REGISTRY_STORE_BACKEND": "memory"})
NOW = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)
stage = ["imports"]


def sample(label):
    stat = dict(line.split() for line in Path("/sys/fs/cgroup/memory.stat").read_text().splitlines())
    print(json.dumps({
        "t": round(time.monotonic(), 2), "at": label, "stage": stage[0],
        "rss_mib": round(int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / MIB),
        "cgroup_mib": round(int(Path("/sys/fs/cgroup/memory.current").read_text()) / MIB),
        "anon_mib": round(int(stat["anon"]) / MIB), "file_mib": round(int(stat["file"]) / MIB),
        "threads": threading.active_count()}), flush=True)


def sampler():
    while True:
        sample("sample")
        time.sleep(0.25)


def staged(name, fn):
    def call(*args, **kwargs):
        before, stage[0] = stage[0], name
        sample("enter")
        try:
            return fn(*args, **kwargs)
        finally:
            sample("exit")
            stage[0] = before
    return call


threading.Thread(target=sampler, daemon=True).start()
mode = sys.argv[1]

from services.research import governed_market_dataset as gmd, template_demand_search as tds
from services.research.alpha_replication import card_production_wiring as wiring, replication_controller as rc
from services.research.alpha_replication.queue import AlphaReplicationQueue
from services.research.alpha_replication.revalidation_worker import AlphaRevalidationWorker
from services.research.alpha_replication.test_revalidation_worker import (
    FakeAuthority, _queue_payload, _registry_entry, _strategy_spec)
from services.registry.test_candidate_pool import screen_artifact
from services.research.replication import gate as gate_module
from services.research.vectorbt.adapter import vectorbt_adapter as vbt
from services.research.alpha_templates import schedule

gmd.load_settled_market_dataset = staged("card.dataset_load", gmd.load_settled_market_dataset)
tds.market_from_dataset = staged("card.market_from_dataset", tds.market_from_dataset)
vbt.run_replication_backtest_protocol = staged("card.backtest_protocol", vbt.run_replication_backtest_protocol)
gate_module.ReplicationGate.evaluate_candidate = staged("card.replication_gate",
                                                        gate_module.ReplicationGate.evaluate_candidate)
mock.patch("services.registry.candidate_pool.market_survivorship_attested", lambda market: True).start()


def card(screened):
    data = Path(tempfile.mkdtemp())
    payload = _queue_payload(tenant_id="tenant-a", strategy_spec_id="reg-card-a-1.0.0", strategy_id="strat-a")
    payload["source_kind"] = "card"
    spec = _strategy_spec(strategy_id="strat-a")
    pin = "gmd-2026-10-30-aaaaaaaaaaaa"
    artifact = vbt.build_canonical_tw_strategy_artifact(strategy_id="strat-a", symbols=["2330.TW", "2317.TW"])
    if screened:  # the repo's schema-valid factor_rule_v1 screen, ranking the whole 60-symbol pool
        artifact = screen_artifact()
        artifact["parameters"]["pool_count"] = 60
        for control in artifact["mutation_surface"]["controls"]:
            if control["parameter_key"] == "pool_count":
                control["current_value"] = 60
    spec["data_dependencies"] = [{"ref": pin, "kind": "dataset"}]
    spec["metadata"] = {"card_wiring": {"status": "gate_ready"}, "strategy_artifact": artifact,
                        "backtest_dataset": {"dataset_id": pin, "binding": "governed_reference",
                                             "scope": "all_governed_tw"}}
    entry = _registry_entry(payload, spec)
    resolver = wiring.build_gate_dataset_resolver({"GOVERNED_MARKET_STORE_ROOT": "/store"}, now=lambda: NOW)
    config = mock.Mock(memory_probe=None, dataset_resolver=resolver)
    stage[0] = "card.readiness"
    sample("enter")
    reason = rc.card_evaluation_readiness(config)({}, {})
    print(json.dumps({"readiness": reason}), flush=True)
    queue = AlphaReplicationQueue(data)
    worker = AlphaRevalidationWorker(queue, data, authority=FakeAuthority(), registry_url="http://registry.invalid",
                                     lease_seconds=300, dataset_resolver=resolver)
    queue.enqueue(payload)
    stage[0] = "card.evaluation"
    sample("enter")
    with mock.patch.object(worker, "_fetch_strategy_spec_entry", side_effect=lambda spec_id: entry):
        result = worker.run_once(tenant_id="tenant-a")
    print(json.dumps({"card_result": {k: str(v)[:600] for k, v in result.items()}}), flush=True)
    stage[0] = "card.done"
    gc.collect()
    sample("exit")


def template_scheduler():
    scheduler = schedule.build_production_scheduler(Path(tempfile.mkdtemp()))
    scheduler._clock = lambda: NOW
    for name in ("_due", "_load_universe", "_run_batch"):
        setattr(scheduler, name, staged("template." + name.lstrip("_"), getattr(scheduler, name)))
    real_step, finished = scheduler.step, threading.Event()

    def forever(stop, log):
        while True:
            try:
                outcome = real_step()
            except BaseException as exc:  # a dead template thread must fail the run, never hang it
                print(json.dumps({"template_step_failed": f"{type(exc).__name__}: {str(exc)[:300]}"}), flush=True)
                finished.set()
                raise
            print(json.dumps({"template_step": {k: str(v)[:200] for k, v in outcome.items()}}), flush=True)
            if outcome["action"] != "batch_evaluated":
                finished.set()
                return

    scheduler.run_forever = forever
    with mock.patch.object(schedule, "build_production_scheduler", lambda data_dir: scheduler):
        rc.start_template_evaluation(mock.Mock(data_dir=Path("/tmp")))  # the tree's own lock wrapping
    return finished


if mode in ("card", "card_unscreened"):
    card(mode == "card")
elif mode == "template":
    assert template_scheduler().wait(900)
elif mode == "card_then_template":
    card(True)
    assert template_scheduler().wait(900)
elif mode == "card_with_template":
    finished = template_scheduler()
    time.sleep(float(os.getenv("CARD_DELAY", "0")))
    card(True)
    assert finished.wait(900)
elif mode == "runs_list":
    # The card path's per-tick read: _register_card_passes -> worker.list_runs -> authority.list_runs, which GETs the
    # whole unscoped run list and filters it client side. RUNS=<count> ROW_BYTES=<bytes of metadata per run>.
    import subprocess
    from services.research.experiment_orchestrator.authority import ResearchAuthorityHttpClient
    server = subprocess.Popen([sys.executable, "/repro/runs_server.py", os.environ["RUNS"], os.environ["ROW_BYTES"]])
    time.sleep(1.0)
    stage[0] = "authority.list_runs"
    sample("enter")
    client = ResearchAuthorityHttpClient("http://127.0.0.1:18101")
    matches = client.list_runs(tenant_id="tenant-a", strategy_spec_id="reg-card-a-1.0.0")
    print(json.dumps({"runs_returned": len(matches)}), flush=True)
    stage[0] = "after_list_runs"
    sample("exit")
    server.kill()
stage[0] = "end"
sample("end")
