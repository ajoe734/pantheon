"""Real SQLite lifetime/locking regressions, including separate OS processes.

Synthetic local storage tests, not Registry or hosted business acceptance.
"""
from contextlib import closing
import gc
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from services.source_ingestion import distillation_controller as controller
from services.source_ingestion import distillation_worker as storage
from services.source_ingestion.connectors.base import SourceRecord


def _exclusive_shared_range_available(path: Path) -> bool:
    # Independent PID, not a second connection in this process (fcntl locks
    # are process-owned). Do not fork with an inherited SQLite connection.
    probe = """
import fcntl, sys
with open(sys.argv[1], 'rb+') as handle:
    try:
        fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 1073741826)
        print('acquired')
    except BlockingIOError:
        print('blocked')
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(path)],
        check=True, capture_output=True, text=True, timeout=10,
    )
    assert result.stdout.strip() in {"acquired", "blocked"}
    return result.stdout.strip() == "acquired"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX SQLite lock regression")
def test_constructor_does_not_release_another_sqlite_connections_locks(tmp_path):
    path = tmp_path / "queue.jsonl"
    storage.DistillationJobQueue(path)
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM distillation_outbox").fetchall()
        assert not _exclusive_shared_range_available(path)
        storage.DistillationJobQueue(path)
        assert not _exclusive_shared_range_available(path)


@pytest.mark.parametrize("fail_setup", [False, True])
def test_connections_close_without_gc_even_on_setup_failure(tmp_path, monkeypatch, fail_setup):
    connections = []  # Keep strong references: GC cannot hide a leak.
    original = sqlite3.connect

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if fail_setup and sql == "PRAGMA foreign_keys = ON":
                raise sqlite3.OperationalError("injected setup failure")
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        conn = original(*args, **kwargs, factory=Connection)
        connections.append(conn)
        return conn

    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    try:
        if fail_setup:
            with pytest.raises(sqlite3.OperationalError, match="injected setup failure"):
                storage.DistillationJobQueue(tmp_path / "queue.sqlite3")
        else:
            queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3")
            queue.enqueue("source-1")
            assert queue.count() == 1
            with pytest.raises(RuntimeError, match="rollback"):
                with queue._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DELETE FROM distillation_outbox")
                    raise RuntimeError("rollback")
            assert queue.count() == 1
        assert connections
        for conn in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                conn.execute("SELECT 1")
    finally:
        for conn in connections:
            conn.close()


def test_quick_check_non_ok_blocks_before_schema_writes(tmp_path, monkeypatch):
    original = sqlite3.connect
    statements = []
    connections = []

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            statements.append(sql)
            if sql == "PRAGMA quick_check":
                return super().execute("SELECT 'invalid page number'")
            return super().execute(sql, *args, **kwargs)

        def executescript(self, sql):
            pytest.fail("must not bootstrap schema after a failed quick_check")

    def connect(*args, **kwargs):
        conn = original(*args, **kwargs, factory=Connection)
        connections.append(conn)
        return conn

    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    with pytest.raises(sqlite3.DatabaseError, match="offline recovery required"):
        storage.DistillationJobQueue(tmp_path / "queue.sqlite3")
    assert "PRAGMA quick_check" in statements
    assert "PRAGMA journal_mode = WAL" not in statements
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def _concurrent_writer(path: str, prefix: str, barrier, count: int) -> None:
    # Amplify delayed collection deterministically rather than depending on
    # CPython's changing GC thresholds. No queue connection should depend on GC.
    gc.disable()
    try:
        queue = storage.DistillationJobQueue(path)
        barrier.wait(timeout=20)
        for index in range(count):
            # Retain the old controller's repeated-construction pattern as an
            # adversarial regression, even though main now reuses one queue.
            if prefix == "controller":
                queue = storage.DistillationJobQueue(path)
            source = SourceRecord(
                source_id=f"{prefix}-{index}", connector_id="local-regression",
                source_type="internal_note", status="normalized", title=f"{prefix}-{index}",
                content_ref=f"file:///synthetic/{prefix}/{index}",
                metadata={"body": prefix * 8192},
            )
            job = queue.enqueue_source_record(source)
            assert queue.enqueue_source_record(source).job_id == job.job_id
            if index % 5 == 0:
                for claimed in queue.claim_due(worker_id=prefix, lease_seconds=60, limit=10):
                    snapshot = queue.source_for_job(claimed)
                    assert snapshot.source_id == claimed.source_id
                    assert snapshot.metadata["body"] == claimed.source_id.split("-")[0] * 8192
                    queue.mark_done(claimed.job_id, seed_id=f"synthetic-{claimed.job_id}",
                                    claim_token=claimed.lease_token)
            if prefix == "ingest":
                # Model one process collecting idle connections while its
                # peer still retains its SQLite connections and WAL view.
                gc.collect()
            barrier.wait(timeout=20)
    finally:
        gc.enable()
        gc.collect()


@pytest.mark.parametrize("iteration", range(3))
def test_two_process_queue_preserves_versions_receipts_and_integrity(tmp_path, iteration):
    path = tmp_path / f"shared-{iteration}.jsonl"
    storage.DistillationJobQueue(path)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    count = 40
    processes = [ctx.Process(target=_concurrent_writer, args=(str(path), prefix, barrier, count))
                 for prefix in ("ingest", "controller")]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=60)
            assert process.exitcode == 0, f"worker exit={process.exitcode}, pid={process.pid}"
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
    queue = storage.DistillationJobQueue(path)
    for job in queue.claim_due(worker_id="test-drain", lease_seconds=60, limit=100):
        queue.mark_done(job.job_id, seed_id=f"synthetic-{job.job_id}", claim_token=job.lease_token)
    jobs = queue.list_all()
    assert {job.source_id for job in jobs} == {
        f"{prefix}-{index}" for prefix in ("ingest", "controller") for index in range(count)
    }
    assert len(jobs) == 2 * count
    assert all(job.status == "done" for job in jobs)
    assert queue.list_dead_letters() == []
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT count(*) FROM distillation_source_versions").fetchone()[0] == 2 * count
        assert conn.execute("SELECT count(*) FROM distillation_inbox WHERE status='applied'").fetchone()[0] == 2 * count
    assert not list(tmp_path.glob("*.corrupt-*"))
    assert not Path(f"{path}.sqlite3").exists()


def _cold_constructor(path: str, barrier, index: int) -> None:
    barrier.wait(timeout=30)
    for round_ in range(5):
        storage.DistillationJobQueue(f"{path}-{round_}")
    storage.DistillationJobQueue(path)


def _cold_round(ctx, root: Path, rounds: int) -> None:
    # Fresh, never-initialized paths: both processes race the first
    # PRAGMA journal_mode = WAL transition. Do not pre-create the queue.
    for round_ in range(rounds):
        barrier = ctx.Barrier(2)
        base = root / f"cold-{round_}.sqlite3"
        procs = [ctx.Process(target=_cold_constructor, args=(str(base), barrier, i))
                 for i in range(2)]
        for process in procs:
            process.start()
        for process in procs:
            process.join(timeout=120)
        for process in procs:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
        assert [p.exitcode for p in procs] == [0, 0], f"cold round {round_}"


def test_two_process_cold_start_initializes_fresh_queue(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    _cold_round(ctx, tmp_path, 6)
    paths = sorted(tmp_path.glob("cold-*.sqlite3"))
    assert len(paths) == 6
    for path in paths:
        queue = storage.DistillationJobQueue(path)
        source = SourceRecord(
            source_id="cold", connector_id="local-regression", source_type="internal_note",
            status="normalized", title="cold", content_ref="file:///synthetic/cold",
            metadata={},
        )
        job = queue.enqueue_source_record(source)
        assert [j.job_id for j in queue.list_all()] == [job.job_id]
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_controller_reuses_one_queue_across_ticks(tmp_path, monkeypatch):
    config = controller.DistillationControllerConfig(
        database_url="unused", registry_url="http://unused.invalid", interval_seconds=1,
        max_ticks=3, state_path=tmp_path / "state.json", alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "queue.jsonl", seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "evidence.jsonl", source_dirs=[],
    )
    bootstrap_calls = []
    successes = []
    bootstrap = storage.DistillationJobQueue._bootstrap

    def tracked_bootstrap(queue):
        bootstrap_calls.append(queue)
        return bootstrap(queue)

    async def record_success(**kwargs):
        successes.append(kwargs)

    monkeypatch.setattr(storage.DistillationJobQueue, "_bootstrap", tracked_bootstrap)
    monkeypatch.setattr(controller, "config_from_env", lambda: config)
    monkeypatch.setattr(controller, "build_loop_writer", lambda **_: SimpleNamespace(record_success=record_success))
    monkeypatch.setattr(controller, "read_source_records_for_tenant", lambda **_: [])
    monkeypatch.setattr(controller, "_make_registry_sync", lambda _: lambda request: pytest.fail("no Registry I/O"))
    monkeypatch.setattr(controller.time, "sleep", lambda _: None)
    assert controller.main() == 0
    assert len(successes) == 3
    assert len(bootstrap_calls) == 1


def test_controller_reuses_queue_across_ticks_with_market_sources_and_zero_registry_io(
    tmp_path, monkeypatch
):
    from services.source_ingestion.distillation_worker import MARKET_SOURCE_SKIP_REASON

    config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="http://unused.invalid",
        interval_seconds=1,
        max_ticks=2,
        state_path=tmp_path / "state.json",
        alive_path=tmp_path / "alive",
        job_queue_path=tmp_path / "queue.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "evidence.jsonl",
        source_dirs=[],
    )
    market_source = SourceRecord(
        source_id="tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
        connector_id="tw-official",
        source_type="market",
        status="normalized",
        title="TWSE 2330 daily bar",
        content_ref="https://www.twse.com.tw/exchangeReport/STOCK_DAY?stockNo=2330",
        metadata={
            "tenant_id": "default",
            "trust_score": 0.9,
            "access_scope": ["research"],
            "license_scope": "public",
            "keywords": ["2330", "TWSE"],
            "strategy_seed": {
                "hypothesis": "TWSE 2330 bar observation",
                "asset_class": ["equity"],
                "market_scope": ["Taiwan"],
                "holding_period": "5 days",
                "required_data": ["OHLCV"],
                "backend_hint": "qlib",
                "feature_hints": ["close"],
                "label_hints": ["return"],
                "risk_notes": ["none"],
            },
        },
    )
    successes = []

    async def record_success(**kwargs):
        successes.append(kwargs)

    monkeypatch.setattr(controller, "config_from_env", lambda: config)
    monkeypatch.setattr(
        controller,
        "build_loop_writer",
        lambda **_: SimpleNamespace(record_success=record_success),
    )
    monkeypatch.setattr(
        controller,
        "read_source_records_for_tenant",
        lambda **_: [market_source],
    )
    monkeypatch.setattr(
        controller,
        "_get_registry_entry",
        lambda *args, **kwargs: pytest.fail("no Registry read allowed for market source"),
    )
    monkeypatch.setattr(
        controller,
        "_register_strategy_spec_if_absent",
        lambda *args, **kwargs: pytest.fail("no Registry write allowed for market source"),
    )
    monkeypatch.setattr(controller.time, "sleep", lambda _: None)

    assert controller.main() == 0
    assert len(successes) == 2
    assert successes[0]["downstream_actual_state"]["status"] == "ready"
    assert successes[0]["downstream_actual_state"]["summary"] == "0 terminal drafts; 0 dead letters"
    queue = storage.DistillationJobQueue(config.job_queue_path)
    jobs = queue.list_all()
    assert len(jobs) == 1
    assert jobs[0].status == "skipped"
    assert jobs[0].skip_reason == MARKET_SOURCE_SKIP_REASON
    assert jobs[0].registry_id is None



# ---------------------------------------------------------------------------
# DISTILLATION-LEASE-PER-JOB-AND-BOUNDED-CLAIM-20261117
# ---------------------------------------------------------------------------
import json  # noqa: E402

from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore  # noqa: E402


def _src(source_id: str) -> SourceRecord:
    return SourceRecord(
        source_id=source_id, connector_id="conn-papers", source_type="internal_note",
        title=f"title {source_id}", content_ref=f"https://doi.org/{source_id}",
        status="normalized",
        metadata={"trust_score": 0.8, "access_scope": ["research"], "license_scope": "internal"},
    )


def _worker(tmp_path, clock, *, sync_seconds=0.0, on_sync=None, lease_seconds=30.0, **queue_kwargs):
    queue = storage.DistillationJobQueue(
        tmp_path / "queue.sqlite3", now=lambda: clock[0], **queue_kwargs,
    )

    def registry_sync(request):
        clock[0] += sync_seconds
        if on_sync is not None:
            on_sync(queue, request)
        return storage.RegistrySyncResult(registry_id="reg-" + request.job.job_id, status="synced")

    worker = storage.DistillationWorker(
        queue, StrategySpecSeedStore(tmp_path / "seeds.jsonl"), created_by="t",
        worker_id="w", lease_seconds=lease_seconds, registry_sync=registry_sync,
    )
    return worker, queue


def test_batch_of_100_jobs_of_1_5_seconds_has_no_expired_lease(tmp_path):
    clock = [1_000_000.0]
    worker, queue = _worker(tmp_path, clock, sync_seconds=1.5, lease_seconds=30.0)
    for i in range(100):
        queue.enqueue_source_record(_src(f"s{i:03d}"))
    result = worker.run_pending(limit=100)
    assert result.processed == 100 and result.lease_lost == ()
    assert queue.metrics()["done"] == 100
    # 150 s of work against a 30 s lease: every job got its own window.
    assert clock[0] - 1_000_000.0 >= 150


def test_superseded_token_on_one_job_does_not_abort_the_tick(tmp_path):
    clock = [1_000_000.0]
    victim = {}

    def steal(queue, request):
        if request.source.source_id == "s002":
            victim["id"] = request.job.job_id
            with queue._connect() as conn:
                conn.execute("UPDATE distillation_outbox SET lease_token='other' WHERE job_id=?",
                             (request.job.job_id,))

    worker, queue = _worker(tmp_path, clock, on_sync=steal)
    for i in range(5):
        queue.enqueue_source_record(_src(f"s{i:03d}"))
    result = worker.run_pending(limit=10)
    assert result.lease_lost == (victim["id"],)
    assert result.processed == 4 and queue.metrics()["done"] == 4


def test_repeated_lease_expiry_is_backed_off_and_dead_lettered(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(
        tmp_path / "queue.sqlite3", now=lambda: clock[0], max_lease_expiries=3,
        lease_backoff_base_seconds=30.0,
    )
    queue.enqueue_source_record(_src("stuck"))
    available = []
    for _ in range(3):
        job = queue.claim_due(worker_id="w", lease_seconds=10, limit=5)[0]
        queue.begin_job(job, lease_seconds=10)
        clock[0] += 11  # work outlives the lease and nobody completes it
        assert queue.claim_due(worker_id="w", lease_seconds=10, limit=5) == []
        row = queue.get("stuck")
        available.append(row.next_attempt_at)
        clock[0] += 3600  # skip past any backoff
    final = queue.get("stuck")
    assert final.status == "dead_letter"
    dead = queue.list_dead_letters(include_payload=False)
    assert dead and dead[0]["reason"].startswith(storage.LEASE_EXPIRED_REASON)
    assert queue.claim_due(worker_id="w", lease_seconds=10, limit=5) == []
    # backoff grows: attempts counted once per started execution only.
    assert final.attempts == 3


def test_unstarted_claim_expiry_is_released_without_penalty(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3", now=lambda: clock[0],
                                         max_lease_expiries=2)
    queue.enqueue_source_record(_src("a"))
    for _ in range(6):
        assert len(queue.claim_due(worker_id="w", lease_seconds=5, limit=5)) == 1
        clock[0] += 6
    job = queue.get("a")
    assert job.attempts == 0 and job.status == "leased"


def test_inflated_attempts_from_the_expiry_loop_are_normalised_once(tmp_path):
    clock = [1_000_000.0]
    worker, queue = _worker(tmp_path, clock)
    queue.enqueue_source_record(_src("stuck"))
    with closing(sqlite3.connect(queue.path, isolation_level=None)) as conn:
        for index in ("distillation_outbox_deferred_idx", "distillation_outbox_lease_idx",
                      "distillation_outbox_prune_idx"):
            conn.execute(f"DROP INDEX {index}")
        for column in ("lease_expiries", "lease_started", "pruned_at"):
            conn.execute(f"ALTER TABLE distillation_outbox DROP COLUMN {column}")
        conn.execute("UPDATE distillation_outbox SET attempts = 4321, status = 'pending', "
                     "last_error = 'lease_expired_before_registry_ack'")
    queue = storage.DistillationJobQueue(queue.path, now=lambda: clock[0])  # upgrade
    assert queue.get("stuck").attempts == 0
    worker._queue = queue
    result = worker.run_pending()
    assert result.processed == 1 and queue.get("stuck").status == "done"


def test_claim_reads_a_bounded_number_of_rows_and_never_sorts_on_disk(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3", now=lambda: clock[0])
    payload = json.dumps({"source_id": "x", "metadata": {"tenant_id": "t"}})
    with closing(sqlite3.connect(queue.path, isolation_level=None)) as conn:
        conn.execute("BEGIN")
        for i in range(3000):
            conn.execute("INSERT INTO distillation_source_versions VALUES (?, ?, 'v', ?, 1)",
                         (f"s{i}", f"d{i}", payload))
            conn.execute(
                "INSERT INTO distillation_outbox (job_id, event_id, source_id, source_digest,"
                " event_version, idempotency_key, status, enqueued_at, available_at, max_attempts,"
                " updated_at) VALUES (?,?,?,?, 'v', ?, 'pending', ?, ?, 3, 1)",
                (f"j{i}", f"e{i}", f"s{i}", f"d{i}", f"k{i}", i, i),
            )
        conn.execute("COMMIT")
    parsed = []
    real_loads = storage.json.loads
    storage.json.loads = lambda *a, **k: (parsed.append(1), real_loads(*a, **k))[1]
    try:
        claimed = queue.claim_due(worker_id="w", limit=7)
    finally:
        storage.json.loads = real_loads
    assert len(claimed) == 7 and len(parsed) <= 7
    with closing(sqlite3.connect(queue.path)) as conn:
        for status in ("pending", "retry_wait"):
            plan = " ".join(str(r) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT job_id FROM distillation_outbox WHERE status=? "
                "AND available_at<=? ORDER BY available_at, enqueued_at LIMIT ?", (status, 1e12, 7)))
            assert "TEMP B-TREE" not in plan and "distillation_outbox_due_idx" in plan


def test_prune_bounds_payloads_but_keeps_idempotency(tmp_path):
    clock = [1_000_000.0]
    worker, queue = _worker(tmp_path, clock)
    source = _src("old")
    queue.enqueue_source_record(source)
    worker.run_pending()
    assert queue.get("old").status == "done"
    clock[0] += 8 * 86400
    counts = queue.prune()
    assert counts["payloads"] == 1 and counts["inbox"] == 1
    assert queue.prune() == {"payloads": 0, "inbox": 0, "dead_letters": 0, "bytes": 0}
    with closing(sqlite3.connect(queue.path)) as conn:
        assert conn.execute("SELECT payload_json FROM distillation_source_versions").fetchone()[0] \
            == storage.PRUNED_PAYLOAD_JSON
        assert conn.execute("SELECT COUNT(*) FROM distillation_inbox").fetchone()[0] == 0
    # catch_up must not re-enqueue the pruned version; re-enqueue stays idempotent.
    result = worker.catch_up([source])
    assert result.enqueued == 0 and queue.count() == 1
    queue.enqueue_source_record(source)
    assert queue.count() == 1


def test_resolved_dead_letters_are_pruned_unresolved_kept(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3", now=lambda: clock[0])
    with closing(sqlite3.connect(queue.path, isolation_level=None)) as conn:
        for i, resolved in enumerate((1.0, None)):
            conn.execute("INSERT INTO distillation_dead_letters (job_id, event_id, source_id,"
                         " source_digest, payload_json, attempts, reason, created_at, resolved_at)"
                         " VALUES (?, 'e', 's', 'd', '{}', 1, 'r', 1, ?)", (f"j{i}", resolved))
    assert queue.prune(now=10_000_000.0)["dead_letters"] == 1
    assert [d["job_id"] for d in queue.list_dead_letters()] == ["j1"]


def test_controller_alive_marker_stops_after_consecutive_hard_failures(tmp_path):
    config = SimpleNamespace(alive_path=tmp_path / "alive", max_consecutive_failed_ticks=3)
    controller._HARD_FAILURES.clear()
    controller._refresh_alive(config, hard_failure=False)
    assert config.alive_path.exists()
    config.alive_path.unlink()
    controller._refresh_alive(config, hard_failure=True)
    controller._refresh_alive(config, hard_failure=True)
    assert config.alive_path.exists()  # below the threshold: still healthy
    config.alive_path.unlink()
    controller._refresh_alive(config, hard_failure=True)
    assert not config.alive_path.exists()  # third consecutive failure: marker ages out
    controller._refresh_alive(config, hard_failure=False)
    assert config.alive_path.exists()  # one success restores it


def test_compaction_returns_pruned_payload_space_to_the_filesystem(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3", now=lambda: clock[0])
    big = json.dumps({"source_id": "x", "metadata": {"body": "y" * 2900}})
    with closing(sqlite3.connect(queue.path, isolation_level=None)) as conn:
        conn.execute("BEGIN")
        for i in range(2000):
            conn.execute("INSERT INTO distillation_source_versions VALUES (?, ?, 'v', ?, 1)",
                         (f"s{i}", f"d{i}", big))
            conn.execute(
                "INSERT INTO distillation_outbox (job_id, event_id, source_id, source_digest,"
                " event_version, idempotency_key, status, enqueued_at, available_at, processed_at,"
                " max_attempts, updated_at) VALUES (?,?,?,?, 'v', ?, 'done', 1, 1, 2, 3, 1)",
                (f"j{i}", f"e{i}", f"s{i}", f"d{i}", f"k{i}"),
            )
        conn.execute("COMMIT")
    before = queue.path.stat().st_size
    pruned = queue.prune(now=clock[0] + 8 * 86400, batch=5000)
    assert pruned["payloads"] == 2000 and pruned["bytes"] >= 2000 * 2900
    queue.compact()
    assert queue.path.stat().st_size < before / 3


# --- DISTILLATION-DEAD-LETTER-RECOVERY-R2-20261125 -------------------------

def _tenant_src(source_id: str, tenant: str | None) -> SourceRecord:
    record = _src(source_id)
    if tenant:
        record.metadata["tenant_id"] = tenant
    return record


def _dead_letter_via_lease_expiry(queue, clock, source_id, tenant="t1"):
    queue.enqueue_source_record(_tenant_src(source_id, tenant))
    for _ in range(queue._max_lease_expiries):
        job = queue.claim_due(worker_id="w", lease_seconds=10, limit=5, tenant_id=tenant)[0]
        queue.begin_job(job, lease_seconds=10)
        clock[0] += 11
        queue.claim_due(worker_id="w", lease_seconds=10, limit=5, tenant_id=tenant)
        clock[0] += 3600


def test_139_lease_expired_dead_letters_redrive_bounded_without_starving_new_work(tmp_path):
    clock = [1_000_000.0]
    worker, queue = _worker(tmp_path, clock, max_lease_expiries=1)
    for i in range(139):
        queue.enqueue_source_record(_tenant_src(f"old{i:03d}", "t1"))
    for _ in range(139):
        job = queue.claim_due(worker_id="w", lease_seconds=10, limit=1, tenant_id="t1")[0]
        queue.begin_job(job, lease_seconds=10)
        clock[0] += 11
        with queue._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            queue._recover_expired(conn, now=clock[0])
            conn.execute("COMMIT")
    assert queue.dead_letter_count() == 139
    queue.enqueue_source_record(_tenant_src("fresh", "t1"))

    ticks = 0
    while queue.dead_letter_count() or queue.metrics()["pending"]:
        ticks += 1
        assert ticks < 40
        redriven = queue.redrive_lease_expired_dead_letters(
            requested_by="t", limit=10, tenant_id="t1",
        )
        assert len(redriven) <= 10
        result = worker.run_pending(limit=100, tenant_id="t1")
        if ticks == 1:
            # New work is processed in the same tick as the first redrive batch.
            assert queue.get("fresh").status == "done"
            assert result.processed == 11
    assert queue.metrics()["done"] == 140
    assert ticks == 14


def test_lease_expired_job_that_exhausts_again_stays_dead_lettered_with_count(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(
        tmp_path / "queue.sqlite3", now=lambda: clock[0], max_lease_expiries=2,
    )
    _dead_letter_via_lease_expiry(queue, clock, "stuck")
    for expected in (1, 2):
        assert queue.redrive_lease_expired_dead_letters(requested_by="t", max_redrives=2) != []
        for _ in range(2):
            job = queue.claim_due(worker_id="w", lease_seconds=10, limit=5, tenant_id="t1")[0]
            queue.begin_job(job, lease_seconds=10)
            clock[0] += 11
            queue.claim_due(worker_id="w", lease_seconds=10, limit=5, tenant_id="t1")
            clock[0] += 3600
        dead = queue.list_dead_letters(include_payload=False)
        assert dead[0]["redrive_count"] == expected and dead[0]["resolved_at"] is None
    # Budget spent: not redriven a third time.
    assert queue.redrive_lease_expired_dead_letters(requested_by="t", max_redrives=2) == []
    assert queue.get("stuck").status == "dead_letter"


def _insert_conflict_dead_letter(queue, source_id, reason):
    queue.enqueue_source_record(_tenant_src(source_id, "t1"))
    job = queue.claim_due(worker_id="w", lease_seconds=10, limit=5, tenant_id="t1")[0]
    queue.begin_job(job, lease_seconds=10)
    queue.mark_retry_or_dead_letter(job, error=reason, base_delay_seconds=0, permanent=True)
    return job.job_id


def test_lineage_conflict_is_replayed_once_then_closed_terminally_without_registry_io(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3", now=lambda: clock[0])
    reason = (
        "registry_sync_failed: Registry artifact reg-x exists with conflicting "
        "distillation lineage/content for source c1"
    )
    job_id = _insert_conflict_dead_letter(queue, "c1", reason)
    first = queue.settle_lineage_conflict_dead_letters(requested_by="t", tenant_id="t1")
    assert first == {"replayed": [job_id], "closed": []}
    # Replay still conflicts: dead-lettered again with its redrive count.
    job = queue.claim_due(worker_id="w", lease_seconds=10, limit=5, tenant_id="t1")[0]
    queue.begin_job(job, lease_seconds=10)
    queue.mark_retry_or_dead_letter(job, error=reason, base_delay_seconds=0, permanent=True)
    second = queue.settle_lineage_conflict_dead_letters(requested_by="t", tenant_id="t1")
    assert second == {"replayed": [], "closed": [job_id]}
    closed = queue.get("c1")
    assert closed.status == "skipped"
    assert closed.skip_reason.startswith("registry_lineage_conflict_unresolved: ")
    assert "reg-x" in closed.skip_reason
    assert queue.dead_letter_count() == 0
    assert queue.metrics()["dead_letter"] == 0
    # Nothing left to settle; an unrelated dead letter is never touched.
    other = _insert_conflict_dead_letter(queue, "o1", "registry_sync_failed: HTTP Error 500")
    assert queue.settle_lineage_conflict_dead_letters(requested_by="t", tenant_id="t1") == {
        "replayed": [], "closed": [],
    }
    assert queue.get("o1").status == "dead_letter" and other


def test_retired_tenant_pending_rows_close_out_of_scope_only_with_proof(tmp_path):
    clock = [1_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.sqlite3", now=lambda: clock[0])
    for i in range(5):
        queue.enqueue_source_record(_tenant_src(f"r{i}", "retired"))
    window_end = clock[0] + 100
    clock[0] += 200
    queue.enqueue_source_record(_tenant_src("live", "t1"))
    # Active tenant is refused.
    refused = queue.close_retired_tenant_pending(
        retired_tenant_ids=["t1"], active_tenant_id="t1",
        enqueued_from=0, enqueued_to=window_end, requested_by="t",
    )
    assert refused["closed"] == [] and refused["refused"] == {"t1": "tenant_is_active"}
    result = queue.close_retired_tenant_pending(
        retired_tenant_ids=["retired"], active_tenant_id="t1",
        enqueued_from=0, enqueued_to=window_end, requested_by="t",
    )
    assert len(result["closed"]) == 5
    assert queue.get("r0").skip_reason.startswith("out_of_scope_retired_runtime: tenant=retired")
    assert queue.metrics()["pending"] == 1  # only the live tenant's row
    assert queue.get("live").status == "pending"
    # A tenant that enqueued after the window is not retired.
    clock[0] += 10
    queue.enqueue_source_record(_tenant_src("late", "retired"))
    again = queue.close_retired_tenant_pending(
        retired_tenant_ids=["retired"], active_tenant_id="t1",
        enqueued_from=0, enqueued_to=window_end, requested_by="t",
    )
    assert again["closed"] == [] and again["refused"] == {"retired": "tenant_enqueued_after_window"}
    assert queue.get("late").status == "pending"


# RC3-DISTILL-QUEUE-BOUNDED-COMPACT-20261221
def _seed_queue_pages(queue, count, body_bytes, status="done"):
    payload = json.dumps({"body": "x" * body_bytes})
    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO distillation_source_versions VALUES (?, ?, 'v', ?, 1)",
            ((f"s{i}", f"d{i}", payload) for i in range(count)),
        )
        conn.executemany(
            """INSERT INTO distillation_outbox
                (job_id,event_id,source_id,source_digest,event_version,idempotency_key,
                 status,enqueued_at,processed_at,available_at,max_attempts,updated_at,
                 tenant_id,source_type)
               VALUES (?,?,?,?,'v',?,?,1,?,1,3,1,'archive','internal_note')""",
            ((f"j{i}", f"e{i}", f"s{i}", f"d{i}", f"k{i}", status,
              None if status == "pending" else 2) for i in range(count)),
        )


def _queue_footprint(queue):
    stats = queue.compaction_status()
    with queue._connect() as conn:
        for key in ("page_count", "freelist_count", "page_size"):
            stats[key] = conn.execute(f"PRAGMA {key}").fetchone()[0]
        if conn.execute("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')").fetchone()[0]:
            for kind, size, payload in conn.execute(
                "SELECT type, sum(pgsize), sum(payload) FROM dbstat JOIN sqlite_master USING(name)"
                " GROUP BY type"
            ):
                stats[kind + "_bytes"] = size
                stats[kind + "_payload_bytes"] = payload
    print(json.dumps(stats, sort_keys=True))
    return stats


def _maintenance(queue, remaining=30):
    result = {}
    controller._maintain_queue(
        queue, SimpleNamespace(terminal_retention_seconds=7*86400,
                               dead_letter_retention_seconds=30*86400),
        result, remaining, lambda: 0,
    )
    return result


def test_queue_cap_partial_ticks_restart_and_live_fences(tmp_path, monkeypatch):
    from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter

    clock = [10_000_000.]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])
    # The normal CI case also crosses the real decimal cap. Opt into the
    # measured hosted scale for the full disk replay.
    full = os.environ.get("PANTHEON_RUN_COMPACTION_BENCHMARK") == "1"
    count, body = (5000, 184320) if full else (1000, 106496)
    _seed_queue_pages(queue, count, body)
    for name in ("retry", "leased", "dead", "pending"):
        queue.enqueue_source_record(_tenant_src(name, "live"))
        if name != "pending":
            job = queue.claim_due(worker_id="owner", lease_seconds=600, limit=1)[0]
            job = queue.begin_job(job, lease_seconds=600)
            if name != "leased":
                queue.mark_retry_or_dead_letter(
                    job, error=storage.DEFERRAL_ATTEMPTS_DEFERRED,
                    base_delay_seconds=3600, permanent=name == "dead",
                )
    live = {name: queue.get(name) for name in ("pending", "leased", "retry", "dead")}
    assert [job.status for job in live.values()] == ["pending", "leased", "retry_wait", "dead_letter"]
    before = _queue_footprint(queue)
    assert before["file_bytes"] > (923766784 if full else 100000000)

    config = controller.DistillationControllerConfig(
        database_url="unused", registry_url="unused", interval_seconds=60,
        max_ticks=1, state_path=tmp_path / "state", alive_path=None,
        job_queue_path=queue.path, seed_store_path=tmp_path / "seeds",
        evidence_store_path=tmp_path / "unused", source_dirs=[],
    )
    state = controller.ControllerState(
        controller_id="rc3", controller_name="distillation", environment="dev",
        tenant_id="idle", deployment={"git_sha": "sha"},
    )
    elapsed = [0.]

    def partial(**kwargs):
        kwargs["summary"]["source_read_partial"] = True
        elapsed[0] += 200 if slow else 60
        return []

    monkeypatch.setattr(controller, "read_source_records_for_tenant", partial)
    monkeypatch.setattr(controller, "_get_registry_entry", lambda *_: None)
    monkeypatch.setenv(controller.ENABLED_ENV, "0")
    slow = True

    def tick():
        result = controller.run_controller_tick(
            config=config, state=state, store=controller.ControllerStateStore(config.state_path),
            writer=DummyLoopWriter(), queue=queue, monotonic=lambda: elapsed[0],
        )
        assert result["desired"]["source_read_partial"]
        return result["reconcile"]

    for _ in range(count // 500):
        result = tick()
        assert result["pruned"]["payloads"] == 500 and not result.get("compacted")
    assert result["maintenance_deferred"]
    sparse = _queue_footprint(queue)
    assert sparse["freelist_count"] > 0 and sparse["pruned_bytes"] >= count * body
    queue = storage.DistillationJobQueue(queue.path, now=lambda: clock[0])
    slow = False
    assert tick()["compacted"]
    packed = _queue_footprint(queue)
    assert packed["file_bytes"] <= 100000000 and packed["wal_bytes"] == 0
    assert packed["pruned_bytes"] == packed["freelist_count"] == 0
    assert not tick().get("compacted")
    assert queue.count() == count + len(live)
    assert queue.get("s0", "d0").idempotency_key == "k0"
    for name, job in live.items():
        assert queue.get(name) == job
        assert queue.source_for_job(job).source_id == name
    assert [d["job_id"] for d in queue.list_dead_letters()] == [live["dead"].job_id]
    lease = live["leased"]
    queue.mark_done(lease.job_id, seed_id="saved", claim_token=lease.lease_token)
    assert queue.get("leased").status == "done"


def test_queue_cap_protected_floor_and_no_vacuum_loop(tmp_path):
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl")
    _seed_queue_pages(queue, 1000, 102400, status="pending")
    assert _maintenance(queue)["compacted"]
    packed = _queue_footprint(queue)
    with queue._connect() as conn:
        live = conn.execute(
            "SELECT SUM(length(CAST(payload_json AS BLOB))) FROM distillation_source_versions"
        ).fetchone()[0]
    assert packed["file_bytes"] == packed["last_packed_bytes"] >= live > 100000000
    assert live == 102412000 and queue.metrics()["pending"] == 1000
    assert not _maintenance(storage.DistillationJobQueue(queue.path)).get("compacted")


def test_queue_cap_crash_inside_vacuum_and_busy_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "QUEUE_CAP_BYTES", 1_000_000)
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl")
    _seed_queue_pages(queue, 500, 8192)
    queue.enqueue_source_record(_src("fenced"))
    lease = queue.claim_due(worker_id="owner", lease_seconds=3600, limit=1)[0]
    # Emulate an upgrade after the former process lost the prune counter.
    assert queue.prune()["payloads"] == 500
    with queue._connect() as conn:
        conn.execute("DROP TABLE distillation_compaction")
    child = """
