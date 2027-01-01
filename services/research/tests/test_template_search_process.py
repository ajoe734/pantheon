"""Exercise the actual interpreter boundary, stores and worker terminal transitions."""
from concurrent.futures import ThreadPoolExecutor
import copy
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import urllib.request

import pytest

from services.research import template_search_process as process
from services.research.tests.test_research_orchestrator_http_service import _load_service_module
from services.research.tests.test_template_demand_search import BODY, attested_view, entries


def install_child_fixtures():
    """Loaded by Python sitecustomize only in the disposable test interpreter."""
    mode = os.environ["SEARCH_TEST_MODE"]
    root = Path(os.environ["RESEARCH_ORCHESTRATOR_DATA_DIR"])
    if mode == "timeout":
        time.sleep(60)
    if mode == "crash":
        print(os.environ["RESEARCH_PERSONA_SERVICE_TOKEN"], file=sys.stderr, flush=True)
        os._exit(7)
    if mode == "signal":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "no_result":
        os._exit(0)

    def audit(event, args):
        if event == "open" and isinstance(args[0], str):
            if Path(args[0]).name.startswith(("research_runs.", "research_tasks.")):
                os._exit(77)  # even a read of the service-only stores is unexpected

    sys.addaudithook(audit)
    from services.research import governed_market_dataset, template_demand_search
    from services.research.alpha_replication import admission
    from services.research.candidate_registration import TemplateCandidateRegistrar

    # A pytest worker's size varies with xdist assignment. Require both real
    # RSS reads, but isolate the available capacity from the test host.
    if mode in ("multi_eval_hosted_cap", "over_memory_hosted_cap"):
        hosted_cap = 1_610_612_736
        template_demand_search.container_memory_limit_bytes = lambda *_: hosted_cap
        real_rss = template_demand_search.process_rss_bytes
        if mode == "multi_eval_hosted_cap":
            # Deterministic synthetic RSS readings inside the 1.5 GiB cap:
            # eval 1 cold (192 + 240 + 640 = 1072 MiB < 1382.4 MiB), evals 2+ warm (645 + 240 + 448 = 1333 MiB).
            reads = []

            def _rss_ok(path=template_demand_search.PROC_STATM_PATH):
                assert real_rss(path) is not None
                if path != template_demand_search.PROC_STATM_PATH:
                    return 240 * 1024**2
                reads.append(1)
                return (192 if len(reads) == 1 else 645) * 1024**2

            template_demand_search.process_rss_bytes = _rss_ok
        else:
            # First eval passes cold check; second eval simulates genuine insufficiency (960 + 448 > 1382.4 MiB).
            reads = []

            def _rss(path=template_demand_search.PROC_STATM_PATH):
                assert real_rss(path) is not None
                if path != template_demand_search.PROC_STATM_PATH:
                    return 315 * 1024**2
                reads.append(1)
                return (192 if len(reads) == 1 else 645) * 1024**2

            template_demand_search.process_rss_bytes = _rss
    else:
        template_demand_search.container_memory_limit_bytes = lambda *_: 8 * 1024**3

    def load(*, strategy_id, as_of, policy):
        assert as_of.isoformat() == "2026-12-03T23:59:59+00:00"
        return attested_view(history_days=120)

    def owner(request, timeout):
        assert request.get_header("X-tenant-id") == "tenant-a"
        assert request.get_header("Authorization") == "Bearer local-fixture"
        if "/api/personas/" in request.full_url:
            persona = request.full_url.split("/")[-1]
            body = {"tenant_id": "foreign" if mode == "foreign" else "tenant-a", "persona_id": persona}
        else:
            assert "/api/registry/alpha-templates" in request.full_url
            if mode in ("multi_eval_hosted_cap", "over_memory_hosted_cap"):
                body = entries("qlib_alpha158:KMID", "qlib_alpha158:KLEN", "qlib_alpha158:BETA10")
            else:
                body = entries("qlib_alpha158:KMID")
        return io.BytesIO(json.dumps(body).encode())

    governed_market_dataset.load_settled_market_dataset = load
    urllib.request.urlopen = owner
    if mode in ("multi_eval_hosted_cap", "over_memory_hosted_cap"):
        def eval_multi(**kwargs):
            market = kwargs["dataset"]["candidate_pool_market"]
            assert isinstance(market, template_demand_search._SharedReadOnlyMarket)
            assert copy.deepcopy(market) is market
            return SimpleNamespace(
                admission_status=SimpleNamespace(value="rejected"), passed=False,
                to_dict=lambda: {"passed": False, "admission_status": "rejected", "gate_run_id": "test-gate"})

        admission.evaluate_template_candidate = eval_multi
    if mode in ("register", "die_after_receipt"):
        def register(self, *, receipt, artifact, **kwargs):
            assert receipt["status"] == "admitted" and artifact == receipt["artifact"]
            if mode == "die_after_receipt":
                os._exit(8)
            (root / "registered").write_text(str(os.getpid()))
            return {"status": "approved", "registry_id": "registry-test", "approval_decision_id": "approval-test"}

        admission.evaluate_template_candidate = lambda **kwargs: SimpleNamespace(
            admission_status=SimpleNamespace(value="admitted"), passed=True,
            to_dict=lambda: {"passed": True, "gate_run_id": "test-gate"})
        TemplateCandidateRegistrar.register_passed_attempt = register


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("RESEARCH_REPLICATION_TRIAL_COUNTER_PATH", str(tmp_path / "trials.json"))
    monkeypatch.setenv("RESEARCH_PERSONA_SERVICE_TOKEN", "local-fixture")
    monkeypatch.delenv("RESEARCH_PERSONA_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("RESEARCH_REGISTRY_SERVICE_TOKEN", raising=False)
    token = tmp_path / "owner"
    token.write_text("local-fixture")
    token.chmod(0o600)
    monkeypatch.setenv("RESEARCH_REGISTRY_SERVICE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SEARCH_TEST_MODE", "search")
    (tmp_path / "sitecustomize.py").write_text(
        "try:\n"
        "    from services.research.tests.test_template_search_process import install_child_fixtures\n"
        "    install_child_fixtures()\n"
        "except BaseException:\n"
        "    import os\n"
        "    os._exit(78)\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), str(Path(__file__).resolve().parents[3])]))
    return _load_service_module(data_dir=str(tmp_path), real_search_process=True)


def seed(service, number):
    demand = service.research_demand_store.open("tenant-a", {**BODY, "persona_id": f"persona-{number}"})
    params = {key: demand[key] for key in ("tenant_id", "persona_id", "demand_id")}
    params["action_type"] = "template_search"
    rid = f"rrun-{number}"
    service.store.put_task({"task_id": rid, "status": "running", "tenant_id": "tenant-a"})
    service.store.put_run({"run_id": rid, "task_id": rid, "tenant_id": "tenant-a", "status": "queued",
                           "created_at": "2026-12-03T23:59:59Z", "adapter": "template_demand_gate",
                           "parameters": params, "events": []})
    return rid, params


@pytest.fixture
def children(monkeypatch):
    spawned = []
    popen = subprocess.Popen

    def watch(*args, **kwargs):
        assert all(proc.poll() is not None for proc in spawned)
        child = popen(*args, **kwargs)
        spawned.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", watch)
    return spawned


def test_five_simultaneous_runs_are_serial_and_reuse_one_real_gate(service, children, monkeypatch):
    runs = [seed(service, i) for i in range(5)]
    start = threading.Barrier(5)
    real_run = subprocess.run

    def check_protocol(argv, **kwargs):
        assert argv == [sys.executable, "-B", "-m", "services.research.template_search_process"]
        assert set(json.loads(kwargs["input"])) == {
            "run_id", "search_id", "as_of", "tenant_id", "persona_id", "demand_id", "checkpoint"}
        assert b"local-fixture" not in kwargs["input"]
        assert kwargs["timeout"] == 1200
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_protocol)

    def execute(pair):
        start.wait(timeout=10)
        with pytest.raises(service._RetrainFinished):
            service._execute_template_search(*pair)
        return service.store.get_run(pair[0])["template_search"]

    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(execute, runs))
    assert len({proc.pid for proc in children}) == 5
    assert all(proc.returncode == 0 for proc in children)
    assert len({r["search_id"] for r in results}) == 5
    assert all(r["reason"] == "search_completed" for r in results)
    assert sum(r["templates_attempted"] for r in results) == 1
    attempts = [next(iter(r["attempts"].values())) for r in results]
    fresh, = [a for a in attempts if "reused_from" not in a]
    assert fresh["status"] == "insufficient_history"
    assert [a["reused_from"]["gate_run_id"] for a in attempts if "reused_from" in a] == [
        fresh["gate"]["gate_run_id"]] * 4


