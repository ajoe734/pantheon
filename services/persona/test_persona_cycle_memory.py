"""Anonymous-memory measurement of the persona daily cycle (PERSONA-MEMORY-LIMIT-PEAK-SIZED-20261230).

Three modes, run inside one container built from the persona service's dependency lock,
with the repository mounted at /workspace and a throwaway PostgreSQL next to it::

    python -m services.persona.test_persona_cycle_memory seed    # owner records, packet store, daily bars
    python -m services.persona.test_persona_cycle_memory stubs   # every downstream owner and the model
    python -m services.persona.test_persona_cycle_memory serve   # the real persona app, instrumented

``serve`` prints one ``MEM {json}`` line per instrumented call: the process RssAnon before,
after and at its peak (sampled every 5 ms), and the VmHWM. The model and every network
owner are stubs: these numbers are local shape measurements, not hosted evidence.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

TENANT = "tenant-dev"
ACTIVE = ["persona-mem-1", "persona-mem-2", "persona-mem-3"]
RETIRED = 167
PACKETS, PACKET_STORE_BYTES = 66, 10_800_000
SYMBOLS, SESSIONS = 1950, 501
SPEC_ROWS, VERSIONS_PER_FAMILY, SEED_PAGES = 9148, 1800, 5
FAMILY = "momentum"
STUB = "http://127.0.0.1:9900"
CHECKSUM = "sha256:" + "a" * 64


def _blob(size: int, tag: str) -> str:
    return (tag + " lorem ipsum market evidence ").ljust(64, ".") * (size // 64)


def _symbol(index: int) -> str:
    return f"{1101 + index}.TW"


def _artifact_entry(persona_id: str) -> dict:
    ref = "artifact-" + persona_id
    return {"registry_id": ref, "artifact_state": "approved", "checksum": CHECKSUM, "owner_tenant": TENANT,
            "artifact_type": "execution_bundle", "approval_decision_id": "fixture-baseline",
            "approved_at": "2026-11-01T00:00:00Z",
            "metadata": {"persona_id": persona_id, "execution_context": "paper",
                         "persona_capital_binding_id": "pcb-" + persona_id,
                         "strategy_artifact": {"strategy_id": FAMILY,
                                               "parameters": {"symbols": [_symbol(0), _symbol(1)]}}}}


def _spec_entry(index: int) -> dict:
    """About 6.7 KB, the hosted StrategySpec entry shape recorded by REGISTRY-MEMORY-LIMIT-PEAK-SIZED-20261125."""
    spec = {"strategy_id": FAMILY, "title": f"Spec {index}", "hypothesis": _blob(1500, "hypothesis"),
            "strategy_family": FAMILY, "market_scope": {"markets": ["TW"], "symbols": [_symbol(index % 50)]},
            "data_dependencies": ["tw_price_daily"], "lifecycle_state": "draft",
            "provenance": {"note": _blob(2000, "provenance")}, "evidence_refs": [f"ref://{index}/{i}" for i in range(20)]}
    return {"registry_id": f"spec-{index}", "artifact_type": "strategy_spec", "artifact_state": "draft",
            "owner_tenant": TENANT, "strategy_id": FAMILY, "checksum": CHECKSUM,
            "lineage": {"source_refs": [f"ref://{index}"]},
            "metadata": {"strategy_spec": spec, "notes": _blob(1800, "notes")}}


def _telemetry_rows() -> list[dict]:
    start = date(2026, 10, 1)
    rows = []
    for number in range(40):
        owner = ACTIVE[number] if number < len(ACTIVE) else f"persona-other-{number}"
        book = {"member_id": "artifact-" + owner, "artifact_id": "artifact-" + owner, "checksum": CHECKSUM,
                "source_ref": "fixture:owner-book", "since_inception": True,
                "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
                "dates": [(start + timedelta(days=i)).isoformat() for i in range(60)],
                "returns": [.001, -.0005] * 30}
        rows.append({"runtime_id": "runtime-" + owner, "tenant_id": TENANT, "deployment_stage": "paper",
                     "persona_capital_binding_id": "pcb-" + owner, "runtime_binding_id": "rb-" + owner,
                     "member_virtual_books": [book], "pool_observations": [],
                     "positions": [{"symbol": _symbol(i), "lineage": _blob(8000, "mark")} for i in range(2)]})
    return rows


class _Stubs:
    """Every owner the cycle calls, answering with payloads of hosted shape."""

    def __init__(self):
        self.jobs, self.runs, self.records, self.cycle, self.seen = [], {}, {}, 0, {}
        self.lock = threading.Lock()
        self.telemetry = json.dumps({"summaries": _telemetry_rows()}).encode()
        specs = [_spec_entry(i) for i in range(50)]
        self.spec_page = [{"entry": e, "deployment_stage": None} for e in specs]
        self.family = json.dumps([{"entry": _spec_entry(i), "deployment_stage": None}
                                  for i in range(VERSIONS_PER_FAMILY)]).encode()

    def release(self):
        with self.lock:
            self.cycle += 1
            at = 1798624800000 + self.cycle * 86_400_000
            for job in self.jobs:
                self.runs.setdefault(job["id"], []).insert(
                    0, {"runId": f"run-{job['id']}-{self.cycle}", "runAtMs": at, "jobId": job["id"], "status": "ok"})
                job["state"] = {"lastRunAtMs": at, "lastRunStatus": "ok"}

    def answer(self, method: str, path: str, query: dict, body: dict):
        if path == "/__release":
            self.release()
            return 200, {"cycle": self.cycle, "jobs": len(self.jobs)}
        if path == "/__seen":
            return 200, self.seen
        if path == "/api/openclaw-adapter/gateway/cron":
            return 200, {"status": "ok", "data": self.cron(body["method"], body.get("params") or {})}
        if path == "/api/openclaw-adapter/agents/persona/ensure":
            return 200, {"status": "ok", "agent": {"agent_id": body["persona"]["persona_id"], "status": "unchanged"}}
        if path == "/api/openclaw-adapter/agents/persona/memory/materialize":
            return 200, {"status": "ok", "memory": {"items": [
                {"memory_id": f"pmem-{i}", "summary": _blob(2000, "memory")} for i in range(8)], "missing_scopes": []}}
        if path == "/api/openclaw-adapter/agents/persona-tools/runs":
            ref = f"ptr-{len(self.records) + 1}"
            self.records[ref] = {"run_ref": ref, "persona_id": body["persona_id"], "purpose": body["purpose"],
                                 "session_user": body["session_user"], "run_id": None, "calls": [], "proposals": []}
            return 201, {"status": "ok", "run": {"run_ref": ref}}
        if path.startswith("/api/openclaw-adapter/agents/persona-tools/runs/"):
            record = self.records.get(path.rsplit("/", 1)[1])
            return (200, {"status": "ok", "record": record}) if record else (404, {})
        if path == "/v1/responses":
            record = next((r for r in self.records.values() if r["session_user"] == body.get("user")), None)
            if record:
                record["run_id"] = "gw-" + record["run_ref"]
                record["calls"] = [{"tool": "persona_proposal_submit", "outcome": "recorded", "canonical_ids": []}]
                record["proposals"] = [{"kind": "no_action", "reason": "No validated signal", "evidence_refs": [],
                                        "none_applicable_reason": "No case-file item bears on staying flat today."}]
            return 200, {"id": record["run_id"] if record else "gw-0", "status": "completed",
                         "output": [{"content": [{"type": "output_text", "text": "Cycle done."}]}]}
        if path == "/api/telemetry/runtime-summaries":
            return 200, self.telemetry
        if path == "/api/incidents":
            return 200, []
        if path == "/api/registry/lineage":
            root = query["root_id"][0]
            return 200, {"edges": [{"label": "persona", "to": root, "from": "artifact-" + root}], "has_more": False}
        if path.startswith("/api/registry/entries/artifact-"):
            return 200, {"entry": _artifact_entry(path.rsplit("/artifact-", 1)[1])}
        if path == "/api/registry/strategy-specs":
            page = int((query.get("page_token") or ["0"])[0])
            following = page + 1 if (page + 1) * 50 < SPEC_ROWS else None
            return 200, {"items": self.spec_page, "next_page_token": None if following is None else str(following)}
        if path.startswith("/api/registry/strategies/") and path.endswith("/entries"):
            return 200, self.family
        if path == "/api/research-orchestrator/alpha-replication/entries":
            return 200, [{"tenant_id": TENANT, "strategy_spec_id": f"spec-{i}", "strategy_id": FAMILY,
                          "admission_status": "admitted", "queue_status": "completed"} for i in range(3)]
        if path == "/api/source-ingest/management/strategy-seeds":
            page = int((query.get("page_token") or ["0"])[0])
            items = [{"seed_id": f"seed-{page}-{i}", "tenant_id": TENANT, "title": f"Seed {page}-{i}",
                      "summary": _blob(1500, "seed"), "strategy_family": FAMILY, "market_scope": {"markets": ["TW"]},
                      "source_refs": [f"ref://seed/{i}"]} for i in range(100)]
            return 200, {"items": items, "next_page_token": str(page + 1) if page + 1 < SEED_PAGES else None}
        if path == "/api/research/persona-demands/reconcile":
            persona_id = body["persona_id"]
            return 200, {"demands": [{"demand_id": "demand-" + persona_id, "tenant_id": TENANT,
                                      "persona_id": persona_id, "status": "open", "short_measure": "effective_bets",
                                      "strategy_family": FAMILY, "market_scope": {"markets": ["TW"]}}]}
        if path.startswith("/api/research/persona-demands"):
            return 200, {"status": "ok"}
        if path == "/api/research/tickets":
            return 200, {"items": [], "tickets": []}
        if path.startswith("/api/registry/regime/"):
            return 200, {"status": "ok"}
        if path.startswith("/api/search/"):
            return 200, {"results": [{"id": f"doc-{i}", "title": _blob(128, "title"), "snippet": _blob(2000, "snippet")}
                                     for i in range(20)]}
        if path.startswith("/api/memory/"):
            return 200, {"items": [], "entries": [], "results": []}
        return 404, {"detail": "stub: no such route"}

    def cron(self, method: str, params: dict):
        with self.lock:
            if method == "cron.list":
                return {"jobs": self.jobs, "hasMore": False}
            if method == "cron.add":
                job = {**params, "id": f"job-{len(self.jobs) + 1}"}
                self.jobs.append(job)
                return job
            if method == "cron.update":
                job = next(j for j in self.jobs if j["id"] == params["id"])
                job.update(params["patch"])
                return job
            if method == "cron.remove":
                self.jobs = [j for j in self.jobs if j["id"] != params["id"]]
                return {"removed": True}
            return {"entries": self.runs.get(params["id"], []), "hasMore": False}


def serve_stubs() -> None:
    stubs = _Stubs()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _handle(self):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            status, result = stubs.answer(self.command, url.path, parse_qs(url.query), body)
            raw = result if isinstance(result, bytes) else json.dumps(result).encode()
            key = f"{self.command} {url.path} -> {status}"
            count, biggest = stubs.seen.get(key, (0, 0))
            stubs.seen[key] = (count + 1, max(biggest, len(raw)))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = do_PATCH = _handle

    ThreadingHTTPServer(("127.0.0.1", 9900), Handler).serve_forever()


SURFACE = {
    "identity_inputs": ["Propose only, cite evidence."],
    "guardrails": {"allowed_tools": ["read"], "forbidden_solo_actions": ["admit", "harness_patch"]},
    "consult_policy": [{"action": "admit", "required_roles": ["risk_persona"]}],
    "tool_guidance": {"read": "Read governed evidence."}, "skills": [],
    "workflow": {"cadence_seconds": 86400, "steps": ["observe", "orient", "decide", "act", "learn"]},
    "cycle_thresholds": {"minimum_evidence_count": 1, "minimum_confidence": 0.8},
    "memory_retrieval_policy": {"scopes": ["own_private", "institutional"], "max_items": 8,
                                "minimum_confidence": 0.8},
}


def seed() -> None:
    sys.path.insert(0, "/workspace/services/control-plane/persona")  # as the image CMD (--app-dir)
    from services.control_plane.persona.persona_strategy_pool import PersonaStrategyPoolStore, build_pool_store
    from services.persona.cron_ooda_closure import append_ooda_packet
    from services.persona.harness import HarnessSurface, PersistentHarnessOwner
    from services.persona.write_owner import CreatePersonaRequest, build_persona_owner
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    owner = build_persona_owner()
    for number, persona_id in enumerate(ACTIVE + [f"persona-retired-{i}" for i in range(RETIRED)]):
        owner.create(CreatePersonaRequest(
            actor_id="fixture-operator", persona_id=persona_id, name=persona_id, mandate=_blob(6000, "mandate"),
            tenant_id=TENANT, workspace_ref="/fixture/" + persona_id))
        raw = owner._records.get(persona_id)
        state = "paper_owner" if number < len(ACTIVE) else "retired"
        assert owner._records.compare_and_set(persona_id, raw, {**raw, "lifecycle_state": state})[0]
    records = build_pool_store()._records
    pool = PersonaStrategyPoolStore(records, registry_reader=lambda rid, tenant: _artifact_entry(rid[9:]),
                                    owner_lister=lambda pid, tenant: [_artifact_entry(pid)])
    for persona_id in ACTIVE:
        PersistentHarnessOwner(owner).initialize(persona_id, HarnessSurface.model_validate(SURFACE),
                                                 "fixture-operator")
        pool.seed_from_owner_records(persona_id, TENANT, actor_id="fixture-operator")

    path = Path(os.environ["PANTHEON_BFF_OODA_PACKET_STORE"])
    filler = PACKET_STORE_BYTES // PACKETS - 900
    now = datetime.now(timezone.utc).isoformat()
    for number in range(PACKETS):
        append_ooda_packet(path, {
            "packet_id": f"ooda-persona-seed-{number}", "tenant_id": TENANT, "environment": "paper",
            "persona_ids": [ACTIVE[number % 3]], "created_at": now, "updated_at": now, "status": "closed",
            "persona_cycle": {"phase": "terminal", "case_files": {
                f"cf-{i}": {"body": _blob(filler // 40, "case")} for i in range(40)}}})

    store = DailyBarsStore(os.environ["GOVERNED_MARKET_STORE_ROOT"])
    day, days = datetime.now(timezone.utc).date() - timedelta(days=1), []
    while len(days) < SESSIONS:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    for trade_date in reversed(days):
        available = datetime.fromisoformat(trade_date + "T10:00:00+00:00")
        store.write_day(trade_date, [{
            "market": "TWSE", "symbol": _symbol(i), "trade_date": trade_date, "open": 10.0, "high": 11.0,
            "low": 9.0, "close": 10.5, "volume": 1_000_000.0, "traded_value": 50_000_000.0,
            "available_time": available, "content_hash": f"{trade_date}-{i}", "source_id": "fixture",
        } for i in range(SYMBOLS)], ingest_run_id="fixture")
    print("seeded", len(days), "sessions", SYMBOLS, "symbols,", path.stat().st_size, "packet bytes")


def _status_kib(key: str) -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1])
    raise KeyError(key)


def _mib(kib: int) -> float:
    return round(kib / 1024, 1)


class _Sampler:
    """Track the RssAnon peak of every instrumented call that is currently open."""

    def __init__(self):
        self.open: list[list[int]] = []
        self.lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            now = _status_kib("RssAnon")
            with self.lock:
                for cell in self.open:
                    cell[0] = max(cell[0], now)
            time.sleep(0.005)

    def mark(self, name: str, **extra):
        print("MEM " + json.dumps({"call": name, "anon_mib": _mib(_status_kib("RssAnon")),
                                   "hwm_mib": _mib(_status_kib("VmHWM")), **extra}), flush=True)

    def wrap(self, owner, attribute: str, label: str | None = None):
        original = getattr(owner, attribute)
        label = label or attribute

        def measured(*args, **kwargs):
            before = _status_kib("RssAnon")
            cell = [before]
            with self.lock:
                self.open.append(cell)
            failed = None
            try:
                return original(*args, **kwargs)
            except Exception as exc:
                failed = f"{type(exc).__name__}: {exc}"[:200]
                raise
            finally:
                after = _status_kib("RssAnon")
                with self.lock:
                    self.open = [c for c in self.open if c is not cell]
                print("MEM " + json.dumps({
                    "call": label, "before_mib": _mib(before), "after_mib": _mib(after),
                    "peak_mib": _mib(max(cell[0], after)), **({"error": failed} if failed else {})}), flush=True)

        setattr(owner, attribute, measured)


def serve() -> None:
    sys.path.insert(0, "/workspace/services/control-plane/persona")
    import uvicorn

    import main
    from services.control_plane.bff import source_management_client as source_client
    from services.control_plane.persona import persona_strategy_discovery as discovery
    from services.knowledge import case_file
    from services.persona import persona_cycle_controller as cycle
    from services.persona import pool_autonomy_cycle as pool
    from services.research import governed_market_dataset as governed

    sampler = _Sampler()
    sampler.mark("imported")
    for owner, names in (
        (cycle, ["read_packets", "append_ooda_packet", "_build_budgeted_case_prompt"]),
        (cycle.PersonaCycleController, ["consume_run", "reconcile_once", "_brokered_turn", "_observe_regime",
                                        "_meeting_step", "_lesson_step"]),
        (cycle.CycleOwners, ["personas", "observe", "observe_meeting_actions", "case_file", "risk",
                             "ensure_agent"]),
        (pool.PoolAutonomyCycle, ["run"]),
        (pool.HttpPoolCyclePorts, ["read_strategy_specs", "admission_candidates", "discover_for_demand",
                                   "reconcile_demands", "record_discovery",
                                   "admission_dataset", "candidates"]),
        (case_file, ["compose_case_file"]),
        (discovery, ["discover_for_demand"]),
        (source_client.SourceManagementClient, ["list_all"]),
        (governed, ["build_market_boundary", "dataset_for", "resolve_governed_dataset"]),
    ):
        for name in names:
            if hasattr(owner, name):
                sampler.wrap(owner, name)
            else:
                print("MEM " + json.dumps({"call": name, "error": "not instrumented"}), flush=True)
    server = uvicorn.Server(uvicorn.Config(main.app, host="0.0.0.0", port=8002, log_level="warning"))
    _serve_while_driving(server, lambda: _drive(sampler, server))


def _serve_while_driving(server, drive) -> None:
    """Serve until ``drive`` returns or raises; a driver failure stops the server and fails the process."""
    failures: list[BaseException] = []

    def run():
        try:
            drive()
        except BaseException as exc:
            failures.append(exc)
            traceback.print_exc()
        finally:
            server.should_exit = True

    threading.Thread(target=run, daemon=True).start()
    server.run()
    if failures:
        raise SystemExit(f"measurement driver failed: {failures[0]!r}")


def _wait_for_count(count, target: int, timeout_s: int, what: str) -> None:
    """Poll ``count()`` once a second until it reaches ``target``; fail with the last value seen."""
    deadline = time.monotonic() + timeout_s
    while (seen := count()) < target:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what}: {seen} of {target} after {timeout_s}s")
        time.sleep(1)


def _drive(sampler: _Sampler, server) -> None:
    """Start, two consecutive daily cycles, then stop."""
    from urllib.request import Request, urlopen

    def get(url):
        with urlopen(Request(url), timeout=60) as response:
            return json.load(response)

    def packets():
        rows = json.loads(Path(os.environ["PANTHEON_BFF_OODA_PACKET_STORE"]).read_text())
        return [r["payload"] for r in rows if not r["packet_id"].startswith("ooda-persona-seed-")]

    while not server.started:
        time.sleep(0.1)
    _wait_for_count(lambda: get(STUB + "/__seen").get("POST /api/openclaw-adapter/gateway/cron -> 200", [0])[0],
                    4, 120, "controller never registered its cron jobs")
    time.sleep(8)
    sampler.mark("after_start")

    def directory_reads():
        headers = {"Authorization": "Bearer " + os.environ["PANTHEON_PERSONA_SERVICE_TOKEN"],
                   "X-Tenant-Id": TENANT}
        with ThreadPoolExecutor(8) as pool:  # the hosted service's normal load is mostly this route
            sizes = list(pool.map(lambda _: len(urlopen(Request("http://127.0.0.1:8002/api/personas",
                                                                 headers=headers), timeout=60).read()), range(16)))
        sampler.mark("after_directory_reads", requests=len(sizes), response_bytes=sizes[0])

    directory_reads()
    for number in (1, 2):
        sampler.mark(f"cycle_{number}_release", released=get(STUB + "/__release"))
        _wait_for_count(lambda: sum(p["persona_cycle"].get("phase") == "terminal" for p in packets()),
                        3 * number, 600, f"cycle {number} did not finish")
        time.sleep(20)
        sampler.mark(f"cycle_{number}_settled")
    for packet in packets():
        data = packet["persona_cycle"]
        print("PACKET " + json.dumps({
            "persona": packet["persona_ids"], "failure": data.get("failure_reason"),
            "turn": bool(data.get("turn")), "pool_cycle": str(data.get("pool_cycle") or packet.get("act"))[:600],
            "prompt_bytes": data.get("turn_input_bytes")}), flush=True)
    print("SEEN " + json.dumps(get(STUB + "/__seen")), flush=True)


def test_pre_turn_store_copy_is_released_before_the_final_append(tmp_path, monkeypatch):
    """``consume_run`` must not hold every parsed packet while the last append loads the store again."""
    import gc
    import weakref
    from types import SimpleNamespace

    from services.persona import persona_cycle_controller as cycle

    class Payload(dict):  # a plain dict cannot be weakly referenced
        pass

    held, alive_at_append = [], []
    real_read, real_append = cycle.read_packets, cycle.append_ooda_packet

    def read(path):
        rows = {key: Payload(value) for key, value in real_read(path).items()}
        held.extend(weakref.ref(value) for value in rows.values())
        return rows

    def append(path, packet):
        gc.collect()
        alive_at_append.append(sum(ref() is not None for ref in held))
        return real_append(path, packet)

    store = tmp_path / "packets.json"
    for number, persona_id in enumerate(("persona-a", "persona-a", "persona-b")):
        real_append(store, {"packet_id": f"seed-{number}", "tenant_id": TENANT, "persona_ids": [persona_id],
                            "created_at": f"2026-12-2{number}T00:00:00Z",
                            "persona_cycle": {"phase": "terminal"}})
    monkeypatch.setattr(cycle, "read_packets", read)
    monkeypatch.setattr(cycle, "append_ooda_packet", append)
    owners = SimpleNamespace(observe=lambda persona, since=None: {"unavailable": ["fixture"]},
                             observe_meeting_actions=lambda persona, cursors: {},
                             risk=lambda persona, observe, packet_id: {"status": "unavailable"})
    controller = cycle.PersonaCycleController(None, owners, store_path=store)
    controller.harness_loop = SimpleNamespace(observation=lambda *a: None, run=lambda *a: {"status": "skipped"})
    controller.lesson_cycle = SimpleNamespace(govern=lambda persona: {"status": "skipped", "results": []})
    seen_by_meetings = []
    monkeypatch.setattr(controller, "_meeting_step",
                        lambda persona, observe, packet, snapshots: seen_by_meetings.append(len(snapshots)) or {})
    persona = {"persona_id": "persona-a", "tenant_id": TENANT, "lifecycle_state": "paper_owner"}

    packet = controller.consume_run(persona, "job-1", {"runId": "run-1", "status": "ok", "jobId": "job-1"})

    assert packet["persona_cycle"]["phase"] == "terminal"
    assert seen_by_meetings == [3], "every earlier reader still gets the whole store"
    assert len(held) >= 3 and alive_at_append[-1] == 0


def test_a_measurement_wait_that_times_out_stops_the_server_and_fails(monkeypatch):
    from types import SimpleNamespace

    import pytest

    clock, stopped = [0], threading.Event()

    class Server:
        should_exit = property(lambda self: stopped.is_set(), lambda self, value: stopped.set())

        def run(self):
            stopped.wait(30)

    monkeypatch.setattr(sys.modules[__name__], "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))

    with pytest.raises(SystemExit, match="cron jobs: 2 of 4 after 120s"):
        _serve_while_driving(Server(), lambda: _wait_for_count(lambda: 2, 4, 120, "cron jobs"))

    assert stopped.is_set() and clock[0] == 120


PHASES = {
    "observe": ("ensure_agent", "observe", "observe_meeting_actions", "_observe_regime", "risk"),
    "pool_refill_and_discovery": ("run",),
    "turn": ("case_file", "_build_budgeted_case_prompt", "_brokered_turn"),
    "act": ("_lesson_step", "_meeting_step"),
    "record": ("read_packets", "append_ooda_packet"),
}


def report(log_path: str) -> None:
    """Per cycle and phase: highest anonymous memory after a call, highest peak and largest rise within a call."""
    cycle, table = 0, {}
    for line in Path(log_path).read_text().splitlines():
        if not line.startswith("MEM "):
            continue
        row = json.loads(line[4:])
        if row["call"].startswith("cycle_") and row["call"].endswith("_release"):
            cycle += 1
        if "anon_mib" in row:
            print(row["call"], "anon", row["anon_mib"], "hwm", row["hwm_mib"])
            continue
        if not cycle or "before_mib" not in row:
            continue
        for phase, calls in PHASES.items():
            if row["call"] in calls:
                cell = table.setdefault((cycle, phase), [0.0, 0.0, 0.0, ""])
                cell[0], cell[1] = max(cell[0], row["after_mib"]), max(cell[1], row["peak_mib"])
        rise = round(row["peak_mib"] - row["before_mib"], 1)
        for phase, calls in PHASES.items():
            if row["call"] in calls and rise > table[(cycle, phase)][2]:
                table[(cycle, phase)][2:] = [rise, row["call"]]
    for (number, phase), (after, peak, rise, call) in table.items():
        print(f"cycle {number} {phase}: after {after} peak {peak} largest_rise {rise} ({call})")


if __name__ == "__main__":
    if sys.argv[1] == "report":
        report(sys.argv[2])
    else:
        {"seed": seed, "stubs": serve_stubs, "serve": serve}[sys.argv[1]]()