import os, sys
from services.source_ingestion.distillation_worker import DistillationJobQueue
queue = DistillationJobQueue(sys.argv[1])
queue.compact(deadline=1, monotonic=lambda: os._exit(73))
"""
    crashed = subprocess.run([sys.executable, "-c", child, str(queue.path)], timeout=30)
    assert crashed.returncode == 73
    queue = storage.DistillationJobQueue(queue.path)
    assert queue.get("fenced") == lease
    with queue._connect() as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM distillation_outbox").fetchone()[0] == 501
        result = _maintenance(queue)
        assert result["maintenance_deferred"] and "checkpoint busy" in result["prune_error"]
        assert queue.get("fenced") == lease
        assert queue.compaction_status()["wal_bytes"] > 0
        reader.execute("COMMIT")
        assert _maintenance(queue)["compacted"] is False  # only the WAL needs a retry
    assert queue.path.stat().st_size < storage.QUEUE_CAP_BYTES
    with queue._connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    queue.mark_done(lease.job_id, seed_id="saved", claim_token=lease.lease_token)


def test_queue_cap_active_redrive_retains_budget_and_prune_rolls_back(tmp_path, monkeypatch):
    clock = [1_000_000.]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])
    _insert_conflict_dead_letter(queue, "redrive", "transport")
    queue.reset_to_pending("redrive")
    clock[0] += 31 * 86400
    _seed_queue_pages(queue, 1, 4096)
    with queue._connect() as conn:
        conn.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON distillation_compaction
                        BEGIN SELECT RAISE(ABORT, 'injected'); END""")
    assert "injected" in _maintenance(queue)["prune_error"]
    with queue._connect() as conn:
        assert conn.execute("SELECT pruned_at FROM distillation_outbox WHERE job_id='j0'").fetchone()[0] is None
        conn.execute("DROP TRIGGER fail_update")
    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1000)
    assert _maintenance(queue, remaining=0) == {"maintenance_deferred": True}
    assert _maintenance(queue, remaining=14)["maintenance_deferred"]
    assert queue.compaction_status()["pruned_bytes"] == 4108
    queue = storage.DistillationJobQueue(queue.path, now=lambda: clock[0])
    assert _maintenance(queue)["compacted"]
    assert queue.list_dead_letters(include_resolved=True)[0]["redrive_count"] == 1
    assert queue.get("redrive").status == "pending"