def test_waiting_cancel_starts_no_interpreter(service, children, monkeypatch):
    run = seed(service, 1)
    slot = service._template_search_slot
    entered = threading.Event()

    class ObservedSlot:
        def __enter__(self):
            entered.set()
            slot.acquire()

        def __exit__(self, *exc):
            slot.release()

    monkeypatch.setattr(service, "_template_search_slot", ObservedSlot())
    with ThreadPoolExecutor(1) as pool:
        with slot:
            waiting = pool.submit(service._execute_template_search, *run)
            assert entered.wait(5) and not waiting.done()
            service.cancel_run(run[0])
        assert waiting.result(timeout=10) is None
    assert not children
    assert service.store.get_run(run[0])["status"] == "canceled"


def test_admission_reaches_registration_in_child(service, monkeypatch, children, tmp_path):
    monkeypatch.setenv("SEARCH_TEST_MODE", "register")
    rid, params = seed(service, 1)
    with pytest.raises(service._RetrainFinished):
        service._execute_template_search(rid, params)
    receipt, = service.store.get_run(rid)["template_search"]["attempts"].values()
    assert receipt["registration"]["status"] == "approved"
    assert receipt["registry_id"] == "registry-test"
    assert int((tmp_path / "registered").read_text()) == children[0].pid != os.getpid()