def test_queue_cap_mixed_backlog_bounded_batches_and_failed_vacuum(tmp_path, monkeypatch):
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl")
    _seed_queue_pages(queue, 6000, 1024)
    with queue._connect() as conn:
        conn.execute("BEGIN")
        conn.execute("""UPDATE distillation_outbox
                           SET status = CASE rowid % 6
                             WHEN 0 THEN 'pending' WHEN 1 THEN 'leased'
                             WHEN 2 THEN 'retry_wait' WHEN 3 THEN 'dead_letter'
                             WHEN 4 THEN 'skipped' ELSE 'done' END,
                               attempts = 1, lease_epoch = 2,
                               lease_token = CASE WHEN rowid % 6 = 1 THEN job_id END,
                               lease_expires_at = CASE WHEN rowid % 6 = 1 THEN 4e9 END""")
        conn.execute("""INSERT INTO distillation_dead_letters
                            (job_id,event_id,source_id,source_digest,payload_json,attempts,
                             reason,created_at,redrive_count,resolved_at)
                        SELECT job_id,event_id,source_id,source_digest,'{"reason":"舊"}',1,
                               'test',1,2,CASE WHEN status = 'done' THEN 2 END
                          FROM distillation_outbox WHERE status IN ('dead_letter','done')""")

    def protected():
        with queue._connect() as conn:
            return [tuple(row) for row in conn.execute(
                """SELECT o.job_id,o.status,o.lease_epoch,o.lease_token,o.lease_expires_at,
                          o.attempts,o.idempotency_key,s.payload_json,d.redrive_count,d.payload_json
                     FROM distillation_outbox o JOIN distillation_source_versions s
                       USING(source_id,source_digest)
                     LEFT JOIN distillation_dead_letters d USING(job_id)
                    WHERE o.status NOT IN ('done','skipped') ORDER BY o.job_id"""
            )]

    expected = protected()
    assert len(expected) == 4000
    for i in range(4):
        result = queue.prune()
        assert result["payloads"] == 500
        assert result["dead_letters"] == (500 if i < 2 else 0)
    assert queue.prune()["payloads"] == 0
    # Abort actual SQLite execution through the same deadline callback as a tick.
    with pytest.raises(sqlite3.OperationalError, match="interrupt"):
        queue.compact(deadline=1, monotonic=lambda: 2)
    queue = storage.DistillationJobQueue(queue.path)
    assert protected() == expected
    stats = queue.compaction_status()
    assert stats["pruned_bytes"] == 2000 * 1036 + 1000 * len('{"reason":"舊"}'.encode())
    monkeypatch.setattr(storage, "QUEUE_CAP_BYTES", stats["file_bytes"] - 1)
    assert _maintenance(queue)["compacted"]
    assert protected() == expected
    assert queue.dead_letter_count() == 1000