@pytest.mark.parametrize("mode,reason", [
    ("crash", "child_exit:7"), ("signal", "child_signal:9"), ("timeout", "child_timeout"),
    ("no_result", "child_result_missing"), ("die_after_receipt", "child_exit:8"),
    ("foreign", "ValueError:template_mandate_owner_mismatch"),
])
def test_terminal_failure_does_not_replay_stale_success(
        service, children, mode, reason, monkeypatch, capfd):
    rid, params = seed(service, 1)
    service.research_demand_store.record_template_search("tenant-a", params["demand_id"], {
        "run_at": "2026-12-02T10:00:00Z", "search_id": "old", "reason": "search_completed",
        "attempts": {"prior": {"template_id": "old", "status": "rejected"}}})
    monkeypatch.setenv("SEARCH_TEST_MODE", mode)
    if mode == "timeout":
        monkeypatch.setattr(process, "TIMEOUT_SECONDS", 0.1)
    service._trigger_retrain_execution(rid, params)
    for worker in threading.enumerate():
        if worker.name == "retrain-executor-" + rid:
            worker.join(40)
            assert not worker.is_alive()
    run = service.store.get_run(rid)
    assert run["status"] == service.store.get_task(rid)["status"] == "failed"
    result = run["template_search"]
    demand = service._search_demand(params)["discovery"]["template_search"]
    assert result["reason"] == demand["reason"] == run["rejection"]["detail"] == (
        "template_search_unavailable:" + reason)
    assert result["search_id"] != "old" and result["run_at"] != "2026-12-02T10:00:00Z"
    assert "prior" in demand["attempts"]
    if mode == "die_after_receipt":
        assert result["templates_attempted"] == 1
        assert any(a["status"] == "admitted" for a in demand["attempts"].values())
    assert len(children) == 1 and children[0].returncode is not None
    if mode == "timeout":
        assert children[0].returncode == -signal.SIGKILL
    assert "local-fixture" not in capfd.readouterr().err + json.dumps(run)


def test_shared_readonly_market_avoids_deepcopy_and_blocks_mutation():
    from services.research.template_demand_search import _SharedReadOnlyMarket

    source = {"schema_version": "candidate_pool_market.v1", "symbols": {"2330.TW": {"bars": [{"close": 100.0}]}}}
    wrapped = _SharedReadOnlyMarket(source)
    assert isinstance(wrapped, dict)
    assert wrapped == source
    assert json.dumps(wrapped, sort_keys=True) == json.dumps(source, sort_keys=True)
    assert copy.copy(wrapped) is wrapped
    assert copy.deepcopy(wrapped) is wrapped
    plain_copy = wrapped.copy()
    assert type(plain_copy) is dict and plain_copy == source
    plain_copy["mutable"] = True

    with pytest.raises(TypeError):
        wrapped["x"] = 1
    with pytest.raises(TypeError):
        del wrapped["schema_version"]
    with pytest.raises(TypeError):
        wrapped.pop("schema_version")
    with pytest.raises(TypeError):
        wrapped.popitem()
    with pytest.raises(TypeError):
        wrapped.clear()
    with pytest.raises(TypeError):
        wrapped.update({"x": 1})
    with pytest.raises(TypeError):
        wrapped.setdefault("x", 1)
    with pytest.raises(TypeError):
        wrapped |= {"x": 1}