def test_queue_cap_resolved_window_advances_past_active_redrive(tmp_path):
    clock = [1_000_000.]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])
    _insert_conflict_dead_letter(queue, "redrive", "transport")
    queue.reset_to_pending("redrive")
    with queue._connect() as conn:
        conn.execute("""INSERT INTO distillation_dead_letters
                            (job_id,event_id,source_id,source_digest,payload_json,attempts,
                             reason,created_at,resolved_at)
                        VALUES ('old','old','s','d','{}',1,'test',1,?)""", (clock[0],))
    clock[0] += 31 * 86400
    assert queue.prune(batch=1)["dead_letters"] == 0
    queue = storage.DistillationJobQueue(queue.path, now=lambda: clock[0])
    assert queue.prune(batch=1)["dead_letters"] == 1
    assert queue.list_dead_letters(include_resolved=True)[0]["redrive_count"] == 1


def test_queue_cap_460mb_wave_convergence_and_retention_aging(tmp_path):
    """Replay convergence from >=459.7 MB (benchmark) or >100 MB (CI) to <=100 MB."""
    clock = [20_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])
    full = os.environ.get("PANTHEON_RUN_COMPACTION_BENCHMARK") == "1"
    if full:
        expired_count, recent_done_count, body = 1500, 1000, 184320
        dl_count, dl_body = 50, 102400
    else:
        expired_count, recent_done_count, body = 600, 500, 106496
        dl_count, dl_body = 20, 65536

    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        payload = json.dumps({"body": "x" * body})
        total = expired_count + recent_done_count
        conn.executemany(
            "INSERT INTO distillation_source_versions VALUES (?, ?, 'v', ?, 1)",
            ((f"s{i}", f"d{i}", payload) for i in range(total)),
        )
        conn.executemany(
            """INSERT INTO distillation_outbox
                (job_id,event_id,source_id,source_digest,event_version,idempotency_key,
                 status,enqueued_at,processed_at,available_at,max_attempts,updated_at,
                 tenant_id,source_type)
               VALUES (?,?,?,?,'v',?,?,1,?,1,3,1,'archive','internal_note')""",
            (
                (
                    f"j{i}", f"e{i}", f"s{i}", f"d{i}", f"k{i}", "done",
                    (clock[0] - 10 * 86400) if i < expired_count else (clock[0] - 1 * 86400),
                )
                for i in range(total)
            ),
        )
        dl_payload = json.dumps({"dl": "z" * dl_body})
        conn.executemany(
            """INSERT INTO distillation_dead_letters
                (job_id,event_id,source_id,source_digest,payload_json,attempts,
                 reason,created_at,redrive_count,resolved_at)
               VALUES (?,?,?,?,?,1,'resolved_test',1,1,?)""",
            (
                (f"dl{i}", f"dle{i}", f"dls{i}", f"dld{i}", dl_payload, clock[0] - 5 * 86400)
                for i in range(dl_count)
            ),
        )

    pruned_real = _tenant_src("old_real", "archive")
    old_real_job = queue.enqueue_source_record(pruned_real)
    with queue._connect() as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='done', processed_at=? WHERE job_id=?",
            (clock[0] - 10 * 86400, old_real_job.job_id),
        )

    for name in ("retry", "leased", "dead", "pending"):
        queue.enqueue_source_record(_tenant_src(name, "live"))
        if name != "pending":
            job = queue.claim_due(worker_id="owner", lease_seconds=3600, limit=1)[0]
            job = queue.begin_job(job, lease_seconds=3600)
            if name != "leased":
                queue.mark_retry_or_dead_letter(
                    job,
                    error=storage.DEFERRAL_ATTEMPTS_DEFERRED,
                    base_delay_seconds=3600,
                    permanent=(name == "dead"),
                )
    live = {name: queue.get(name) for name in ("pending", "leased", "retry", "dead")}
    assert [j.status for j in live.values()] == ["pending", "leased", "retry_wait", "dead_letter"]

    before = _queue_footprint(queue)
    assert before["file_bytes"] > (459_673_600 if full else 100_000_000)
    # Emulate a post-first-wave packed DB (last_packed_bytes == file_bytes > cap)
    with queue._connect() as conn:
        conn.execute("UPDATE distillation_compaction SET packed_bytes = ?", (before["file_bytes"],))

    # Wave 1: drain already-expired (>7d) terminal backlog without dropping unexpired rows
    for _ in range((expired_count // storage.PRUNE_BATCH) + 2):
        _maintenance(queue, remaining=150)
    after_wave1 = _queue_footprint(queue)
    assert after_wave1["file_bytes"] < before["file_bytes"]
    assert (
        after_wave1["pruned_bytes"] < storage.COMPACT_AFTER_PRUNED_BYTES
        or after_wave1["file_bytes"] > storage.QUEUE_CAP_BYTES
    )
    # Unexpired 7d done rows and unexpired 30d resolved DLQ rows are still intact
    with queue._connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM distillation_outbox WHERE status='done' AND pruned_at IS NULL"
        ).fetchone()[0] == recent_done_count
        assert conn.execute(
            "SELECT COUNT(*) FROM distillation_dead_letters WHERE resolved_at IS NOT NULL"
        ).fetchone()[0] == dl_count

    # Advance 8 days so recent_done crosses the 7d retention window
    clock[0] += 8 * 86400
    for _ in range((recent_done_count // storage.PRUNE_BATCH) + 2):
        _maintenance(queue, remaining=150)
    after_7d = _queue_footprint(queue)
    assert after_7d["file_bytes"] <= after_wave1["file_bytes"]
    assert after_7d["file_bytes"] <= storage.QUEUE_CAP_BYTES
    if full:
        assert after_7d["file_bytes"] < after_wave1["file_bytes"]
        assert after_7d["freelist_count"] == 0
    else:
        assert after_7d["pruned_bytes"] < storage.COMPACT_AFTER_PRUNED_BYTES

    # Advance 25 days (total +33d) so resolved dead letters cross the 30d retention window
    clock[0] += 25 * 86400
    for _ in range(3):
        _maintenance(queue, remaining=150)
    final = _queue_footprint(queue)
    assert final["file_bytes"] <= storage.QUEUE_CAP_BYTES
    assert final["wal_bytes"] == 0
    # Once well below cap and below the 64 MiB hysteresis, vacuum_due skips redundant VACUUM.
    assert final["free_bytes"] < storage.COMPACT_AFTER_PRUNED_BYTES or final["freelist_count"] == 0
    with queue._connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM distillation_dead_letters WHERE resolved_at IS NOT NULL"
        ).fetchone()[0] == 0

    # Protected work and permanent idempotency identities all survive
    assert queue.count() == total + 1 + len(live)
    assert queue.get("s0", "d0").idempotency_key == "k0"
    with queue._connect() as conn:
        assert conn.execute(
            "SELECT payload_json FROM distillation_source_versions WHERE source_id=? AND source_digest=?",
            (pruned_real.source_id, old_real_job.source_digest),
        ).fetchone()[0] == storage.PRUNED_PAYLOAD_JSON
    re_enqueued = queue.enqueue_source_record(pruned_real)
    assert re_enqueued.job_id == old_real_job.job_id
    assert re_enqueued.status == storage.DistillationJobStatus.DONE
    assert queue.count() == total + 1 + len(live)
    for name, job in live.items():
        assert queue.get(name) == job
        assert queue.source_for_job(job).source_id == name
    assert [d["job_id"] for d in queue.list_dead_letters()] == [live["dead"].job_id]
    lease = live["leased"]
    queue.mark_done(lease.job_id, seed_id="saved", claim_token=lease.lease_token)
    assert queue.get("leased").status == "done"


def test_queue_cap_wal_sidecar_over_cap_triggers_checkpoint_only(tmp_path, monkeypatch):
    """When file_bytes <= cap and WAL >= 8 MiB pushes total > cap, checkpoint_only runs."""
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl")
    calls: list[bool] = []
    cap = 100_000_000
    wal = 10 * 1024 * 1024  # 10 MiB >= 8 MiB
    file_b = 95 * 1024 * 1024  # 95 MB <= 100 MB, 95 MB + 10 MiB > 100 MB
    monkeypatch.setattr(
        queue,
        "prune",
        lambda **kwargs: {"payloads": 0, "inbox": 0, "dead_letters": 0, "bytes": 0},
    )
    monkeypatch.setattr(
        queue,
        "compaction_status",
        lambda: {
            "file_bytes": file_b,
            "wal_bytes": wal if not calls else 0,
            "page_bytes": file_b,
            "free_bytes": 0,
            "pruned_bytes": 0,
            "batches": 0,
            "last_packed_bytes": file_b,
            "cap_bytes": cap,
        },
    )
    monkeypatch.setattr(
        queue,
        "compact",
        lambda *, checkpoint_only=False, deadline=None, monotonic=None: calls.append(checkpoint_only),
    )

    result = _maintenance(queue, remaining=30)
    assert calls == [True]
    assert result["compacted"] is False
    assert result["queue_storage"]["wal_bytes"] == 0


def test_queue_cap_wal_sidecar_over_cap_defers_under_pinned_reader_then_checkpoints(
    tmp_path, monkeypatch
):
    """Real SQLite pinned reader defers >=8 MiB WAL combined-over-cap checkpoint, then converges."""
    import time

    monkeypatch.setattr(storage, "QUEUE_CAP_BYTES", 13_000_000)
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl")
    # Seed ~4 MB base DB (<= 13 MB cap) and checkpoint cleanly so file_bytes == page_bytes.
    _seed_queue_pages(queue, 200, 20_000)
    with queue._connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        file_b = queue.path.stat().st_size
        conn.execute("UPDATE distillation_compaction SET packed_bytes = ?", (file_b,))

    # Protected live jobs + one real done record for permanent deduplication verification.
    pruned_real = _tenant_src("old_real_wal", "archive")
    old_real_job = queue.enqueue_source_record(pruned_real)
    with queue._connect() as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='done', processed_at=? WHERE job_id=?",
            (time.time() - 10 * 86400, old_real_job.job_id),
        )
    for name in ("retry", "leased", "dead", "pending"):
        queue.enqueue_source_record(_tenant_src(name, "live"))
        if name != "pending":
            job = queue.claim_due(worker_id="owner", lease_seconds=3600, limit=1)[0]
            job = queue.begin_job(job, lease_seconds=3600)
            if name != "leased":
                queue.mark_retry_or_dead_letter(
                    job,
                    error=storage.DEFERRAL_ATTEMPTS_DEFERRED,
                    base_delay_seconds=3600,
                    permanent=(name == "dead"),
                )
    live = {name: queue.get(name) for name in ("pending", "leased", "retry", "dead")}
    # Pre-allocate the wal_pad row before opening the pinned reader so subsequent
    # in-place updates keep page_bytes == file_bytes while growing only the WAL.
    blob_a = json.dumps({"pad": "a" * 300_000})
    blob_b = json.dumps({"pad": "b" * 300_000})
    with queue._connect() as conn:
        conn.execute(
            "INSERT INTO distillation_source_versions VALUES ('wal_pad', 'd0', 'v', ?, 1)",
            (blob_a,),
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        base_file = queue.path.stat().st_size
        conn.execute("UPDATE distillation_compaction SET packed_bytes = ?", (base_file,))
    count_before = queue.count()

    # Open a real SQLite reader transaction to pin the WAL.
    reader = sqlite3.connect(queue.path, timeout=5.0, isolation_level=None)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM distillation_outbox").fetchone()[0] == count_before

        # Generate >= 8 MiB (and < 13 MB cap) of WAL frames by rewriting the existing
        # row's payload in-place across transactions while the reader pins the snapshot.
        with queue._connect() as conn:
            for idx in range(30):
                conn.execute(
                    "UPDATE distillation_source_versions SET payload_json = ? WHERE source_id = 'wal_pad'",
                    (blob_b if idx % 2 else blob_a,),
                )
                conn.commit()
        stats = queue.compaction_status()
        assert stats["file_bytes"] <= stats["cap_bytes"], stats
        assert stats["file_bytes"] == stats["page_bytes"], stats
        assert stats["wal_bytes"] >= 8 * 1024 * 1024, stats
        assert stats["wal_bytes"] < stats["cap_bytes"], stats
        assert stats["file_bytes"] + stats["wal_bytes"] > stats["cap_bytes"], stats
        assert not queue.vacuum_due(stats, full_batch=False), stats

        # Pinned reader blocks TRUNCATE checkpoint -> deferred safely without data loss.
        deferred = _maintenance(queue, remaining=30)
        assert deferred.get("maintenance_deferred") is True, deferred
        assert "checkpoint busy" in deferred.get("prune_error", ""), deferred
        assert queue.compaction_status()["wal_bytes"] >= 8 * 1024 * 1024
        for name, job in live.items():
            assert queue.get(name) == job

        # Commit reader without closing it yet so SQLite's last-connection-close
        # checkpoint does not run before _maintain_queue executes checkpoint_only.
        reader.execute("COMMIT")
        assert queue.compaction_status()["wal_bytes"] >= 8 * 1024 * 1024

        # Once reader releases, checkpoint_only drains the WAL to 0 B cleanly.
        resolved = _maintenance(queue, remaining=30)
        assert not resolved.get("maintenance_deferred"), resolved
        assert resolved["compacted"] is False
        assert resolved["queue_storage"]["wal_bytes"] == 0
    finally:
        if reader.in_transaction:
            reader.execute("ROLLBACK")
        reader.close()

    with queue._connect() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()

    # Protected jobs and permanent dedup survive intact.
    for name, job in live.items():
        assert queue.get(name) == job
        assert queue.source_for_job(job).source_id == name
    assert [d["job_id"] for d in queue.list_dead_letters()] == [live["dead"].job_id]
    lease = live["leased"]
    queue.mark_done(lease.job_id, seed_id="saved", claim_token=lease.lease_token)
    assert queue.get("leased").status == "done"

    re_enqueued = queue.enqueue_source_record(pruned_real)
    assert re_enqueued.job_id == old_real_job.job_id
    assert re_enqueued.status == storage.DistillationJobStatus.DONE
    assert queue.count() == count_before


def test_busy_tick_reserves_maintenance_window_and_compacts_over_cap_queue(
    tmp_path, monkeypatch
):
    """Busy ticks must reserve tail budget so catch_up cannot starve due VACUUM."""
    from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter

    monkeypatch.setattr(storage, "QUEUE_CAP_BYTES", 2_000_000)
    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1_000_000)
    clock = [20_000_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])

    # Seed expired (>7d) terminal backlog that crosses QUEUE_CAP_BYTES.
    _seed_queue_pages(queue, 300, 12_000)
    old_done = _tenant_src("old_done_perm", "live")
    old_done_job = queue.enqueue_source_record(old_done)
    with queue._connect() as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='done', processed_at=? WHERE job_id=?",
            (clock[0] - 10 * 86400, old_done_job.job_id),
        )
    # Pre-prune so vacuum_due is already True at tick start (over-cap sparse/free DB).
    pruned = queue.prune(batch=500)
    assert pruned["payloads"] == 301
    before = queue.compaction_status()
    assert before["file_bytes"] > storage.QUEUE_CAP_BYTES
    assert queue.vacuum_due(before, full_batch=False)

    # Seed a backlog of live pending jobs that would consume the whole tick if unreserved.
    for i in range(40):
        queue.enqueue_source_record(_tenant_src(f"busy-{i:02d}", "live"))

    config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=tmp_path / "state.json",
        alive_path=None,
        job_queue_path=queue.path,
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[],
    )
    state = controller.ControllerState(
        controller_id="rc3-reserve",
        controller_name="distillation",
        environment="dev",
        tenant_id="live",
        deployment={"git_sha": "sha"},
    )
    elapsed = [0.0]

    def fake_read(**kwargs):
        elapsed[0] += 60.0
        return []

    def fake_sync(request):
        elapsed[0] += 5.0
        return storage.RegistrySyncResult(
            registry_id=f"reg-{request.job.job_id}",
            strategy_id=f"strat-{request.job.source_id}",
            version="1.0.0",
            checksum="chk",
            status="synced",
        )

    monkeypatch.setattr(controller, "read_source_records_for_tenant", fake_read)
    monkeypatch.setattr(controller, "_make_registry_sync", lambda _: fake_sync)
    monkeypatch.setenv(controller.ENABLED_ENV, "0")
    lease_redrive_calls: list[dict] = []
    orig_lease_redrive = queue.redrive_lease_expired_dead_letters

    def spy_lease_redrive(**kwargs):
        lease_redrive_calls.append(kwargs)
        return orig_lease_redrive(**kwargs)

    monkeypatch.setattr(queue, "redrive_lease_expired_dead_letters", spy_lease_redrive)

    result = controller.run_controller_tick(
        config=config,
        state=state,
        store=controller.ControllerStateStore(config.state_path),
        writer=DummyLoopWriter(),
        queue=queue,
        monotonic=lambda: elapsed[0],
    )
    reconcile = result["reconcile"]
    # Whole tick budget is 210s (300 - 60 - 30); source read took 60s.
    # vacuum_due is already True at tick start, so maintenance runs BEFORE catch_up
    # and catch_up then processes 30 jobs * 5s = 150s (elapsed 210s).
    assert elapsed[0] == 210.0
    assert reconcile["processed"] == 30
    assert lease_redrive_calls == []
    assert reconcile["recovery_deferred"] is True
    assert reconcile["queue_maintenance_deferred"] is False
    assert reconcile["maintenance_deferred"] is True
    assert reconcile["compacted"] is True
    packed = reconcile["queue_storage"]
    assert packed["file_bytes"] <= storage.QUEUE_CAP_BYTES
    assert packed["wal_bytes"] == 0
    # Remaining live pending work and permanent deduplication identity survive intact.
    metrics = queue.metrics()
    assert metrics["done"] == 301 + 30
    assert metrics["pending"] == 10
    re_enqueued = queue.enqueue_source_record(old_done)
    assert re_enqueued.job_id == old_done_job.job_id
    assert re_enqueued.status == storage.DistillationJobStatus.DONE

    # Under-budget control (5 jobs -> 85s < 190s work_deadline): lease redrive runs,
    # compaction runs, and neither recovery nor queue maintenance is deferred.
    under_dir = tmp_path / "under_budget"
    under_queue = storage.DistillationJobQueue(under_dir / "queue.jsonl", now=lambda: clock[0])
    _seed_queue_pages(under_queue, 300, 12_000)
    assert under_queue.prune(batch=500)["payloads"] == 300
    assert under_queue.vacuum_due(under_queue.compaction_status(), full_batch=False)
    for i in range(5):
        under_queue.enqueue_source_record(_tenant_src(f"under-{i:02d}", "live"))
    under_config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=under_dir / "state.json",
        alive_path=None,
        job_queue_path=under_queue.path,
        seed_store_path=under_dir / "seeds.jsonl",
        evidence_store_path=under_dir / "unused.jsonl",
        source_dirs=[],
    )
    under_redrive_calls: list[dict] = []
    orig_under_redrive = under_queue.redrive_lease_expired_dead_letters

    def spy_under_redrive(**kwargs):
        under_redrive_calls.append(kwargs)
        return orig_under_redrive(**kwargs)

    monkeypatch.setattr(under_queue, "redrive_lease_expired_dead_letters", spy_under_redrive)
    elapsed[0] = 0.0
    under_result = controller.run_controller_tick(
        config=under_config,
        state=state,
        store=controller.ControllerStateStore(under_config.state_path),
        writer=DummyLoopWriter(),
        queue=under_queue,
        monotonic=lambda: elapsed[0],
    )
    under_reconcile = under_result["reconcile"]
    assert under_reconcile["processed"] == 5
    assert len(under_redrive_calls) == 1
    assert under_reconcile["recovery_deferred"] is False
    assert under_reconcile["queue_maintenance_deferred"] is False
    assert under_reconcile["maintenance_deferred"] is False
    assert under_reconcile["compacted"] is True