def test_per_trial_cleanup_preserves_candidate_receipt_parity_and_bounds(tmp_path, monkeypatch):
    from services.research import template_demand_search as tds
    from services.research.alpha_replication import admission
    from services.research.research_demand import ResearchDemandStore

    # Governed AC 1 resource bounds must remain unchanged.
    assert tds.SEARCH_COLD_BYTES == 640 * 1024 * 1024
    assert tds.EVALUATION_MEMORY_INCREMENT_BYTES == 448 * 1024 * 1024
    assert tds.DEFAULT_MEMORY_LIMIT_BYTES == 1024 * 1024 * 1024
    assert tds.RUN_BUDGET == 10
    assert tds.RUN_TIME_BUDGET_SECONDS == 600.0
    assert tds.MAX_EVALUATION_SYMBOL_DAYS == 60 * 800
    assert process.TIMEOUT_SECONDS == 1200

    store = ResearchDemandStore(tmp_path / "demands.json")
    demand = store.open("tenant-a", {**BODY, "persona_id": "persona-parity"})
    ds = attested_view(history_days=120)
    plain_market = ds["candidate_pool_market"]
    tpl_views = entries("qlib_alpha158:KMID", "qlib_alpha158:KLEN")

    # Seed a prior admitted+closed attempt with a large gate blob to verify compaction preserves key/status.
    prior_aid = "template-demand-prior-blob"
    store.record_template_search("tenant-a", demand["demand_id"], {
        "run_at": "2026-12-02T10:00:00Z",
        "reason": "search_completed",
        "attempts": {
            prior_aid: {
                "template_id": "qlib_alpha158:OLD",
                "status": "admitted",
                "match_ids": ["match-1"],
                "registration": {"status": "approved"},
                "gate": {"large_blob": "x" * 10000},
            },
        },
    })

    seen_gates = []
    seen_markets = []
    trials = {}

    class _Gate:
        def get_family_trial_count(self, fam):
            return trials.get(fam, 0)

        def get_family_total_trial_count(self, fam):
            return trials.get(fam, 0)

        def record_family_trial(self, fam):
            trials[fam] = trials.get(fam, 0) + 1
            return trials[fam]

        def evaluate_candidate(self, request):
            return SimpleNamespace(
                admission_status=SimpleNamespace(value="admitted"),
                passed=True,
                results=[SimpleNamespace(
                    criterion_id="real_backtest_validation",
                    details={"backtest_run_id": "run-pass-1"},
                )],
                to_dict=lambda: {"passed": True, "gate_run_id": "gate-1"},
            )

    class _Registrar:
        def register_passed_attempt(self, *, demand, template, artifact, receipt, backtest_evaluation=None):
            return {"status": "approved", "registry_id": "reg-parity", "approval_decision_id": "apr-parity"}

    def _eval(**kwargs):
        gate = kwargs["gate"]
        seen_gates.append(gate)
        seen_markets.append(kwargs["dataset"]["candidate_pool_market"])
        assert isinstance(kwargs["dataset"]["candidate_pool_market"], tds._SharedReadOnlyMarket)
        assert copy.deepcopy(kwargs["dataset"]["candidate_pool_market"]) is kwargs["dataset"]["candidate_pool_market"]
        tid = kwargs["artifact"]["strategy_logic"]["inputs"]
        assert tid
        if "kmid" in kwargs["source_ref"].lower():
            return gate.evaluate_candidate(SimpleNamespace(backtest_evaluation={"metric": 1.23}))
        return SimpleNamespace(
            admission_status=SimpleNamespace(value="rejected"),
            passed=False,
            results=[],
            to_dict=lambda: {"passed": False, "gate_run_id": "gate-2"},
        )

    monkeypatch.setattr(admission, "evaluate_template_candidate", _eval)
    monkeypatch.setattr(tds, "container_memory_limit_bytes", lambda *_: 1_610_612_736)
    from services.research.alpha_replication import revalidation_worker
    events = []

    def _rss_with_event(*_):
        events.append("guard")
        return 200 * 1024**2

    monkeypatch.setattr(tds, "process_rss_bytes", _rss_with_event)
    monkeypatch.setattr(revalidation_worker, "release_free_memory", lambda: events.append("release"))
    before_symbols = json.dumps(plain_market["symbols"], sort_keys=True)

    demand = store.list("tenant-a")[0]
    search = tds.TemplateDemandSearch(
        store=store,
        gate=_Gate(),
        context_loader=lambda _d: {"universe": sorted(plain_market["symbols"]), "dataset": ds, "templates": tpl_views},
        lock_path=tmp_path / "search.lock",
        registrar=_Registrar(),
    )
    row = search.run(demand)
    rec = row["discovery"]["template_search"]
    assert rec["reason"] == "search_completed"
    assert rec["templates_attempted"] == 2
    assert events == ["release", "guard", "release", "guard"]
    assert len(seen_markets) == 2 and seen_markets[0] is seen_markets[1]
    assert json.dumps(seen_markets[0]["symbols"], sort_keys=True) == before_symbols
    assert seen_gates[0].last_evaluation is None
    assert not seen_gates[0].evaluations and not seen_gates[0].proofs

    # Parity: artifact_id from run matches compile_template invoked with plain dict dataset.
    expected_ids = set()
    for v in tpl_views:
        e = v["entry"]
        tpl = e["metadata"]["alpha_template"]
        usable, _ = tds.usable_symbols(tpl, sorted(plain_market["symbols"]), ds)
        art = tds.compile_template(
            tpl, universe=usable, demand=demand, source_ref="registry:" + e["registry_id"], dataset=ds,
        )
        expected_ids.add(art["artifact_id"])
    assert set(rec["run_attempt_ids"]) == expected_ids
    assert prior_aid in rec["attempts"]  # cumulative store history preserved

    # Genuine memory insufficiency still fails closed with exact refusal format and no extra trial.
    before_trials = dict(trials)
    demand2 = store.open("tenant-a", {**BODY, "persona_id": "persona-over-mem"})
    monkeypatch.setattr(tds, "process_rss_bytes", lambda *_: 960 * 1024**2)
    search2 = tds.TemplateDemandSearch(
        store=store,
        gate=_Gate(),
        context_loader=lambda _d: {"universe": sorted(plain_market["symbols"]), "dataset": ds, "templates": tpl_views},
        lock_path=tmp_path / "search2.lock",
    )
    refused = search2.run(demand2)["discovery"]["template_search"]
    assert refused["templates_attempted"] == 0
    assert refused["refused_template_id"] is not None
    assert refused["reason"] == (
        f"template_search_unavailable:market_evaluation_over_memory:{960 * 1024**2}+{tds.SEARCH_COLD_BYTES}:1610612736"
    )
    assert trials == before_trials