def test_below_cap_or_packed_floor_does_not_reduce_catch_up_deadline(
    tmp_path, monkeypatch
):
    """Normal below-cap/packed queues reserve 0s; WAL-over-cap reserves maintenance tail."""
    from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter

    # 1. Below-cap queue -> 0s reserve.
    queue = storage.DistillationJobQueue(tmp_path / "small.jsonl")
    assert controller._maintenance_reserve_seconds(queue, 210.0) == 0.0

    # 2. Whole budget <= reserve -> 0s reserve (never produce a negative/non-positive window).
    assert controller._maintenance_reserve_seconds(queue, 15.0) == 0.0

    # 3. Packed over-cap protected floor (vacuum_due=False, _checkpoint_due=False) -> 0s reserve.
    monkeypatch.setattr(
        queue,
        "compaction_status",
        lambda: {
            "file_bytes": 150_000_000,
            "wal_bytes": 0,
            "page_bytes": 150_000_000,
            "free_bytes": 0,
            "pruned_bytes": 0,
            "batches": 0,
            "last_packed_bytes": 150_000_000,
            "cap_bytes": 100_000_000,
        },
    )
    assert controller._maintenance_reserve_seconds(queue, 210.0) == 0.0

    # 4. WAL >= 8 MiB pushing file_bytes + wal_bytes > cap_bytes -> reserves full maintenance tail.
    calls: list[bool] = []
    wal_state = {"wal": 10 * 1024 * 1024}
    monkeypatch.setattr(
        queue,
        "compaction_status",
        lambda: {
            "file_bytes": 95 * 1024 * 1024,
            "wal_bytes": wal_state["wal"],
            "page_bytes": 95 * 1024 * 1024,
            "free_bytes": 0,
            "pruned_bytes": 0,
            "batches": 0,
            "last_packed_bytes": 95 * 1024 * 1024,
            "cap_bytes": 100_000_000,
        },
    )
    assert (
        controller._maintenance_reserve_seconds(queue, 210.0)
        == controller.COMPACT_MAINTENANCE_RESERVE_SECONDS
    )

    monkeypatch.setattr(
        queue,
        "prune",
        lambda **kwargs: {"payloads": 0, "inbox": 0, "dead_letters": 0, "bytes": 0},
    )
    monkeypatch.setattr(
        queue,
        "compact",
        lambda *, checkpoint_only=False, deadline=None, monotonic=None: (
            calls.append(checkpoint_only),
            wal_state.__setitem__("wal", 0),
        ),
    )
    for i in range(40):
        queue.enqueue_source_record(_tenant_src(f"wal-busy-{i:02d}", "live"))
    config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=tmp_path / "wal-state.json",
        alive_path=None,
        job_queue_path=queue.path,
        seed_store_path=tmp_path / "wal-seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[],
    )
    state = controller.ControllerState(
        controller_id="rc3-wal-reserve",
        controller_name="distillation",
        environment="dev",
        tenant_id="live",
        deployment={"git_sha": "sha"},
    )
    elapsed = [0.0]
    monkeypatch.setattr(
        controller,
        "read_source_records_for_tenant",
        lambda **kwargs: (elapsed.__setitem__(0, elapsed[0] + 60.0) or []),
    )
    monkeypatch.setattr(
        controller,
        "_make_registry_sync",
        lambda _: lambda req: (
            elapsed.__setitem__(0, elapsed[0] + 5.0)
            or storage.RegistrySyncResult(
                registry_id=f"reg-{req.job.job_id}",
                strategy_id=f"strat-{req.job.source_id}",
                version="1.0.0",
                checksum="chk",
                status="synced",
            )
        ),
    )
    monkeypatch.setenv(controller.ENABLED_ENV, "0")
    result = controller.run_controller_tick(
        config=config,
        state=state,
        store=controller.ControllerStateStore(config.state_path),
        writer=DummyLoopWriter(),
        queue=queue,
        monotonic=lambda: elapsed[0],
    )
    assert calls == [True]
    assert result["reconcile"]["compacted"] is False
    assert result["reconcile"]["recovery_deferred"] is True
    assert result["reconcile"]["queue_maintenance_deferred"] is False
    assert result["reconcile"]["maintenance_deferred"] is True
    assert result["reconcile"]["queue_storage"]["wal_bytes"] == 0
    assert result["reconcile"]["processed"] == 30
    assert queue.metrics()["pending"] == 10

    # 5. _prune_due DLQ check: expired deletable resolved DLQ reserves 20s,
    #    while an expired active-redriven resolved DLQ (outbox still pending) reserves 0s.
    dlq_clock = [1_000_000.0]
    dlq_config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=tmp_path / "dlq-state.json",
        alive_path=None,
        job_queue_path=tmp_path / "dlq-active.jsonl",
        seed_store_path=tmp_path / "dlq-seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[],
    )
    dlq_active = storage.DistillationJobQueue(tmp_path / "dlq-active.jsonl", now=lambda: dlq_clock[0])
    _insert_conflict_dead_letter(dlq_active, "redriven-active", "transport")
    dlq_active.reset_to_pending("redriven-active")
    dlq_clock[0] += 31 * 86400
    assert controller._prune_due(dlq_active, dlq_config) is False
    assert controller._maintenance_reserve_seconds(dlq_active, 210.0, dlq_config) == 0.0

    dlq_del = storage.DistillationJobQueue(tmp_path / "dlq-deletable.jsonl", now=lambda: dlq_clock[0])
    with dlq_del._connect() as conn:
        conn.execute(
            """INSERT INTO distillation_dead_letters
                 (job_id,event_id,source_id,source_digest,payload_json,attempts,
                  reason,created_at,resolved_at)
               VALUES ('dl-old','e-old','s-old','d-old','{}',1,'resolved',1,?)""",
            (dlq_clock[0] - 31 * 86400,),
        )
    assert controller._prune_due(dlq_del, dlq_config) is True
    assert (
        controller._maintenance_reserve_seconds(dlq_del, 210.0, dlq_config)
        == controller.COMPACT_MAINTENANCE_RESERVE_SECONDS
    )