def test_child_process_multi_evaluation_under_hosted_1_5_gib_cap(service, children, monkeypatch):
    monkeypatch.setenv("SEARCH_TEST_MODE", "multi_eval_hosted_cap")
    rid, params = seed(service, 10)
    with pytest.raises(service._RetrainFinished):
        service._execute_template_search(rid, params)
    run = service.store.get_run(rid)
    result = run["template_search"]
    assert len(children) == 1 and children[0].returncode == 0
    assert result["reason"] == "search_completed"
    assert result["templates_attempted"] == 3
    assert len(result["attempts"]) == 3

def test_child_process_over_memory_hard_stop_under_hosted_1_5_gib_cap(service, children, monkeypatch):
    monkeypatch.setenv("SEARCH_TEST_MODE", "over_memory_hosted_cap")
    rid2, params2 = seed(service, 11)
    with pytest.raises(service._RetrainFinished):
        service._execute_template_search(rid2, params2)
    run2 = service.store.get_run(rid2)
    result2 = run2["template_search"]
    assert len(children) == 1 and children[0].returncode == 0
    assert result2["templates_attempted"] == 1
    assert result2["refused_template_id"] is not None
    assert result2["reason"] == (
        f"market_evaluation_over_memory:{(315 + 645) * 1024**2}+{448 * 1024**2}:1610612736"
    )


def test_shared_readonly_market_nested_records_unchanged_after_screened_and_whole_boundary_control(tmp_path):
    from services.research import template_demand_search as tds
    from services.research.alpha_replication import admission
    from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
    from services.research.replication.gate_config import GateConfig

    ds = attested_view(history_days=120)
    plain_market = ds["candidate_pool_market"]
    market = tds._SharedReadOnlyMarket(plain_market)
    gate_dataset = {**ds, "candidate_pool_market": market}

    tpl_entry = entries("qlib_alpha158:KMID")[0]["entry"]
    tpl = tpl_entry["metadata"]["alpha_template"]
    demand = {
        "demand_id": "rd-screen-immutability",
        "tenant_id": "tenant-a",
        "persona_id": "persona-immutability",
    }
    usable, _ = tds.usable_symbols(tpl, sorted(plain_market["symbols"]), ds)
    artifact = tds.compile_template(
        tpl, universe=usable, demand=demand, source_ref="registry:" + tpl_entry["registry_id"], dataset=ds,
    )
    # Add a non-default screen filter step so ReplicationGate runs BOTH the real screened
    # evaluation and the whole-boundary control evaluation against the shared market object.
    logic = artifact["strategy_logic"]
    params = artifact["parameters"]
    controls = artifact.setdefault("mutation_surface", {}).setdefault("controls", [])
    logic["inputs"].append({
        "name": "immut_screen_close",
        "dataset": "tw_price_daily",
        "field": "close",
        "availability_lag_days": 0,
    })
    params["immut_screen_floor"] = 1
    controls.append({
        "parameter_key": "immut_screen_floor",
        "value_type": "integer",
        "current_value": 1,
        "allowed_range": {"min": 0, "max": 1000},
        "step": 1,
    })
    logic["screen"]["steps"].append({
        "kind": "filter",
        "expression": {"op": "gt", "args": [{"ref": "immut_screen_close"}, {"const_param": "immut_screen_floor"}]},
        "refresh": "daily",
    })

    before_market = json.dumps(dict(market), sort_keys=True)
    before_symbols = json.dumps(market["symbols"], sort_keys=True)

    gate = SharedReplicationGate(
        config=GateConfig(min_pit_history_days=120, min_pit_history_bars=60),
        trial_counter_path=tmp_path / "trials.json",
        backtest_run_store=SharedBacktestRunStore(tmp_path / "runs.json"),
    )
    assert not gate._is_unmodified_default_screen(artifact)
    response = admission.evaluate_template_candidate(
        gate=gate,
        artifact=artifact,
        dataset=gate_dataset,
        demand=demand,
        family_id="template:qlib_alpha158:kbar",
        source_ref="registry:" + tpl_entry["registry_id"],
        timestamp="2026-12-03T10:00:00Z",
    )
    payload = response.to_dict()
    real_bt = next(r for r in payload["results"] if r["criterion_id"] == "real_backtest_validation")
    sc = real_bt["details"]["screen_contribution"]
    assert sc["status"] in ("contributes", "screen_dropped"), sc
    assert sc.get("screened_backtest_run_id")
    assert sc.get("control_backtest_run_id")
    assert json.dumps(dict(market), sort_keys=True) == before_market
    assert json.dumps(market["symbols"], sort_keys=True) == before_symbols


def test_real_gate_numeric_receipt_parity_between_plain_and_readonly_market(tmp_path):
    """Same fixed demand/dataset/template on plain dict vs _SharedReadOnlyMarket matches real gate receipts."""
    import re
    from services.research import template_demand_search as tds
    from services.research.alpha_replication import admission
    from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
    from services.research.replication.gate_config import GateConfig

    ds = attested_view(history_days=120)
    plain_market = ds["candidate_pool_market"]
    tpl_entry = entries("qlib_alpha158:KMID")[0]["entry"]
    tpl = tpl_entry["metadata"]["alpha_template"]
    demand = {"demand_id": "rd-real-gate-parity", "tenant_id": "tenant-a", "persona_id": "persona-parity"}
    usable, _ = tds.usable_symbols(tpl, sorted(plain_market["symbols"]), ds)
    source_ref = "registry:" + tpl_entry["registry_id"]
    fixed_ts = "2026-12-03T10:00:00Z"
    dynamic_keys = {"gate_run_id", "backtest_run_id", "run_id", "timestamp", "evaluated_at", "duration_ms"}

    def _strip(obj):
        if isinstance(obj, dict):
            return {
                k: (re.sub(r"vbt-real-[0-9a-f]{12}|gate-[0-9a-f-]+", "<run_id>", v) if k in ("evidence", "uri", "artifact_ref") and isinstance(v, str) else _strip(v))
                for k, v in obj.items()
                if k not in dynamic_keys
            }
        if isinstance(obj, list):
            return [_strip(x) for x in obj]
        return obj

    def _run(tag, market_obj):
        run_dir = tmp_path / tag
        run_dir.mkdir()
        gate = SharedReplicationGate(
            config=GateConfig(min_pit_history_days=120, min_pit_history_bars=60),
            trial_counter_path=run_dir / "trials.json",
            backtest_run_store=SharedBacktestRunStore(run_dir / "runs.json"),
        )
        artifact = tds.compile_template(tpl, universe=usable, demand=demand, source_ref=source_ref, dataset=ds)
        resp = admission.evaluate_template_candidate(
            gate=gate,
            artifact=artifact,
            dataset={**ds, "candidate_pool_market": market_obj},
            demand=demand,
            family_id="template:qlib_alpha158:kbar",
            source_ref=source_ref,
            timestamp=fixed_ts,
        )
        return artifact["artifact_id"], resp.admission_status.value, resp.passed, gate.get_family_total_trial_count(
            "template:qlib_alpha158:kbar"), resp.to_dict()

    plain_aid, plain_status, plain_passed, plain_trials, plain_dict = _run("plain", plain_market)
    ro_aid, ro_status, ro_passed, ro_trials, ro_dict = _run("readonly", tds._SharedReadOnlyMarket(plain_market))
    assert ro_aid == plain_aid
    assert ro_status == plain_status
    assert ro_passed == plain_passed
    assert ro_trials == plain_trials == 1
    assert _strip(ro_dict) == _strip(plain_dict)