def test_packed_over_cap_aged_past_retention_prunes_and_compacts_without_pre_prune(
    tmp_path, monkeypatch
):
    """Packed over-cap DB aging past retention reserves tail for prune+compact without pre-prune."""
    from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter

    clock = [10_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])
    _seed_queue_pages(queue, 300, 350_000)
    old_done = _tenant_src("old_done_dedup", "live")
    old_done_job = queue.enqueue_source_record(old_done)
    with queue._connect() as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='done', processed_at=2 WHERE job_id=?",
            (old_done_job.job_id,),
        )
    queue.compact()
    packed_initial = queue.compaction_status()
    assert packed_initial["file_bytes"] > storage.QUEUE_CAP_BYTES
    assert packed_initial["file_bytes"] == packed_initial["page_bytes"] == packed_initial["last_packed_bytes"]
    assert packed_initial["free_bytes"] == 0
    assert packed_initial["pruned_bytes"] == 0
    assert packed_initial["wal_bytes"] == 0

    config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=tmp_path / "state.json",
        alive_path=None,
        job_queue_path=queue.path,
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[],
    )
    state = controller.ControllerState(
        controller_id="rc3-aged-no-preprune",
        controller_name="distillation",
        environment="dev",
        tenant_id="live",
        deployment={"git_sha": "sha"},
    )

    # Advance 8 days past terminal retention WITHOUT calling queue.prune().
    clock[0] += 8 * 86400
    stats = queue.compaction_status()
    assert not queue.vacuum_due(stats, full_batch=False)
    assert not controller._checkpoint_due(stats)
    assert controller._prune_due(queue, config) is True
    assert (
        controller._maintenance_reserve_seconds(queue, 210.0, config)
        == controller.COMPACT_MAINTENANCE_RESERVE_SECONDS
    )

    for i in range(65):
        queue.enqueue_source_record(_tenant_src(f"aged-live-{i:02d}", "live"))

    elapsed = [0.0]
    monkeypatch.setattr(
        controller,
        "read_source_records_for_tenant",
        lambda **kwargs: (elapsed.__setitem__(0, elapsed[0] + 60.0) or []),
    )
    monkeypatch.setattr(
        controller,
        "_make_registry_sync",
        lambda _: lambda req: (
            elapsed.__setitem__(0, elapsed[0] + 5.0)
            or storage.RegistrySyncResult(
                registry_id=f"reg-{req.job.job_id}",
                strategy_id=f"strat-{req.job.source_id}",
                version="1.0.0",
                checksum="chk",
                status="synced",
            )
        ),
    )
    monkeypatch.setenv(controller.ENABLED_ENV, "0")

    # Tick 1: reserves 20s, processes 26 jobs, prunes all 301 expired rows, compacts <= 1 MB.
    tick1 = controller.run_controller_tick(
        config=config,
        state=state,
        store=controller.ControllerStateStore(config.state_path),
        writer=DummyLoopWriter(),
        queue=queue,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert tick1["processed"] == 26
    assert tick1["pruned"]["payloads"] == 301
    assert tick1["compacted"] is True
    assert tick1["queue_storage"]["file_bytes"] <= 1_000_000
    assert tick1["queue_storage"]["wal_bytes"] == 0
    assert tick1["queue_maintenance_deferred"] is False
    assert tick1["recovery_deferred"] is True
    assert tick1["maintenance_deferred"] is True

    # Tick 2: reserves 0s, processes 30 jobs, remains well below QUEUE_CAP_BYTES.
    assert controller._maintenance_reserve_seconds(queue, 210.0, config) == 0.0
    elapsed[0] = 0.0
    tick2 = controller.run_controller_tick(
        config=config,
        state=state,
        store=controller.ControllerStateStore(config.state_path),
        writer=DummyLoopWriter(),
        queue=queue,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert tick2["processed"] == 30
    assert tick2["queue_maintenance_deferred"] is True
    assert queue.compaction_status()["file_bytes"] <= 1_000_000
    assert queue.compaction_status()["file_bytes"] <= storage.QUEUE_CAP_BYTES

    # Pending work and permanent deduplication identity survive intact.
    assert tick1["processed"] + tick2["processed"] == 56
    assert queue.metrics()["pending"] == 9
    re_enqueued = queue.enqueue_source_record(old_done)
    assert re_enqueued.job_id == old_done_job.job_id
    assert re_enqueued.status == storage.DistillationJobStatus.DONE


def test_packed_over_cap_protected_only_control_skips_reserve_and_vacuum_loop(
    tmp_path, monkeypatch
):
    """Protected-only packed over-cap DB reserves 0s and never runs VACUUM."""
    from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter

    clock = [10_000.0]
    queue = storage.DistillationJobQueue(tmp_path / "queue.jsonl", now=lambda: clock[0])
    _seed_queue_pages(queue, 300, 350_000, status="pending")
    recent_done = _tenant_src("recent_done_unexpired", "archive")
    recent_done_job = queue.enqueue_source_record(recent_done)
    unexpired_processed_at = clock[0] + 8 * 86400 - 3 * 86400
    with queue._connect() as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='done', processed_at=? WHERE job_id=?",
            (unexpired_processed_at, recent_done_job.job_id),
        )
    queue.compact()
    packed_initial = queue.compaction_status()
    assert packed_initial["file_bytes"] == packed_initial["page_bytes"] == packed_initial["last_packed_bytes"]
    assert packed_initial["file_bytes"] > storage.QUEUE_CAP_BYTES
    assert packed_initial["free_bytes"] == 0
    assert packed_initial["pruned_bytes"] == 0
    assert packed_initial["wal_bytes"] == 0

    config = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=tmp_path / "state.json",
        alive_path=None,
        job_queue_path=queue.path,
        seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "unused.jsonl",
        source_dirs=[],
    )
    state = controller.ControllerState(
        controller_id="rc3-protected-only",
        controller_name="distillation",
        environment="dev",
        tenant_id="live",
        deployment={"git_sha": "sha"},
    )

    clock[0] += 8 * 86400
    assert controller._prune_due(queue, config) is False
    assert controller._maintenance_reserve_seconds(queue, 210.0, config) == 0.0

    for i in range(35):
        queue.enqueue_source_record(_tenant_src(f"prot-live-{i:02d}", "live"))

    compact_calls: list[bool] = []
    orig_compact = queue.compact

    def spy_compact(**kwargs):
        compact_calls.append(kwargs.get("checkpoint_only", False))
        return orig_compact(**kwargs)

    monkeypatch.setattr(queue, "compact", spy_compact)
    elapsed = [0.0]
    monkeypatch.setattr(
        controller,
        "read_source_records_for_tenant",
        lambda **kwargs: (elapsed.__setitem__(0, elapsed[0] + 60.0) or []),
    )
    monkeypatch.setattr(
        controller,
        "_make_registry_sync",
        lambda _: lambda req: (
            elapsed.__setitem__(0, elapsed[0] + 5.0)
            or storage.RegistrySyncResult(
                registry_id=f"reg-{req.job.job_id}",
                strategy_id=f"strat-{req.job.source_id}",
                version="1.0.0",
                checksum="chk",
                status="synced",
            )
        ),
    )
    monkeypatch.setenv(controller.ENABLED_ENV, "0")

    reconcile = controller.run_controller_tick(
        config=config,
        state=state,
        store=controller.ControllerStateStore(config.state_path),
        writer=DummyLoopWriter(),
        queue=queue,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert reconcile["processed"] == 30
    assert compact_calls == []
    with queue._connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM distillation_outbox WHERE tenant_id='archive' AND status='pending' AND pruned_at IS NULL"
        ).fetchone()[0] == 300
        assert conn.execute(
            "SELECT pruned_at FROM distillation_outbox WHERE job_id=?",
            (recent_done_job.job_id,),
        ).fetchone()[0] is None


def test_non_aligned_sustained_load_ticks_compact_without_starvation(
    tmp_path, monkeypatch
):
    """Non-aligned slow jobs cannot starve due compaction or deferred prune across ticks."""
    from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter

    # Sub-case A: exact 8s-job replay with process restart between Tick 1 and Tick 2.
    dir_a = tmp_path / "jobs_8s"
    clock_a = [10_000.0]
    queue_a = storage.DistillationJobQueue(dir_a / "queue.jsonl", now=lambda: clock_a[0])
    _seed_queue_pages(queue_a, 300, 350_000)
    old_done = _tenant_src("old_done_8s", "live")
    old_done_job = queue_a.enqueue_source_record(old_done)
    with queue_a._connect() as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='done', processed_at=2 WHERE job_id=?",
            (old_done_job.job_id,),
        )
    queue_a.compact()
    clock_a[0] += 8 * 86400
    for i in range(65):
        queue_a.enqueue_source_record(_tenant_src(f"slow8-{i:02d}", "live"))

    config_a = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=dir_a / "state.json",
        alive_path=None,
        job_queue_path=queue_a.path,
        seed_store_path=dir_a / "seeds.jsonl",
        evidence_store_path=dir_a / "unused.jsonl",
        source_dirs=[],
    )
    state_a = controller.ControllerState(
        controller_id="rc3-8s-sustained",
        controller_name="distillation",
        environment="dev",
        tenant_id="live",
        deployment={"git_sha": "sha"},
    )
    elapsed = [0.0]
    sync_seconds = [8.0]
    monkeypatch.setattr(
        controller,
        "read_source_records_for_tenant",
        lambda **kwargs: (elapsed.__setitem__(0, elapsed[0] + 60.0) or []),
    )
    monkeypatch.setattr(
        controller,
        "_make_registry_sync",
        lambda _: lambda req: (
            elapsed.__setitem__(0, elapsed[0] + sync_seconds[0])
            or storage.RegistrySyncResult(
                registry_id=f"reg-{req.job.job_id}",
                strategy_id=f"strat-{req.job.source_id}",
                version="1.0.0",
                checksum="chk",
                status="synced",
            )
        ),
    )
    monkeypatch.setenv(controller.ENABLED_ENV, "0")
    controller._MAINTENANCE_DEFERRED.clear()

    # Tick 1: reserves 20s, finishes 17 jobs at 196s (14s left), prunes 301, defers VACUUM.
    tick1 = controller.run_controller_tick(
        config=config_a,
        state=state_a,
        store=controller.ControllerStateStore(config_a.state_path),
        writer=DummyLoopWriter(),
        queue=queue_a,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert tick1["processed"] == 17
    assert elapsed[0] == 196.0
    assert tick1["pruned"]["payloads"] == 301
    assert tick1["queue_maintenance_deferred"] is True
    assert tick1["recovery_deferred"] is True
    assert tick1["maintenance_deferred"] is True
    assert tick1["queue_storage"]["file_bytes"] > storage.QUEUE_CAP_BYTES
    assert tick1["queue_storage"]["pruned_bytes"] > storage.QUEUE_CAP_BYTES
    assert tick1["queue_storage"]["wal_bytes"] == 0

    # Simulate process restart: clear in-memory flag and reopen SQLite queue.
    controller._MAINTENANCE_DEFERRED.clear()
    queue_a = storage.DistillationJobQueue(queue_a.path, now=lambda: clock_a[0])

    # Tick 2: services durable outstanding compaction debt before catch_up within same budget.
    elapsed[0] = 0.0
    tick2 = controller.run_controller_tick(
        config=config_a,
        state=state_a,
        store=controller.ControllerStateStore(config_a.state_path),
        writer=DummyLoopWriter(),
        queue=queue_a,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert tick2["compacted"] is True
    assert tick2["queue_storage"]["file_bytes"] <= 1_000_000
    assert tick2["queue_storage"]["wal_bytes"] == 0
    assert tick2["queue_maintenance_deferred"] is False
    assert tick2["recovery_deferred"] is True
    assert tick2["maintenance_deferred"] is True
    assert tick2["processed"] == 19

    # Tick 3: processes 19 more live jobs while staying compacted.
    elapsed[0] = 0.0
    tick3 = controller.run_controller_tick(
        config=config_a,
        state=state_a,
        store=controller.ControllerStateStore(config_a.state_path),
        writer=DummyLoopWriter(),
        queue=queue_a,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert tick3["processed"] == 19
    assert queue_a.compaction_status()["file_bytes"] <= 1_000_000

    # Tick 4: finishes remaining 10 jobs under budget; recovery & dedup intact.
    redrive_calls: list[dict] = []
    orig_redrive = queue_a.redrive_lease_expired_dead_letters
    monkeypatch.setattr(
        queue_a,
        "redrive_lease_expired_dead_letters",
        lambda **kwargs: (redrive_calls.append(kwargs) or orig_redrive(**kwargs)),
    )
    elapsed[0] = 0.0
    tick4 = controller.run_controller_tick(
        config=config_a,
        state=state_a,
        store=controller.ControllerStateStore(config_a.state_path),
        writer=DummyLoopWriter(),
        queue=queue_a,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert tick4["processed"] == 10
    assert len(redrive_calls) == 1
    assert tick4["recovery_deferred"] is False
    assert tick4["queue_maintenance_deferred"] is False
    assert tick4["maintenance_deferred"] is False
    assert tick1["processed"] + tick2["processed"] + tick3["processed"] + tick4["processed"] == 65
    assert queue_a.metrics()["pending"] == 0
    assert queue_a.metrics()["done"] == 301 + 65
    re_enqueued = queue_a.enqueue_source_record(old_done)
    assert re_enqueued.job_id == old_done_job.job_id
    assert re_enqueued.status == storage.DistillationJobStatus.DONE

    # Sub-case B: 25s jobs overrun tick_deadline so even prune() is skipped on Tick 1.
    dir_b = tmp_path / "jobs_25s"
    clock_b = [10_000.0]
    queue_b = storage.DistillationJobQueue(dir_b / "queue.jsonl", now=lambda: clock_b[0])
    _seed_queue_pages(queue_b, 300, 350_000)
    queue_b.compact()
    clock_b[0] += 8 * 86400
    for i in range(20):
        queue_b.enqueue_source_record(_tenant_src(f"slow25-{i:02d}", "live"))
    config_b = controller.DistillationControllerConfig(
        database_url="unused",
        registry_url="unused",
        interval_seconds=60,
        max_ticks=1,
        state_path=dir_b / "state.json",
        alive_path=None,
        job_queue_path=queue_b.path,
        seed_store_path=dir_b / "seeds.jsonl",
        evidence_store_path=dir_b / "unused.jsonl",
        source_dirs=[],
    )
    state_b = controller.ControllerState(
        controller_id="rc3-25s-overrun",
        controller_name="distillation",
        environment="dev",
        tenant_id="live",
        deployment={"git_sha": "sha"},
    )
    sync_seconds[0] = 25.0
    controller._MAINTENANCE_DEFERRED.clear()

    elapsed[0] = 0.0
    over1 = controller.run_controller_tick(
        config=config_b,
        state=state_b,
        store=controller.ControllerStateStore(config_b.state_path),
        writer=DummyLoopWriter(),
        queue=queue_b,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert over1["processed"] == 6
    assert elapsed[0] == 210.0
    assert over1["queue_maintenance_deferred"] is True
    assert "pruned" not in over1
    assert controller._MAINTENANCE_DEFERRED.get(str(queue_b.path)) is True

    # Tick 2: deferred flag + _prune_due runs bounded pre-work prune+compact before catch_up.
    elapsed[0] = 0.0
    over2 = controller.run_controller_tick(
        config=config_b,
        state=state_b,
        store=controller.ControllerStateStore(config_b.state_path),
        writer=DummyLoopWriter(),
        queue=queue_b,
        monotonic=lambda: elapsed[0],
    )["reconcile"]
    assert over2["pruned"]["payloads"] == 300
    assert over2["compacted"] is True
    assert over2["queue_storage"]["file_bytes"] <= 1_000_000
    assert over2["queue_storage"]["wal_bytes"] == 0
    assert over2["queue_maintenance_deferred"] is False
    assert over2["processed"] == 6
    assert str(queue_b.path) not in controller._MAINTENANCE_DEFERRED


def _market_snapshot(size=6000):
    return SourceRecord(
        source_id="market-one", connector_id="prices", source_type="market",
        title="行情", content_ref="prices://tw", trace_id="first",
        metadata={"tenant_id": "t", "bundle": "x" * size},
    )


def test_terminal_market_skip_lossless_across_reopen_replay_reset_and_expiry(tmp_path):
    clock = [1_000_000.]
    queue = storage.DistillationJobQueue(tmp_path / "queue", now=lambda: clock[0])
    source = _market_snapshot()
    job = queue.enqueue_source_record(source)

    def stored():
        with queue._connect() as conn:
            return conn.execute("SELECT payload_json FROM distillation_source_versions").fetchone()[0]

    original = stored()
    lease = queue.claim_due(worker_id="w", limit=1)[0]
    with pytest.raises(storage.DistillationLeaseError):
        queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON, claim_token="stale")
    assert stored() == original
    queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON, claim_token=lease.lease_token)
    queue = storage.DistillationJobQueue(queue.path, now=lambda: clock[0])
    packed = stored()
    assert len(packed) < len(original) // 2
    assert json.loads(packed)["metadata"]["tenant_id"] == "t"
    assert queue.source_for_job(job).to_dict() == source.to_dict()
    replay = storage.dataclasses.replace(source, trace_id="next")
    assert queue.enqueue_source_record(replay).status == "skipped"
    assert queue.count() == 1 and stored() == packed
    assert queue.source_for_job(job).trace_id == "first"
    assert queue.reset_to_pending(job.source_id).idempotency_key == job.idempotency_key
    assert stored() == original
    queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON)
    clock[0] += 7 * 86400
    assert queue.prune()["payloads"] == 0 and stored() == packed
    clock[0] += 1
    assert queue.prune()["bytes"] == len(packed)
    assert stored() == storage.PRUNED_PAYLOAD_JSON
    assert queue.enqueue_source_record(source).job_id == job.job_id
    assert queue.count() == 1


def test_market_compaction_bounds_and_corrupt_reset_rollback(tmp_path):
    queue = storage.DistillationJobQueue(tmp_path / "queue")
    for size, reason in ((100, storage.MARKET_SOURCE_SKIP_REASON),
                         (storage._MAX_PACKED_INPUT, storage.MARKET_SOURCE_SKIP_REASON),
                         (6000, "another reason")):
        source = _market_snapshot(size)
        job = queue.enqueue_source_record(source)
        queue.mark_skipped(job.job_id, reason=reason)
        with queue._connect() as conn:
            assert conn.execute(
                "SELECT payload_json FROM distillation_source_versions WHERE source_digest=?",
                (job.source_digest,),
            ).fetchone()[0] == storage._canonical_json(source.to_dict())

    queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON)
    with queue._connect() as conn:
        conn.execute("UPDATE distillation_source_versions SET payload_json=? WHERE source_digest=?",
                     ('{"_market_zlib_v1":"invalid!"}', job.source_digest))
    with pytest.raises(storage.DistillationError, match="packed market"):
        queue.reset_to_pending(job.source_id)
    assert queue.get(job.source_id).status == "skipped"


def _scale_record(i, length, family):
    # Distinct long ids and incompressible per-observation material. Calibrate
    # against the #9517 market codec sample, not zero-filled market rows.
    token = storage.hashlib.sha256(str(i).encode()).hexdigest()
    source_id = f"tw-official:prices:TWSE:{i:06}:{token[:48]}"
    if not length:
        return source_id, "sha256:" + storage.hashlib.sha256(source_id.encode()).hexdigest(), storage.PRUNED_PAYLOAD_JSON
    entropy = storage.base64.b64encode(
        storage.hashlib.shake_256(token.encode()).digest(550)
        + storage.hashlib.shake_256(b"common feed fields").digest(500)
    ).decode()
    source = SourceRecord(
        source_id=source_id, connector_id="offline", source_type=family,
        title="market report", content_ref=f"file:///{token}", trace_id=token,
        created_at="2026-12-28T00:00:00Z",
        metadata={"tenant_id": "tenant-dev", "data": entropy, "body": ""},
    )
    source.metadata["body"] = "price=100 " * ((length - len(storage._canonical_json(source.to_dict()))) // 10 + 1)
    text = storage._canonical_json(source.to_dict())
    source.metadata["body"] = source.metadata["body"][:len(source.metadata["body"]) + length - len(text)]
    text = storage._canonical_json(source.to_dict())
    assert len(text) == length
    return source_id, storage.source_version_digest(source), text


def test_hosted_identity_floor_and_retained_snapshots(tmp_path):
    """#9517 counts and logical byte totals. No hosted reads, clocks or fixtures."""
    now = 1_800_000_000.
    queue = storage.DistillationJobQueue(tmp_path / "scale", now=lambda: now)
    populations = (
        # count, total source bytes, status, family, already pruned
        (164644, 0, "skipped", "market", True),
        (8000, 0, "done", "internal_note", True),
        (24000, 103541928, "skipped", "market", False),
        (2317, 14600000, "skipped", "internal_note", False),
        (975, 6192252, "done", "internal_note", False),
        (583, 1211002, "pending", "internal_note", False),
        (8, 16800, "retry_wait", "internal_note", False),
    )
    # Follow the other disk replays in this suite. CI crosses the real
    # 100 MB threshold at one fifth scale and checks a proportional ceiling.
    # The full replay uses the exact #9517 counts and logical byte totals.
    full = os.environ.get("PANTHEON_RUN_COMPACTION_BENCHMARK") == "1"
    if not full:
        populations = tuple((n // 5, round(total * (n // 5) / n), status, family, pruned)
                            for n, total, status, family, pruned in populations)
    sample = []
    market_codec = 0
    envelope_bytes = len(storage._canonical_json({
        storage._PACKED_MARKET: "", "source_type": "market", "metadata": {"tenant_id": "tenant-dev"},
    }))
    expected = set()
    i = 0
    with queue._connect() as conn:
        conn.execute("PRAGMA cache_size=-131072")
        conn.execute("BEGIN IMMEDIATE")
        for n, total, status, family, pruned in populations:
            for k in range(n):
                i += 1
                sid, digest, text = _scale_record(i, total // n + (k < total % n), family)
                job = storage._stable_job_id(sid, digest)
                event = f"source-normalized:{sid}:{digest}"
                ts = now - (15 if pruned else 7) * 86400 + k * (7 * 86400 / n)
                terminal = status in ("skipped", "done")
                reason = storage.MARKET_SOURCE_SKIP_REASON if family == "market" else "l2_irrelevant: outside topic"
                seed = f"seed-{job[-16:]}" if family == "market" or status == "done" else None
                if not pruned and family == "market":
                    market_codec += envelope_bytes + len(storage.base64.b64encode(storage.zlib.compress(text.encode(), 1)))
                conn.execute("INSERT INTO distillation_source_versions VALUES "
                             "(?,?,'source_record.normalized.v1',?,?)", (sid, digest, text, ts))
                conn.execute(
                    """INSERT INTO distillation_outbox
                       (job_id,event_id,source_id,source_digest,event_version,idempotency_key,status,
                        enqueued_at,processed_at,available_at,max_attempts,updated_at,tenant_id,
                        source_type,skip_reason,seed_id,pruned_at,attempts,lease_epoch)
                       VALUES (?,?,?,?,'source_record.normalized.v1',?,?,?,?,?,3,?,'tenant-dev',?,?,?,?,1,1)""",
                    (job, event, sid, digest, f"distill:{sid}:{digest}", status, ts, ts if terminal else None,
                     ts, ts, family, reason if status == "skipped" else None, seed, now-1 if pruned else None),
                )
                if terminal and not pruned:
                    conn.execute(
                        """INSERT INTO distillation_inbox
                           (job_id,event_id,payload_digest,status,attempts,result_ref,last_error,applied_at,updated_at)
                           VALUES (?,?,?,?,1,?,?,?,?)""",
                        (job, event, digest, "applied" if status == "done" else "skipped", seed,
                         reason if status == "skipped" else None, ts, ts),
                    )
                expected.add(storage.hashlib.sha256(f"{sid}|{digest}|{status}|{text}".encode()).digest())
                if k in (0, 1, n-1):
                    sample.append((sid, digest, text))
    print("market codec", market_codec, flush=True)
    assert 0.44 < market_codec / populations[2][1] < 0.47
    assert i == (200527 if full else 40103)
    before = _queue_footprint(queue)
    metrics = queue.metrics()
    observed = tuple(metrics[k] for k in ("skipped", "done", "pending", "retry_wait"))
    assert observed == ((190961, 8975, 583, 8) if full else (38191, 1795, 116, 1))

    def protected():
        with queue._connect() as c:
            return [tuple(r) for r in c.execute(
                "SELECT o.*,v.* FROM distillation_outbox o JOIN distillation_source_versions v "
                "USING(source_id,source_digest) WHERE status IN ('pending','retry_wait','done') ORDER BY job_id"
            )]

    original = protected()
    # Keep a peer open like the running writer to avoid implicit checkpoint
    # and WAL deletion on each last close.
    with queue._connect() as peer:
        for tick in range(400):
            if not queue._skip_pack_due(peer, now):
                break
            counts = queue.prune()
            assert counts.get("folded", 0) <= 500
        else:
            pytest.fail("bounded fold did not drain")
    queue.compact()
    after = _queue_footprint(queue)
    print("fold passes", tick)
    with queue._connect() as conn:
        print("blocks", tuple(conn.execute(
            "SELECT count(*),sum(n),sum(length(data)) FROM distillation_skip_blocks"
        ).fetchone()))
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        for sid, digest, status, text in conn.execute(
            "SELECT source_id,source_digest,status,payload_json FROM distillation_outbox "
            "JOIN distillation_source_versions USING(source_id,source_digest)"
        ):
            expected.remove(storage.hashlib.sha256(
                f"{sid}|{digest}|{status}|{storage._unpack_snapshot(text)}".encode()
            ).digest())
        # Every folded source must remain reachable, including when slots
        # collide. Check the directory in both directions after VACUUM.
        lookups = {tuple(r) for r in conn.execute("SELECT slot, block FROM distillation_skip_lookup")}
        print("lookup rows", len(lookups))
        if conn.execute("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')").fetchone()[0]:
            print("allocated bytes", dict(conn.execute(
                "SELECT name, sum(pgsize) FROM dbstat WHERE name GLOB 'distillation_skip_*' GROUP BY name"
            )))
        for block, n, data in conn.execute("SELECT id,n,data FROM distillation_skip_blocks"):
            rows = storage._decode_skips(data)
            assert len(rows) == n
            for slot in {storage._source_slot(row["source_id"]) for row in rows}:
                lookups.remove((slot, block))
            for row in rows:
                expected.remove(storage.hashlib.sha256(
                    f"{row['source_id']}|{row['source_digest']}|{row['status']}|{row['snapshot']}".encode()
                ).digest())
        assert not lookups
        assert not expected
    assert before["file_bytes"] > storage.QUEUE_CAP_BYTES
    assert after["file_bytes"] < (100_000_000 if full else 20_000_000)
    assert after["wal_bytes"] == 0
    assert queue.metrics() == metrics and queue.count() == i
    assert protected() == original
    for sid, digest, text in sample:
        job = queue.get(sid, digest)
        assert job and job.job_id == storage._stable_job_id(sid, digest)
        source = queue.source_for_job(job)
        if text == storage.PRUNED_PAYLOAD_JSON:
            assert source is None
        else:
            assert storage._canonical_json(source.to_dict()) == text


def test_skip_block_exact_identity_collision_reset_and_age(tmp_path, monkeypatch):
    # Force every source into the same directory slot. Both the full source
    # id and the version must still match, even after removing a block member.
    monkeypatch.setattr(storage, "_source_slot", lambda _: 7)
    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1)
    clock = [1_000_000.]
    queue = storage.DistillationJobQueue(tmp_path / "q", now=lambda: clock[0])
    sources = [storage.dataclasses.replace(_market_snapshot(), source_id=sid)
               for sid in ('行情"\n', "two", "three")]
    jobs = []
    for src in sources:
        job = queue.enqueue_source_record(src)
        claim = queue.claim_due(worker_id="test", limit=1)[0]
        queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON,
                           seed_id="seed-" + job.job_id, claim_token=claim.lease_token)
        jobs.append(queue.get(src.source_id))
    before = queue.external_text_closure_counts()
    clock[0] += 86400
    assert not queue.prune().get("folded")
    clock[0] += 1
    assert queue.prune()["folded"] == 3
    queue = storage.DistillationJobQueue(queue.path, now=lambda: clock[0])
    assert queue.external_text_closure_counts() == before
    assert queue.list_all() == sorted(jobs, key=lambda j: j.job_id)
    assert queue.get("foreign", jobs[0].source_digest) is None
    assert queue.get(sources[1].source_id, jobs[0].source_digest) is None
    for src, job in zip(sources, jobs):
        assert queue.enqueue_source_record(storage.dataclasses.replace(src, trace_id="later")) == job
        assert queue.source_for_job(job).to_dict() == src.to_dict()
    assert queue.count() == 3 and queue.claim_due(worker_id="later") == []
    reset = queue.reset_to_pending(sources[0].source_id)
    assert reset.idempotency_key == jobs[0].idempotency_key
    assert reset.status == "pending" and queue.metrics()["skipped"] == 2
    assert queue.external_text_closure_counts()["market"]["market_source"] == 2
    assert queue.source_for_job(reset).to_dict() == sources[0].to_dict()
    assert queue.get(sources[2].source_id) == jobs[2]
    clock[0] = 1_000_000. + 7 * 86400
    assert queue.prune()["payloads"] == 0
    clock[0] += 1
    for _ in range(2):
        result = queue.prune(batch=1)
        assert result["payloads"] == result["inbox"] == 1
    assert queue.source_for_job(jobs[1]) is None
    assert queue.enqueue_source_record(sources[1]) == jobs[1]
    assert queue.source_for_job(reset).to_dict() == sources[0].to_dict()
    assert queue.get(sources[1].source_id) == jobs[1]
    revised = storage.dataclasses.replace(sources[1], title="revised")
    next_job = queue.enqueue_source_record(revised)
    assert next_job.job_id != jobs[1].job_id and queue.version_count(revised.source_id) == 2
    assert queue.get(revised.source_id) == next_job


def test_skip_block_rollback_and_live_fences(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1)
    clock = [1_000_000.]
    queue = storage.DistillationJobQueue(tmp_path / "q", now=lambda: clock[0])
    src = _market_snapshot()
    old = queue.enqueue_source_record(src)
    queue.mark_skipped(old.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON)
    for name, reason in (("replay", "hypothesis_rejected: bad"),
                         ("registry", storage.MARKET_SOURCE_SKIP_REASON)):
        job = queue.enqueue_source_record(storage.dataclasses.replace(src, source_id=name))
        queue.mark_skipped(job.job_id, reason=reason, registry_id="r" if name == "registry" else None)
    live = queue.enqueue_source_record(_tenant_src("live", "t"))
    lease = queue.claim_due(worker_id="w", lease_seconds=300000, limit=1)[0]
    assert lease.job_id == live.job_id
    waiting = queue.enqueue_source_record(_tenant_src("waiting", "t"))
    before = queue.list_all()
    clock[0] += 2 * 86400
    with queue._connect() as c:
        c.execute("""CREATE TRIGGER abort_block BEFORE INSERT ON distillation_skip_blocks
                     BEGIN SELECT RAISE(ABORT, 'simulated block write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated"):
        queue.prune()
    assert queue.list_all() == before
    with queue._connect() as c:
        c.execute("DROP TRIGGER abort_block")
    assert queue.prune()["folded"] == 1
    queue.compact()
    assert queue.list_all() == before
    assert queue.get("waiting") == waiting
    queue.begin_job(lease, lease_seconds=60)
    queue.mark_done(lease.job_id, seed_id="s", claim_token=lease.lease_token)
    assert queue.get("live").status == "done"
    with queue._connect() as c:
        assert {r[0] for r in c.execute("SELECT source_id FROM distillation_outbox WHERE status='skipped'")} == {
            "registry", "replay",
        }
        c.execute("UPDATE distillation_skip_blocks SET data=x'0000'")
    with pytest.raises((storage.zlib.error, storage.DistillationError)):
        queue.enqueue_source_record(src)
    assert queue.count() == 5


def test_skip_block_backdated_admission_preserves_latest(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1)
    queue = storage.DistillationJobQueue(tmp_path / "q", now=lambda: 1_000_000.)
    src = _market_snapshot()
    job = queue.enqueue_source_record(src)
    queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON)
    assert queue.prune(now=1_100_000.)["folded"] == 1
    older = queue.enqueue_source_record(storage.dataclasses.replace(src, title="backdated"), enqueued_at=900000.)
    assert queue.get(src.source_id).job_id == job.job_id
    assert queue.claim_due(worker_id="w") == []
    assert queue.get(src.source_id, older.source_digest).skip_reason.endswith(job.job_id)
    assert queue.version_count(src.source_id) == 2


def test_skip_block_tied_versions_survive_rowid_reuse_and_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "COMPACT_AFTER_PRUNED_BYTES", 1)
    path = tmp_path / "tied"
    queue = storage.DistillationJobQueue(path, now=lambda: 1_000_000.)
    first = _market_snapshot()
    second = storage.dataclasses.replace(first, title="new observation")
    for src in (first, second):
        job = queue.enqueue_source_record(src)
        queue.mark_skipped(job.job_id, reason=storage.MARKET_SOURCE_SKIP_REASON)
        assert queue.prune(now=1_100_000.)["folded"] == 1
        queue.compact()
        queue = storage.DistillationJobQueue(path, now=lambda: 1_000_000.)
    assert queue.version_count(first.source_id) == 2
    assert queue.get(first.source_id).job_id == job.job_id
    assert queue.reset_to_pending(first.source_id).job_id == job.job_id
    assert queue.enqueue_source_record(first).status == "skipped"
    assert queue.count() == 2
