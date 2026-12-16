from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import io
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import types
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit
import uuid

import pytest

from scripts.disposable_container import label_args
from services.trade_journey import hosted_lifecycle_probe as probe
from services.trade_journey.lifecycle_projector import LifecycleProjector, _fingerprint
from services.trade_journey.materializer import JourneyMaterializer
from services.trade_journey.test_lifecycle_projector import lifecycle_rows


class FakeSource:
    def __init__(self, high: int, rows: list[dict]) -> None:
        self.high = high
        self.rows = rows
        self.calls = 0

    async def snapshot(self):
        self.calls += 1
        if self.calls == 1:
            return 0, []
        return self.high, self.rows


class BaselineSource:
    def __init__(self, high: int, rows: list[dict]) -> None:
        self.high = high
        self.rows = rows

    async def snapshot(self):
        return self.high, self.rows


class BrokenSource:
    async def snapshot(self):
        raise RuntimeError("postgresql://secret-host/secret-database")


class IncrementalSource:
    def __init__(self, baseline: int, high: int, rows: list[dict]) -> None:
        self.baseline = baseline
        self.high = high
        self.rows = rows
        self.high_watermark_calls = 0
        self.snapshot_after_baselines: list[int] = []
        self.snapshot_calls = 0

    async def high_watermark(self) -> int:
        self.high_watermark_calls += 1
        return self.baseline

    async def snapshot_after(self, baseline: int):
        self.snapshot_after_baselines.append(baseline)
        return self.high, self.rows

    async def snapshot(self):
        self.snapshot_calls += 1
        raise AssertionError("incremental source should not use full snapshot")


class ProjectionSnapshot:
    backend = "postgres"

    def __init__(self, root: Path) -> None:
        self.root = root
        self.candidates: list[dict] = []

    async def current_projection(self, candidate):
        self.candidates.append(dict(candidate))
        journeys, loops, _generation = probe._current_projection(self.root)
        return journeys, loops, f"postgres-revision-{loops['generation']}"


def test_asyncpg_telemetry_source_filters_watermark_and_snapshot(monkeypatch):
    calls: list[tuple] = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class Connection:
        def transaction(self, **kwargs):
            calls.append(("transaction", kwargs))
            return Transaction()

        async def fetchval(self, query: str, event_types: list[str]) -> int:
            calls.append(("fetchval", query, tuple(event_types)))
            return 106

        async def fetch(
            self,
            query: str,
            baseline: int,
            event_types: list[str],
            row_limit: int,
        ) -> list[dict]:
            calls.append(("fetch", query, baseline, tuple(event_types), row_limit))
            return []

        async def close(self) -> None:
            calls.append(("close",))

    async def connect(dsn: str) -> Connection:
        calls.append(("connect", dsn))
        return Connection()

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    source = probe.AsyncpgTelemetrySource("postgresql://unit", row_limit=17)

    assert asyncio.run(source.high_watermark()) == 106
    assert asyncio.run(source.snapshot_after(100)) == (106, [])

    fetchval = next(call for call in calls if call[0] == "fetchval")
    fetch = next(call for call in calls if call[0] == "fetch")
    assert "event_type = ANY" in fetchval[1]
    assert "event_type = ANY" in fetch[1]
    assert fetchval[2] == probe.QUERY_TYPES
    assert fetch[2] == 100
    assert fetch[3] == probe.QUERY_TYPES
    assert fetch[4] == 17


_SIGNAL_EVENT_TYPES = ("paper_order_simulated", "paper_fill_simulated", "order_rejection")
SIGNAL_PG_FIXTURE_IMAGE = "public.ecr.aws/docker/library/postgres:16-alpine"
SIGNAL_PG_FIXTURE_IMAGES = (
    SIGNAL_PG_FIXTURE_IMAGE,
    "mirror.gcr.io/library/postgres:16-alpine",
)
_SIGNAL_PG_PULL_RETRY_DELAYS = (3.0,)


def _is_transient_registry_rate_limit(detail: str) -> bool:
    lower = detail.lower()
    return any(token in lower for token in ("toomanyrequests", "rate exceeded", "too many requests"))


def _signal_pg_dsn():
    """Yield the opt-in owned loopback PostgreSQL DSN, else start a disposable container."""
    explicit = os.getenv("PROBE_TEST_POSTGRES_DSN") or os.getenv("PANTHEON_TEST_POSTGRES_DSN")
    if explicit:
        yield _validate_owned_loopback_pg_dsn(explicit.strip())
        return
    asyncpg = pytest.importorskip("asyncpg")
    if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode:
        pytest.skip("PostgreSQL is unavailable")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    name = f"pantheon-signal-qa-{uuid.uuid4().hex[:10]}"
    failures: list[str] = []
    container_started = False
    for image in SIGNAL_PG_FIXTURE_IMAGES:
        for delay in (*_SIGNAL_PG_PULL_RETRY_DELAYS, None):
            started = subprocess.run(
                ["docker", "run", "--rm", "-d", *label_args("pantheon-signal-qa"), "--name", name,
                 "-e", "POSTGRES_PASSWORD=postgres", "-p", f"127.0.0.1:{port}:5432", image],
                capture_output=True, text=True,
            )
            if started.returncode == 0:
                container_started = True
                break
            detail = (started.stderr or started.stdout or "").strip()
            failures.append(f"{image} (exit {started.returncode}): {detail or 'no stderr captured'}")
            if not _is_transient_registry_rate_limit(detail):
                raise RuntimeError(
                    f"Failed to start disposable PostgreSQL container ({image}) "
                    f"with exit code {started.returncode}: {detail or 'no stderr captured'}"
                )
            if delay is not None:
                time.sleep(delay)
        if container_started:
            break
    if not container_started:
        raise RuntimeError(
            f"Failed to start disposable PostgreSQL container after rate-limit retries: {'; '.join(failures)}"
        )
    dsn = f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres"

    async def ping():
        await (await asyncpg.connect(dsn, timeout=1)).close()

    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                asyncio.run(ping())
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.3)
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


@pytest.fixture(scope="module")
def signal_pg_dsn():
    """The file's opt-in owned loopback PostgreSQL, else a disposable container."""
    yield from _signal_pg_dsn()


def _signal_row(event_id, event_type="paper_order_simulated", signal_id=None, metadata=None, **extra):
    payload = {"event_id": event_id, "event_type": event_type, **extra}
    if signal_id is not None:
        payload["signal_id"] = signal_id
    if metadata is not None:
        payload["metadata"] = metadata
    return event_id, event_type, json.dumps(payload)


async def _insert_signal_rows(conn, rows):
    await conn.executemany(
        "INSERT INTO telemetry_events (event_id, event_type, created_at, payload) "
        "VALUES ($1, $2, now(), $3::jsonb)",
        rows,
    )


@pytest.fixture
def signal_db(signal_pg_dsn):
    """An isolated schema holding 2100 unrelated outcomes around the targets."""
    asyncpg = pytest.importorskip("asyncpg")
    schema = f"signal_{uuid.uuid4().hex}"
    dsn = f"{signal_pg_dsn}{'&' if '?' in signal_pg_dsn else '?'}search_path={schema}"

    def run(*statements):
        async def execute():
            conn = await asyncpg.connect(dsn)
            try:
                for statement in statements:
                    await statement(conn)
            finally:
                await conn.close()

        asyncio.run(execute())

    async def create(conn):
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(
            "CREATE TABLE telemetry_events (event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, "
            "created_at TIMESTAMPTZ NOT NULL, payload JSONB NOT NULL, ingested_seq BIGSERIAL, "
            "ingested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())"
        )
        unrelated = [_signal_row(f"noise-{n}", signal_id=f"other-{n}") for n in range(2100)]
        await _insert_signal_rows(conn, [
            _signal_row("early", "order_rejection", signal_id="sig-a"),
            *unrelated[:2050],
            _signal_row("boundary", metadata={"signal_id": "sig-b"}),
            _signal_row("late-duplicate", metadata={"signal_id": "sig-a", "noop_reason": "duplicate_signal_id"}),
            _signal_row("late-fill", "paper_fill_simulated", signal_id="sig-a", metadata={"signal_id": "sig-a"}),
            _signal_row("other-type", "order_submitted", signal_id="sig-a"),
            *unrelated[2050:],
        ])

    async def drop(conn):
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")

    run(create)
    try:
        yield dsn, run
    finally:
        run(drop)


def _signal_source(dsn, row_limit=2000):
    return probe.AsyncpgTelemetrySource(dsn, row_limit=row_limit, query_types=_SIGNAL_EVENT_TYPES)


def test_signal_snapshot_is_complete_past_the_first_batch(signal_db):
    dsn, _ = signal_db
    source = _signal_source(dsn)

    # The original defect: reading from zero stops at the first batch.
    high, first_batch = asyncio.run(source.snapshot())
    assert len(first_batch) == 2000 and max(r["ingested_seq"] for r in first_batch) < high
    assert {r["event_id"] for r in first_batch if not r["event_id"].startswith("noise")} == {"early"}

    rows = asyncio.run(source.snapshot_signals(["sig-b", "sig-a", "sig-a", "sig-absent"]))
    assert [r["event_id"] for r in rows] == ["late-fill", "late-duplicate", "boundary", "early"]
    assert rows[-1]["event_type"] == "order_rejection"
    assert asyncio.run(source.snapshot_signals(["sig-absent"])) == []


def test_signal_snapshot_fails_closed_on_overflow(signal_db, monkeypatch):
    dsn, _ = signal_db
    with pytest.raises(probe.ProbeError) as error:
        asyncio.run(_signal_source(dsn, row_limit=3).snapshot_signals(["sig-a", "sig-b"]))
    assert error.value.code == "source_signal_result_overflow"
    assert len(asyncio.run(_signal_source(dsn, row_limit=4).snapshot_signals(["sig-a", "sig-b"]))) == 4
    monkeypatch.setattr(probe, "MAX_SIGNAL_PAYLOAD_BYTES", 10)
    with pytest.raises(probe.ProbeError) as error:
        asyncio.run(_signal_source(dsn).snapshot_signals(["sig-a"]))
    assert error.value.code == "source_signal_result_overflow"


@pytest.mark.parametrize("payload,code", [
    ({"event_id": "bad", "signal_id": "sig-a", "metadata": {"signal_id": "sig-z"}}, "source_identity_conflict"),
    ({"event_id": "not-bad", "signal_id": "sig-a"}, "source_identity_conflict"),
    ({"event_id": "bad", "event_type": "order_rejection", "signal_id": "sig-a"}, "source_identity_conflict"),
    ("not-an-object", "source_decode_error"),
])
def test_signal_snapshot_fails_closed_on_bad_rows(signal_db, payload, code):
    dsn, run = signal_db
    if isinstance(payload, dict):
        payload = {"event_type": "paper_order_simulated", **payload}
    run(lambda conn: _insert_signal_rows(conn, [("bad", "paper_order_simulated", json.dumps(payload))]))
    with pytest.raises(probe.ProbeError) as error:
        asyncio.run(_signal_source(dsn).snapshot_signals(["sig-a"]))
    assert error.value.code == code


def test_signal_snapshot_reads_one_readonly_snapshot(signal_db, monkeypatch):
    """A commit while the statement runs is invisible to its count and rows.

    The patched join condition waits on an advisory lock after the statistics
    were computed, so the writer commits between filtering and returning rows.
    """
    import asyncpg

    dsn, _ = signal_db
    lock_key = uuid.uuid4().int % 2**62
    join = "ON stats.row_count <= $4"
    assert probe._SIGNAL_SNAPSHOT_SQL.count(join) == 1
    monkeypatch.setattr(probe, "_SIGNAL_SNAPSHOT_SQL", probe._SIGNAL_SNAPSHOT_SQL.replace(
        join, f"ON pg_advisory_xact_lock_shared({lock_key}) IS NOT NULL AND stats.row_count <= $4"
    ))
    fetch = asyncpg.Connection.fetch
    seen: list[tuple[str, str]] = []

    async def recording_fetch(self, query, *args, **kwargs):
        seen.append((
            await self.fetchval("SHOW transaction_isolation"),
            await self.fetchval("SHOW transaction_read_only"),
        ))
        return await fetch(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetch", recording_fetch)

    async def read_across_a_commit():
        writer = await asyncpg.connect(dsn)
        try:
            await writer.execute("SELECT pg_advisory_lock($1)", lock_key)
            reader = asyncio.create_task(_signal_source(dsn).snapshot_signals(["sig-a"]))
            deadline = time.monotonic() + 10
            while not await writer.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted)"
            ):
                assert not reader.done()
                if time.monotonic() > deadline:
                    pytest.fail("the reader never reached the advisory lock")
                await asyncio.sleep(0.02)
            await _insert_signal_rows(writer, [_signal_row("concurrent", signal_id="sig-a")])
            await writer.execute("SELECT pg_advisory_unlock($1)", lock_key)
            return await reader
        finally:
            await writer.close()

    rows = asyncio.run(read_across_a_commit())
    assert seen == [("repeatable read", "on")]
    assert [r["event_id"] for r in rows] == ["late-fill", "late-duplicate", "early"]
    monkeypatch.undo()
    assert len(asyncio.run(_signal_source(dsn).snapshot_signals(["sig-a"]))) == 4


def test_signal_snapshot_scope_and_timeout_limits(monkeypatch):
    async def connect(dsn):
        await asyncio.sleep(5)

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    source = _signal_source("postgresql://unit")
    assert asyncio.run(source.snapshot_signals([])) == []
    for scope, code in (
        ("sig-a", "source_signal_scope_invalid"),
        ([""], "source_signal_scope_invalid"),
        ([None], "source_signal_scope_invalid"),
        ([f"s{n}" for n in range(probe.MAX_SIGNAL_IDS + 1)], "source_signal_scope_overflow"),
    ):
        with pytest.raises(probe.ProbeError) as error:
            asyncio.run(source.snapshot_signals(scope))
        assert error.value.code == code
    monkeypatch.setattr(probe, "SIGNAL_QUERY_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(probe.ProbeError) as error:
        asyncio.run(source.snapshot_signals(["sig-a"]))
    assert error.value.code == "source_query_error"


from services.source_ingestion.requirement_state import (
    LatestMarketSnapshot,
    MarketSnapshotPoint,
    _checksum,
)

DEFAULT_TEST_CASE_KEY = "dev-paper-release-37647100516-1"
_CANONICAL_P1 = MarketSnapshotPoint(
    event_time="2026-07-14T00:00:00Z",
    close=49000.0,
    source_id="src-binance",
    connector_id="conn-binance-spot",
    content_ref="sha256:abcd",
    ingest_run_id="run-001",
)
_CANONICAL_P2 = MarketSnapshotPoint(
    event_time="2026-07-15T00:00:00Z",
    close=50000.0,
    source_id="src-binance",
    connector_id="conn-binance-spot",
    content_ref="sha256:abcd",
    ingest_run_id="run-001",
)
_CANONICAL_SNAPSHOT = LatestMarketSnapshot(
    symbol="BTC-USDT",
    points=(_CANONICAL_P1, _CANONICAL_P2),
    observed_at="2026-07-15T00:00:01Z",
)
DEFAULT_TEST_SNAPSHOT = _CANONICAL_SNAPSHOT.to_dict()
DEFAULT_TEST_SNAPSHOT["source_ref"] = f"source-ingest://snapshots/{_CANONICAL_SNAPSHOT.snapshot_id}"
DEFAULT_TEST_SNAPSHOT["checksum"] = _checksum(_CANONICAL_SNAPSHOT.to_dict())
DEFAULT_TEST_SNAPSHOT["data_checksum"] = DEFAULT_TEST_SNAPSHOT["checksum"]
DEFAULT_TEST_CASE = {
    "tenant_id": "tenant-a",
    "persona_id": "persona-paper-001",
    "idempotency_key": DEFAULT_TEST_CASE_KEY,
    "runtime_binding_id": "10000000-0000-0000-0000-000000000001",
    "runtime_id": "runtime-paper-001",
    "capital_pool_id": "pool-paper-001",
    "deployment_plan_id": "plan-paper-001",
    "persona_capital_binding_id": "pcb-paper-001",
    "artifact_id": "artifact-paper-001",
    "artifact_version": "1.2.3",
    "artifact_checksum": "sha256-approved-test-checksum",
    "artifact_state": "approved",
    "state": "succeeded",
    "source_snapshot": DEFAULT_TEST_SNAPSHOT,
}


class InMemoryCaseSource:
    def __init__(self, cases: Mapping[str, Any], snapshots: Mapping[str, Any] | None = None):
        self._cases = dict(cases)
        self._snapshots = dict(snapshots or {})

    async def get_case(self, case_key: str) -> dict[str, Any] | None:
        return self._cases.get(case_key)

    async def get_source_snapshot(
        self, snapshot_id: str, tenant_id: str, symbol: str | None = None
    ) -> dict[str, Any] | None:
        return self._snapshots.get(snapshot_id)

    async def verify_source_lineage(self, lineage: Mapping[str, Any], tenant_id: str) -> None:
        pass

    def __getitem__(self, key: str) -> Any:
        return self._cases[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._cases.get(key, default)


DEFAULT_CASE_SOURCE = InMemoryCaseSource(
    {DEFAULT_TEST_CASE_KEY: DEFAULT_TEST_CASE},
    {DEFAULT_TEST_SNAPSHOT["snapshot_id"]: DEFAULT_TEST_SNAPSHOT},
)


def _natural_lifecycle_rows() -> list[dict]:
    by_type = {row["event_type"]: row for row in lifecycle_rows()}
    event_types = [*probe.REQUIRED_EVENT_TYPES, "reconciliation_completed"]
    selected = [json.loads(json.dumps(by_type[event_type])) for event_type in event_types]
    signal_event_id = selected[0]["event_id"]
    fill_event_id = selected[5]["event_id"]
    evaluation_id = "evaluation-paper-001"
    event_ids = [
        signal_event_id,
        str(
            uuid.uuid5(
                probe.PAPER_LIFECYCLE_UUID_NAMESPACE,
                f"{signal_event_id}:trade_decision",
            )
        ),
        str(
            uuid.uuid5(
                probe.PAPER_LIFECYCLE_UUID_NAMESPACE,
                f"{fill_event_id}:risk_evaluation",
            )
        ),
        str(
            uuid.uuid5(
                probe.PAPER_LIFECYCLE_UUID_NAMESPACE,
                f"{fill_event_id}:order_submitted",
            )
        ),
        str(
            uuid.uuid5(
                probe.PAPER_LIFECYCLE_UUID_NAMESPACE,
                f"{fill_event_id}:order_accepted",
            )
        ),
        fill_event_id,
        str(
            uuid.uuid5(
                probe.PAPER_LIFECYCLE_UUID_NAMESPACE,
                f"{fill_event_id}:position_snapshot",
            )
        ),
        str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"pantheon:scheduled-reconciliation:{evaluation_id}",
            )
        ),
    ]
    causal_parent = "signal:signal-paper-001"
    for ingested_seq, (row, event_id) in enumerate(zip(selected, event_ids), start=1):
        event = row["payload"]
        event_type = event["event_type"]
        producer = (
            "reconciliation-drift.scheduled"
            if event_type == "reconciliation_completed"
            else "execution.paper_runtime"
        )
        row["event_id"] = event_id
        event["event_id"] = event_id
        event["sequence_no"] = ingested_seq
        event["causal_parent_id"] = causal_parent
        event["source_mode"] = "live"
        event["aggregate_type"] = "trade_journey"
        event["aggregate_id"] = "tj-paper-001"
        event["metadata"]["sequence_no"] = ingested_seq
        event["metadata"]["causal_parent_id"] = causal_parent
        event["metadata"]["source_mode"] = "live"
        if event_type == "signal_generation":
            event["source_worker"] = probe.NATURAL_PRODUCER
            event["artifact_interpreter"] = probe.NATURAL_INTERPRETER
            event["artifact_id"] = DEFAULT_TEST_CASE["artifact_id"]
            event["artifact_version"] = DEFAULT_TEST_CASE["artifact_version"]
            event["artifact_checksum"] = DEFAULT_TEST_CASE["artifact_checksum"]
            event["binding_id"] = DEFAULT_TEST_CASE["runtime_binding_id"]
            event["runtime_id"] = DEFAULT_TEST_CASE["runtime_id"]
            event["capital_pool_id"] = DEFAULT_TEST_CASE["capital_pool_id"]
            event["plan_id"] = DEFAULT_TEST_CASE["deployment_plan_id"]
            event["persona_capital_binding_id"] = DEFAULT_TEST_CASE["persona_capital_binding_id"]
            event["raw_symbol"] = "BTC-USDT"
            event["market_input_ref"] = DEFAULT_TEST_SNAPSHOT["source_ref"]
            event["market_input_snapshot_id"] = DEFAULT_TEST_SNAPSHOT["snapshot_id"]
            event["market_input_observed_at"] = DEFAULT_TEST_SNAPSHOT["observed_at"]
            event["market_input_event_time"] = DEFAULT_TEST_SNAPSHOT["event_time"]
            event["market_input_lineage"] = DEFAULT_TEST_SNAPSHOT["lineage"]
            event["market_input_checksum"] = DEFAULT_TEST_SNAPSHOT["checksum"]
            event["is_real_capital"] = False
            event["is_real_order"] = False
        if event_type == "reconciliation_completed":
            event["metadata"]["reconciliation_evaluation_id"] = evaluation_id
        event["correlation_envelope"].update(
            {
                "event_id": event_id,
                "causation_event_id": causal_parent,
                "producer": producer,
                "producer_revision": 1,
                "event_time": event["created_at"],
                "received_at": event["created_at"],
            }
        )
        row["ingested_seq"] = ingested_seq
        causal_parent = event_id
    for index, row in enumerate(selected):
        event = row["payload"]
        if event["event_type"] == "reconciliation_completed":
            metadata_envelope = event["correlation_envelope"]
        elif index == 0:
            metadata_envelope = {"event_id": "signal:signal-paper-001"}
        else:
            metadata_envelope = selected[index - 1]["payload"]["correlation_envelope"]
        event["metadata"]["correlation_envelope"] = json.loads(
            json.dumps(metadata_envelope)
        )
    return selected


def _publish(
    tmp_path: Path,
    *,
    sha: str = "deployed-sha",
    mode: str = "live",
    rows: list[dict] | None = None,
    source_high_watermark: int | None = None,
    generation: int = 1,
) -> tuple[Path, list[dict]]:
    root = tmp_path / "projection"
    generations_dir = root / "generations"
    gen_dir = generations_dir / f"gen-{generation:06d}"
    gen_dir.mkdir(parents=True, exist_ok=True)
    if rows is None:
        rows = _natural_lifecycle_rows()

    hw = source_high_watermark if source_high_watermark is not None else (len(rows) if rows else 0)
    last_seq = rows[-1].get("ingested_seq", hw) if rows else hw
    last_event_id = rows[-1].get("event_id", "event-001") if rows else "event-001"
    last_ts = rows[-1].get("ingested_at") or (rows[-1].get("payload", {}).get("created_at")) or "2026-08-22T00:00:00Z"

    ctrl_dict = {
        "controller_id": "canonical-lifecycle-projector",
        "status": "ready",
        "deployment_sha": sha,
        "mode": mode,
        "accepted_live": mode == "live",
        "truth_level": "canonical_live" if mode == "live" else "not_accepted_live",
        "checkpoint": hw,
        "source_high_watermark": hw,
        "backlog": 0,
        "last_processed_ingested_seq": last_seq,
        "last_processed_event_id": last_event_id,
        "last_processed_timestamp": last_ts,
        "quarantine_count": 0,
        "generation": generation,
    }

    events_list = []
    for row in rows:
        evt = LifecycleProjector._source_event(row)
        identity = LifecycleProjector._identity(evt)
        seq = int(row.get("ingested_seq") or 0)
        event_type = str(evt.get("event_type") or "")
        stage_name = probe.EXPECTED_STAGES.get(event_type, "research_rationale")
        events_list.append({
            **identity,
            "canonical_event_id": str(evt.get("event_id") or ""),
            "stage": stage_name,
            "stage_status": "completed",
            "source_mode": mode,
            "accepted_live": mode == "live",
            "source_offset": seq,
        })

    candidate_identity = (
        LifecycleProjector._identity(LifecycleProjector._source_event(rows[0]))
        if rows
        else {}
    )
    loop_run_id = candidate_identity.get("loop_run_id") or "loop-paper-001"

    journeys = {
        "schema_version": probe.JOURNEY_STORE_SCHEMA,
        "generation": generation,
        "controller": ctrl_dict,
        "events": events_list,
    }
    loops = {
        "schema_version": probe.LOOP_STORE_SCHEMA,
        "generation": generation,
        "controller": ctrl_dict,
        "records": {
            loop_run_id: {
                **candidate_identity,
                "status": "completed",
                "accepted_live": mode == "live",
                "projection_mode": mode,
                "projection_revision": generation,
            }
        },
    }
    manifest = {
        "schema_version": "pantheon.lifecycle-projection-bundle.v1",
        "generation": generation,
        "journey_sha256": _fingerprint(journeys),
        "loop_runs_sha256": _fingerprint(loops),
    }

    (gen_dir / "trade_journey_events.json").write_text(json.dumps(journeys), encoding="utf-8")
    (gen_dir / "loop_runs.json").write_text(json.dumps(loops), encoding="utf-8")
    (gen_dir / "controller_state.json").write_text(json.dumps(ctrl_dict), encoding="utf-8")
    (gen_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    current_symlink = root / "current"
    if current_symlink.exists() or current_symlink.is_symlink():
        current_symlink.unlink()
    os.symlink(gen_dir, current_symlink)
    return root, rows


class FakeClock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def monotonic(self) -> float:
        return self.elapsed

    async def sleep(self, delay: float) -> None:
        self.elapsed += delay


async def _execute_on_fake_clock(
    *,
    clock: FakeClock | None = None,
    sleeper: Callable[[float], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> tuple[int, dict]:
    # Give every invocation its own deadline, including direct calls below.
    clock = clock if clock is not None else FakeClock()

    async def advance(delay: float) -> None:
        if sleeper is not None:
            await sleeper(delay)
        await clock.sleep(delay)

    return await probe.execute(
        **kwargs,
        monotonic=clock.monotonic,
        sleeper=advance,
    )


def _execute(
    tmp_path: Path,
    *,
    root: Path,
    rows: list[dict],
    expected_sha: str = "deployed-sha",
    mode: str = "natural",
    case_key: str | None = DEFAULT_TEST_CASE_KEY,
    case_source: Any | None = DEFAULT_CASE_SOURCE,
    clock: FakeClock | None = None,
) -> tuple[int, dict]:
    return asyncio.run(
        _execute_on_fake_clock(
            clock=clock,
            source=FakeSource(len(rows), rows),
            projection_root=root,
            case_source=case_source,
            expected_sha=expected_sha,
            output=tmp_path / "evidence.json",
            timeout_seconds=0.1,
            poll_seconds=0.001,
            mode=mode,
            case_key=case_key,
        )
    )


def test_probe_correlates_committed_events_to_live_journey_and_loop(tmp_path):
    root, rows = _publish(tmp_path)

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert artifact["proof"]["source"]["baseline_high_watermark"] == 0
    assert artifact["proof"]["source"]["source_high_watermark"] == 8
    assert [event["event_type"] for event in artifact["proof"]["events"]] == [
        "signal_generation",
        "trade_decision",
        "risk_evaluation",
        "order_submitted",
        "order_accepted",
        "paper_fill_simulated",
        "position_snapshot",
        "reconciliation_completed",
    ]
    assert artifact["proof"]["projection"] == {
        **artifact["proof"]["projection"],
        "accepted_live": True,
        "truth_level": "canonical_live",
        "status": "ready",
        "deployment_sha": "deployed-sha",
        "loop_status": "completed",
    }
    raw = (tmp_path / "evidence.json").read_text(encoding="utf-8")
    assert json.loads(raw) == artifact
    assert "postgresql://" not in raw
    assert artifact["redaction"] == {"dsn_included": False, "payloads_included": False}


def test_probe_correlates_from_relational_projection_snapshot(tmp_path):
    root, rows = _publish(tmp_path)
    projection = ProjectionSnapshot(root)

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=BaselineSource(len(rows), rows),
            projection_root=None,
            projection_source=projection,
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=tmp_path / "relational-evidence.json",
            timeout_seconds=0.1,
            poll_seconds=0.001,
            baseline_high_watermark=0,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert code == 0
    assert artifact["proof"]["projection"]["backend"] == "postgres"
    assert artifact["proof"]["projection"]["generation_name"] == (
        "postgres-revision-1"
    )
    assert len(projection.candidates) == 1


def test_relational_projection_source_reads_one_repeatable_snapshot(
    tmp_path,
    monkeypatch,
):
    root, rows = _publish(tmp_path)
    candidate = probe._complete_candidates(rows)[0]
    journeys, loops, _generation = probe._current_projection(root)
    loop = loops["records"][candidate["identity"]["loop_run_id"]]
    transactions: list[dict] = []
    queries: list[str] = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class Connection:
        def transaction(self, **kwargs):
            transactions.append(kwargs)
            return Transaction()

        async def fetchrow(self, query, *params):
            queries.append(query)
            if ".controller " in query:
                return {
                    "controller_id": "canonical-lifecycle-projector",
                    "checkpoint_seq": 8,
                    "source_high_watermark": 8,
                    "backlog_count": 0,
                    "projection_revision": 1,
                    "deployment_sha": "deployed-sha",
                    "mode": "live",
                    "status": "ready",
                    "accepted_live": True,
                    "last_poll_at": "2026-08-21T00:00:00Z",
                    "last_error_message": "",
                    "unresolved_quarantine_count": 0,
                }
            if ".journeys " in query:
                return {
                    "current_identity_summary": {},
                    "projection_revision": 1,
                }
            if ".loop_runs " in query:
                return {
                    "tenant_id": candidate["identity"]["tenant_id"],
                    "environment": candidate["identity"]["environment"],
                    "loop_run_id": candidate["identity"]["loop_run_id"],
                    "journey_id": candidate["identity"]["journey_id"],
                    "status": loop["status"],
                    "lifecycle_summary": loop,
                    "freshness_lineage": {
                        "mode": "live",
                        "accepted_live": True,
                    },
                    "contract_payload": loop,
                    "projection_revision": 1,
                }
            raise AssertionError(query)

        async def fetch(self, query, *params):
            queries.append(query)
            return [
                {
                    "source_event_id": event["canonical_event_id"],
                    "stage_name": event["stage"],
                    "stage_status": event["stage_status"],
                    "source_ingested_seq": event["source_offset"],
                    "contract_fields": event,
                }
                for event in journeys["events"]
            ]

        async def close(self):
            return None

    async def connect(dsn):
        assert dsn == "postgresql://redacted"
        return Connection()

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    source = probe.AsyncpgRelationalProjectionSource("postgresql://redacted")

    relational_journeys, relational_loops, generation = asyncio.run(
        source.current_projection(candidate)
    )

    assert transactions == [{"isolation": "repeatable_read", "readonly": True}]
    assert len(queries) == 4
    assert relational_journeys["journey_present"] is True
    assert relational_loops["controller"]["accepted_live"] is True
    assert generation == "postgres-revision-1"


def test_probe_retries_projection_integrity_until_bundle_is_valid(tmp_path):
    root, rows = _publish(tmp_path)
    generation = (root / "current").resolve(strict=True)
    manifest_path = generation / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["journey_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    repairs = 0

    async def repair_manifest(_delay: float) -> None:
        nonlocal repairs
        if repairs == 0:
            journeys = json.loads(
                (generation / "trade_journey_events.json").read_text(encoding="utf-8")
            )
            loops = json.loads((generation / "loop_runs.json").read_text(encoding="utf-8"))
            manifest["journey_sha256"] = _fingerprint(journeys)
            manifest["loop_runs_sha256"] = _fingerprint(loops)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        repairs += 1

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=BaselineSource(len(rows), rows),
            projection_root=root,
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=tmp_path / "retry-integrity.json",
            timeout_seconds=1,
            poll_seconds=0.001,
            baseline_high_watermark=0,
            sleeper=repair_manifest,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert repairs == 1


def test_probe_reads_only_rows_after_baseline_for_incremental_source(tmp_path):
    shifted_rows = _natural_lifecycle_rows()
    for row in shifted_rows:
        row["ingested_seq"] += 100
    root, _ = _publish(tmp_path, rows=shifted_rows, source_high_watermark=108)
    source = IncrementalSource(baseline=100, high=108, rows=shifted_rows)

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=source,
            projection_root=root,
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=tmp_path / "incremental.json",
            timeout_seconds=0.1,
            poll_seconds=0.001,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert source.high_watermark_calls == 1
    assert source.snapshot_after_baselines == [100]
    assert source.snapshot_calls == 0
    assert artifact["proof"]["source"]["baseline_high_watermark"] == 100
    assert artifact["proof"]["source"]["source_high_watermark"] == 108


def test_probe_uses_explicit_baseline_without_initial_high_watermark(tmp_path):
    shifted_rows = _natural_lifecycle_rows()
    for row in shifted_rows:
        row["ingested_seq"] += 200
    root, _ = _publish(tmp_path, rows=shifted_rows, source_high_watermark=208)
    source = IncrementalSource(baseline=999, high=208, rows=shifted_rows)

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=source,
            projection_root=root,
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=tmp_path / "explicit-baseline.json",
            timeout_seconds=0.1,
            poll_seconds=0.001,
            baseline_high_watermark=200,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert source.high_watermark_calls == 0
    assert source.snapshot_after_baselines == [200]
    assert source.snapshot_calls == 0
    assert artifact["proof"]["source"]["baseline_high_watermark"] == 200
    assert artifact["proof"]["source"]["source_high_watermark"] == 208


def test_main_prints_high_watermark_without_projection_root_or_output(monkeypatch, capsys):
    class Source:
        async def high_watermark(self):
            return 42

    monkeypatch.setenv("TELEMETRY_DB_DSN", "postgresql://secret-host/secret-database")
    monkeypatch.delenv("LIFECYCLE_PROJECTION_ROOT", raising=False)
    monkeypatch.setattr(probe, "AsyncpgTelemetrySource", lambda _dsn: Source())

    code = probe.main(["--expected-sha", "deployed-sha", "--print-high-watermark"])

    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == "42\n"
    assert captured.err == ""


def test_probe_times_out_without_a_complete_natural_aggregate(tmp_path):
    output = tmp_path / "timeout.json"

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=FakeSource(12, []),
            projection_root=tmp_path / "missing",
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=output,
            timeout_seconds=0,
            poll_seconds=0.01,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert code == 1
    assert artifact["failure"]["code"] == "no_complete_paper_aggregate"
    assert json.loads(output.read_text(encoding="utf-8")) == artifact


def test_probe_deadline_expires_when_fake_sleep_advances_past_timeout(tmp_path):
    root, rows = _publish(tmp_path)
    source = FakeSource(len(rows), rows)
    clock = FakeClock()

    async def oversleep(_delay: float) -> None:
        await clock.sleep(0.2)

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            clock=clock,
            sleeper=oversleep,
            source=source,
            projection_root=root,
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=tmp_path / "deadline.json",
            timeout_seconds=0.1,
            poll_seconds=0.001,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert clock.monotonic() > 0.1
    assert source.calls == 1  # The deadline prevents the next snapshot read.
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"] == {
        "code": "no_complete_paper_aggregate",
        "message": "no complete committed paper lifecycle aggregate matched",
        "timed_out": True,
    }
    assert json.loads((tmp_path / "deadline.json").read_text()) == artifact


def test_probe_rejects_deployment_sha_mismatch(tmp_path):
    root, rows = _publish(tmp_path, sha="other-sha")

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"] == {
        "code": "deployment_sha_mismatch",
        "message": "projector deployment SHA does not match expected SHA",
        "timed_out": True,
    }


@pytest.mark.parametrize("mode", ["backfill", "replay"])
def test_probe_rejects_manual_projection_truth(tmp_path, mode):
    root, rows = _publish(tmp_path, mode=mode)

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "controller_not_canonical_live"


def test_probe_rejects_degraded_controller(tmp_path):
    root, rows = _publish(tmp_path)
    ctrl_path = (root / "current" / "controller_state.json").resolve()
    ctrl = json.loads(ctrl_path.read_text(encoding="utf-8"))
    ctrl["status"] = "degraded"
    ctrl["error"] = "secret-postgres-dsn-would-not-be-exported"
    ctrl_path.write_text(json.dumps(ctrl), encoding="utf-8")

    journeys_path = (root / "current" / "trade_journey_events.json").resolve()
    journeys = json.loads(journeys_path.read_text(encoding="utf-8"))
    journeys["controller"] = ctrl
    journeys_path.write_text(json.dumps(journeys), encoding="utf-8")

    loops_path = (root / "current" / "loop_runs.json").resolve()
    loops = json.loads(loops_path.read_text(encoding="utf-8"))
    loops["controller"] = ctrl
    loops_path.write_text(json.dumps(loops), encoding="utf-8")

    manifest_path = (root / "current" / "manifest.json").resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["journey_sha256"] = _fingerprint(journeys)
    manifest["loop_runs_sha256"] = _fingerprint(loops)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "controller_not_canonical_live"
    assert "secret" not in json.dumps(artifact)


def test_probe_rejects_tampered_projection_manifest(tmp_path):
    root, rows = _publish(tmp_path)
    manifest_path = (root / "current" / "manifest.json").resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["journey_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "projection_integrity_mismatch"


def test_probe_rejects_old_lifecycle_inherited_by_expected_deployment(tmp_path):
    root, rows = _publish(tmp_path, sha="old-sha")
    unrelated = json.loads(json.dumps(lifecycle_rows()[2]))
    unrelated["ingested_seq"] = 9
    _publish(tmp_path, sha="new-sha", rows=[unrelated], source_high_watermark=9, generation=2)

    output = tmp_path / "old-lifecycle.json"
    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=BaselineSource(9, rows),
            projection_root=root,
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="new-sha",
            output=output,
            timeout_seconds=0,
            poll_seconds=0.001,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    assert code == 1
    assert artifact["failure"]["code"] == "no_complete_paper_aggregate"


def test_probe_rejects_out_of_sequence_lifecycle(tmp_path):
    root, rows = _publish(tmp_path)
    rows[1]["payload"]["metadata"]["sequence_no"] = 9

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "no_complete_paper_aggregate"


@pytest.mark.parametrize("mutation", ["producer", "sequence", "causal_parent"])
def test_probe_rejects_noncanonical_lifecycle_provenance(tmp_path, mutation):
    root, rows = _publish(tmp_path)
    target = rows[2]["payload"]
    if mutation == "producer":
        target["correlation_envelope"]["producer"] = "manufactured.fixture"
    elif mutation == "sequence":
        target["sequence_no"] = 30
        target["metadata"]["sequence_no"] = 30
    else:
        target["causal_parent_id"] = "not-the-previous-event"
        target["metadata"]["causal_parent_id"] = "not-the-previous-event"
        target["correlation_envelope"]["causation_event_id"] = "not-the-previous-event"

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "no_complete_paper_aggregate"


def test_source_failure_writes_only_redacted_evidence(tmp_path):
    output = tmp_path / "failure.json"

    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=BrokenSource(),
            projection_root=tmp_path / "missing",
            case_source=DEFAULT_CASE_SOURCE,
            expected_sha="deployed-sha",
            output=output,
            timeout_seconds=1,
            poll_seconds=0.001,
            case_key=DEFAULT_TEST_CASE_KEY,
        )
    )

    raw = output.read_text(encoding="utf-8")
    assert code == 1
    assert artifact["failure"]["code"] == "unexpected_probe_error"
    assert "secret" not in raw


def _counterexample_rows() -> list[dict]:
    rows = _natural_lifecycle_rows()
    sig = rows[0]["payload"]
    sig["source_worker"] = "loop-prod-tel-002-hosted-stimulus"
    sig["artifact_interpreter"] = None
    sig["artifact_checksum"] = None
    sig["market_input_ref"] = None
    sig["raw_symbol"] = None
    sig["metadata"].pop("source_worker", None)
    sig["metadata"].pop("artifact_interpreter", None)
    sig["metadata"].pop("artifact_checksum", None)
    sig["metadata"].pop("market_input_ref", None)
    sig["metadata"].pop("raw_symbol", None)
    return rows


def _reconciliation_failed_rows() -> list[dict]:
    rows = _natural_lifecycle_rows()
    event = rows[-1]["payload"]
    rows[-1]["event_type"] = event["event_type"] = "reconciliation_failed"
    event["metadata"]["reconciliation_status"] = "critical"
    return rows


def test_natural_mode_rejects_journey_ending_in_reconciliation_failed(tmp_path):
    root, rows = _publish(tmp_path, rows=_reconciliation_failed_rows())
    code, artifact = _execute(tmp_path, root=root, rows=rows, mode="natural")
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "reconciliation_failed"
    assert "reconciliation_failed" in artifact["failure"]["message"]
    assert "reconciliation_status=critical" in artifact["failure"]["message"]


def test_natural_mode_accepts_journey_ending_in_reconciliation_completed(tmp_path):
    rows = _natural_lifecycle_rows()
    rows[-1]["payload"]["metadata"]["reconciliation_status"] = "ok"
    root, rows = _publish(tmp_path, rows=rows)
    code, artifact = _execute(tmp_path, root=root, rows=rows, mode="natural")
    assert code == 0
    assert artifact["proof"]["events"][-1]["event_type"] == "reconciliation_completed"


def test_natural_reconciliation_completed_survives_real_stall_before_projection(
    tmp_path, monkeypatch
):
    rows = _natural_lifecycle_rows()
    rows[-1]["payload"]["metadata"]["reconciliation_status"] = "ok"
    root, rows = _publish(tmp_path, rows=rows)
    clock = FakeClock()
    snapshot = FakeSource.snapshot
    projection_read = probe._current_projection
    reads: list[str] = []

    async def stalled_snapshot(source):
        if source.calls == 0:
            # Stall the baseline read before polling can reach the projection.
            # The real probe deadline used to expire here on a busy runner.
            before = clock.monotonic()
            time.sleep(0.5)
            assert clock.monotonic() == before
            reads.append("stalled_baseline")
        return await snapshot(source)

    def tracked_projection_read(projection_root):
        reads.append("projection")
        return projection_read(projection_root)

    monkeypatch.setattr(FakeSource, "snapshot", stalled_snapshot)
    monkeypatch.setattr(probe, "_current_projection", tracked_projection_read)
    code, artifact = _execute(
        tmp_path, root=root, rows=rows, mode="natural", clock=clock
    )

    assert reads == ["stalled_baseline", "projection"]
    assert clock.monotonic() == 0.05
    assert code == 0
    assert artifact["outcome"] == "passed"
    assert artifact["proof"]["events"][-1]["event_type"] == "reconciliation_completed"


def test_counterexample_rejected_in_natural_mode(tmp_path):
    root, rows = _publish(tmp_path, rows=_counterexample_rows())
    code, artifact = _execute(tmp_path, root=root, rows=rows, mode="natural")
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["mode"] == "natural"
    assert artifact["governed_case_key"] == DEFAULT_TEST_CASE_KEY
    assert artifact["failure"]["code"] == "invalid_producer"


def test_counterexample_accepted_in_controlled_stimulus_mode(tmp_path):
    root, rows = _publish(tmp_path, rows=_counterexample_rows())
    code, artifact = _execute(tmp_path, root=root, rows=rows, mode="controlled-stimulus", case_key=None, case_source=None)
    assert code == 0
    assert artifact["outcome"] == "passed"
    assert artifact["mode"] == "controlled-stimulus"
    assert "signal_provenance" in artifact["proof"]
    assert artifact["proof"]["signal_provenance"]["source_worker"] == "loop-prod-tel-002-hosted-stimulus"


@pytest.mark.parametrize(
    "mutation,field,value,expected_error",
    [
        ("producer", "source_worker", "unauthorized-worker", "invalid_producer"),
        ("interpreter", "artifact_interpreter", "unauthorized.func", "invalid_interpreter"),
        ("checksum_none", "artifact_checksum", None, "invalid_checksum"),
        ("checksum_empty", "artifact_checksum", "   ", "invalid_checksum"),
        ("lineage_missing", "market_input_ref", None, "invalid_lineage"),
        ("real_capital", "is_real_capital", True, "invalid_capital_mode"),
        ("real_order", "is_real_order", True, "invalid_capital_mode"),
    ],
)
def test_probe_natural_candidate_validation_rejections(mutation, field, value, expected_error):
    rows = _natural_lifecycle_rows()
    sig = rows[0]["payload"]
    if mutation == "lineage_missing":
        sig["market_input_ref"] = None
    else:
        sig[field] = value
    cands = probe._complete_candidates(rows, mode="controlled-stimulus")
    assert len(cands) == 1
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands[0], DEFAULT_TEST_CASE)
    assert exc_info.value.code == expected_error


@pytest.mark.parametrize(
    "case_key,case_value,expected_error",
    [
        ("tenant_id", "wrong-tenant", "case_identity_mismatch"),
        ("tenant_id", None, "case_identity_mismatch"),
        ("runtime_binding_id", "wrong-binding", "case_identity_mismatch"),
        ("runtime_binding_id", None, "case_identity_mismatch"),
        ("runtime_id", "wrong-runtime", "case_identity_mismatch"),
        ("runtime_id", None, "case_identity_mismatch"),
        ("deployment_plan_id", "wrong-plan", "case_plan_mismatch"),
        ("deployment_plan_id", None, "case_plan_mismatch"),
        ("capital_pool_id", "wrong-pool", "case_capital_mismatch"),
        ("capital_pool_id", None, "case_capital_mismatch"),
        ("artifact_id", "wrong-artifact", "case_artifact_mismatch"),
        ("artifact_id", None, "case_artifact_mismatch"),
        ("artifact_version", "9.9.9", "case_version_mismatch"),
        ("artifact_version", None, "case_version_mismatch"),
        ("artifact_checksum", "sha256-wrong-checksum", "case_checksum_mismatch"),
        ("artifact_checksum", None, "case_checksum_mismatch"),
        ("state", "failed", "case_state_mismatch"),
        ("state", None, "case_state_mismatch"),
    ],
)
def test_probe_natural_case_mismatch_rejections(case_key, case_value, expected_error):
    rows = _natural_lifecycle_rows()
    cands = probe._complete_candidates(rows, mode="controlled-stimulus")
    assert len(cands) == 1
    mismatched_case = dict(DEFAULT_TEST_CASE, **{case_key: case_value})
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands[0], mismatched_case)
    assert exc_info.value.code == expected_error


def test_probe_natural_mode_missing_case_key(tmp_path):
    root, rows = _publish(tmp_path)
    code, artifact = _execute(tmp_path, root=root, rows=rows, mode="natural", case_key=None)
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "case_key_missing"


def test_probe_natural_mode_missing_case_source(tmp_path):
    root, rows = _publish(tmp_path)
    code, artifact = _execute(tmp_path, root=root, rows=rows, mode="natural", case_source=None)
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "case_source_missing"


def test_probe_natural_mode_case_not_found(tmp_path):
    root, rows = _publish(tmp_path)
    code, artifact = _execute(
        tmp_path, root=root, rows=rows, mode="natural", case_key="nonexistent-key", case_source=DEFAULT_CASE_SOURCE
    )
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "case_not_found"


def test_normalize_case_record_from_provisioning_ledger():
    raw_row = {
        "tenant_id": "tenant-dev",
        "persona_id": "persona-dev-001",
        "idempotency_key": "dev-paper-release-1-1",
        "references": {
            "runtime_binding_id": "binding-rel-1",
            "runtime_id": "runtime-rel-1",
            "strategy_artifact_approved": {
                "entry": {
                    "registry_id": "art-1",
                    "version": "2.0.0",
                    "checksum": "sha256-approved",
                }
            },
        },
        "result": {
            "capital_pool_id": "pool-dev-1",
            "deployment_plan_id": "plan-dev-1",
            "persona_capital_binding_id": "pcb-dev-1",
        },
    }
    normalized = probe._normalize_case_record(raw_row)
    assert normalized["tenant_id"] == "tenant-dev"
    assert normalized["persona_id"] == "persona-dev-001"
    assert normalized["idempotency_key"] == "dev-paper-release-1-1"
    assert normalized["runtime_binding_id"] == "binding-rel-1"
    assert normalized["runtime_id"] == "runtime-rel-1"
    assert normalized["capital_pool_id"] == "pool-dev-1"
    assert normalized["deployment_plan_id"] == "plan-dev-1"
    assert normalized["persona_capital_binding_id"] == "pcb-dev-1"
    assert normalized["artifact_id"] == "art-1"
    assert normalized["artifact_version"] == "2.0.0"
    assert normalized["artifact_checksum"] == "sha256-approved"


def _nested_owner_row(**over):
    rb = {
        "runtime_binding": {
            "plan_id": DEFAULT_TEST_CASE["deployment_plan_id"],
            "capital_pool_id": DEFAULT_TEST_CASE["capital_pool_id"],
            "persona_capital_binding_id": DEFAULT_TEST_CASE["persona_capital_binding_id"],
        },
        "deployment": {"plan_id": DEFAULT_TEST_CASE["deployment_plan_id"]},
    }
    rb.update(over)
    return {
        "tenant_id": DEFAULT_TEST_CASE["tenant_id"],
        "references": {"authoritative_readback": rb},
        "result": {},
    }


def _case_with_owner_ids(row):
    norm = probe._normalize_case_record(row)
    keys = ("deployment_plan_id", "capital_pool_id", "persona_capital_binding_id")
    return dict(DEFAULT_TEST_CASE, **{k: norm[k] for k in keys})


def test_normalize_case_record_from_nested_owner_readback_selects_candidate():
    case = _case_with_owner_ids(_nested_owner_row())
    for k in ("deployment_plan_id", "capital_pool_id", "persona_capital_binding_id"):
        assert case[k] == DEFAULT_TEST_CASE[k]
    cands = probe._complete_candidates(_natural_lifecycle_rows(), mode="controlled-stimulus")
    probe._validate_natural_candidate(cands[0], case)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case)) == 1

    row_res = {
        "tenant_id": DEFAULT_TEST_CASE["tenant_id"],
        "references": {},
        "result": _nested_owner_row()["references"],
    }
    case_res = _case_with_owner_ids(row_res)
    probe._validate_natural_candidate(cands[0], case_res)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_res)) == 1

    row_both = _nested_owner_row()
    row_both["result"] = _nested_owner_row()["references"]
    case_both = _case_with_owner_ids(row_both)
    probe._validate_natural_candidate(cands[0], case_both)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_both)) == 1

    row_flat = {
        "tenant_id": DEFAULT_TEST_CASE["tenant_id"],
        "deployment_plan_id": DEFAULT_TEST_CASE["deployment_plan_id"],
        "capital_pool_id": DEFAULT_TEST_CASE["capital_pool_id"],
        "persona_capital_binding_id": DEFAULT_TEST_CASE["persona_capital_binding_id"],
    }
    case_flat = _case_with_owner_ids(row_flat)
    probe._validate_natural_candidate(cands[0], case_flat)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_flat)) == 1


def test_normalize_case_record_owner_readback_fails_closed():
    row = _nested_owner_row(deployment={"plan_id": "plan-other"})
    assert probe._normalize_case_record(row)["deployment_plan_id"] == ""
    row = _nested_owner_row()
    del row["references"]["authoritative_readback"]["runtime_binding"]["capital_pool_id"]
    assert probe._normalize_case_record(row)["capital_pool_id"] == ""
    wrong = dict(_case_with_owner_ids(_nested_owner_row()), capital_pool_id="pool-other")
    cands = probe._complete_candidates(_natural_lifecycle_rows(), mode="controlled-stimulus")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands[0], wrong)
    assert exc_info.value.code == "case_capital_mismatch"


def test_normalize_case_record_owner_conflicts_fail_closed():
    cand = probe._complete_candidates(_natural_lifecycle_rows(), mode="controlled-stimulus")[0]

    row_plan_disagree = _nested_owner_row()
    row_plan_disagree["result"] = {
        "authoritative_readback": {
            "deployment": {"plan_id": "plan-other"},
            "runtime_binding": {"plan_id": "plan-other"},
        }
    }
    assert probe._normalize_case_record(row_plan_disagree)["deployment_plan_id"] == ""
    case_plan_disagree = _case_with_owner_ids(row_plan_disagree)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_plan_disagree)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_plan_disagree)
    assert exc_info.value.code == "case_plan_mismatch"

    row_flat_plan = _nested_owner_row(
        deployment={"plan_id": "plan-other"},
        runtime_binding={
            "plan_id": "plan-other",
            "capital_pool_id": DEFAULT_TEST_CASE["capital_pool_id"],
            "persona_capital_binding_id": DEFAULT_TEST_CASE["persona_capital_binding_id"],
        },
    )
    row_flat_plan["deployment_plan_id"] = DEFAULT_TEST_CASE["deployment_plan_id"]
    assert probe._normalize_case_record(row_flat_plan)["deployment_plan_id"] == ""
    case_flat_plan = _case_with_owner_ids(row_flat_plan)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_flat_plan)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_flat_plan)
    assert exc_info.value.code == "case_plan_mismatch"

    row_pool_disagree = _nested_owner_row()
    row_pool_disagree["result"] = {
        "authoritative_readback": {
            "runtime_binding": {"capital_pool_id": "pool-other"},
        }
    }
    assert probe._normalize_case_record(row_pool_disagree)["capital_pool_id"] == ""
    case_pool_disagree = _case_with_owner_ids(row_pool_disagree)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_pool_disagree)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_pool_disagree)
    assert exc_info.value.code == "case_capital_mismatch"

    row_flat_pool = _nested_owner_row(
        runtime_binding={
            "plan_id": DEFAULT_TEST_CASE["deployment_plan_id"],
            "capital_pool_id": "pool-other",
            "persona_capital_binding_id": DEFAULT_TEST_CASE["persona_capital_binding_id"],
        },
    )
    row_flat_pool["capital_pool_id"] = DEFAULT_TEST_CASE["capital_pool_id"]
    assert probe._normalize_case_record(row_flat_pool)["capital_pool_id"] == ""
    case_flat_pool = _case_with_owner_ids(row_flat_pool)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_flat_pool)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_flat_pool)
    assert exc_info.value.code == "case_capital_mismatch"

    row_flat_pcb = _nested_owner_row(
        runtime_binding={
            "plan_id": DEFAULT_TEST_CASE["deployment_plan_id"],
            "capital_pool_id": DEFAULT_TEST_CASE["capital_pool_id"],
            "persona_capital_binding_id": "pcb-other",
        },
    )
    row_flat_pcb["persona_capital_binding_id"] = DEFAULT_TEST_CASE["persona_capital_binding_id"]
    assert probe._normalize_case_record(row_flat_pcb)["persona_capital_binding_id"] == ""

    row_pcb_disagree = _nested_owner_row()
    row_pcb_disagree["result"] = {
        "authoritative_readback": {
            "runtime_binding": {"persona_capital_binding_id": "pcb-other"},
        }
    }
    assert probe._normalize_case_record(row_pcb_disagree)["persona_capital_binding_id"] == ""

    # Missing owner fields supplied by flat alias when readback exists must fail closed
    row_pool_missing_flat = _nested_owner_row()
    del row_pool_missing_flat["references"]["authoritative_readback"]["runtime_binding"]["capital_pool_id"]
    row_pool_missing_flat["capital_pool_id"] = DEFAULT_TEST_CASE["capital_pool_id"]
    assert probe._normalize_case_record(row_pool_missing_flat)["capital_pool_id"] == ""
    case_pool_missing_flat = _case_with_owner_ids(row_pool_missing_flat)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_pool_missing_flat)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_pool_missing_flat)
    assert exc_info.value.code == "case_capital_mismatch"

    row_pcb_missing_flat = _nested_owner_row()
    del row_pcb_missing_flat["references"]["authoritative_readback"]["runtime_binding"]["persona_capital_binding_id"]
    row_pcb_missing_flat["persona_capital_binding_id"] = DEFAULT_TEST_CASE["persona_capital_binding_id"]
    assert probe._normalize_case_record(row_pcb_missing_flat)["persona_capital_binding_id"] == ""

    row_plan_missing_flat = _nested_owner_row(
        deployment={},
        runtime_binding={
            "capital_pool_id": DEFAULT_TEST_CASE["capital_pool_id"],
            "persona_capital_binding_id": DEFAULT_TEST_CASE["persona_capital_binding_id"],
        },
    )
    row_plan_missing_flat["deployment_plan_id"] = DEFAULT_TEST_CASE["deployment_plan_id"]
    assert probe._normalize_case_record(row_plan_missing_flat)["deployment_plan_id"] == ""
    case_plan_missing_flat = _case_with_owner_ids(row_plan_missing_flat)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_plan_missing_flat)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_plan_missing_flat)
    assert exc_info.value.code == "case_plan_mismatch"

    # Conflicting flat aliases across containers must fail closed
    row_second_flat_conflict = _nested_owner_row()
    row_second_flat_conflict["deployment_plan_id"] = DEFAULT_TEST_CASE["deployment_plan_id"]
    row_second_flat_conflict["references"]["deployment_plan_id"] = "plan-other"
    assert probe._normalize_case_record(row_second_flat_conflict)["deployment_plan_id"] == ""
    case_second_flat = _case_with_owner_ids(row_second_flat_conflict)
    assert len(probe._complete_candidates(_natural_lifecycle_rows(), mode="natural", case=case_second_flat)) == 0
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, case_second_flat)
    assert exc_info.value.code == "case_plan_mismatch"

    row_flat_only_conflict = {
        "tenant_id": DEFAULT_TEST_CASE["tenant_id"],
        "capital_pool_id": DEFAULT_TEST_CASE["capital_pool_id"],
        "references": {"capital_pool_id": "pool-other"},
    }
    assert probe._normalize_case_record(row_flat_only_conflict)["capital_pool_id"] == ""


def test_main_cli_mode_and_case_key_validation(tmp_path):
    out_file = tmp_path / "cli_test.json"
    ret = probe.main(["--expected-sha", "test-sha", "--output", str(out_file), "--mode", "natural"])
    assert ret == 1
    art = json.loads(out_file.read_text(encoding="utf-8"))
    assert art["outcome"] == "failed"
    assert art["mode"] == "natural"
    assert art["failure"]["code"] == "case_key_missing"


def test_normalize_case_record_does_not_invent_ids():
    raw_row = {
        "tenant_id": "tenant-dev",
        "persona_id": "persona-dev-001",
        "idempotency_key": "dev-paper-release-1-1",
        "references": {},
        "result": {},
    }
    normalized = probe._normalize_case_record(raw_row)
    assert normalized["capital_pool_id"] == ""
    assert normalized["deployment_plan_id"] == ""
    assert normalized["persona_capital_binding_id"] == ""
    assert normalized["artifact_id"] == ""
    assert normalized["artifact_version"] == ""
    assert normalized["artifact_checksum"] is None


def test_asyncpg_case_source_anchors_checksum_from_registry(monkeypatch):
    class Connection:
        async def fetchrow(self, query: str, *args):
            if "persona_provisioning" in query:
                return {
                    "tenant_id": "tenant-a",
                    "persona_id": "persona-1",
                    "idempotency_key": "key-1",
                    "state": "succeeded",
                    "references": {
                        "runtime_binding_id": "rb-1",
                        "runtime_id": "rt-1",
                        "strategy_artifact_approved": {
                            "entry": {"registry_id": "art-1", "version": "1.2.3"}
                        },
                    },
                    "result": {
                        "capital_pool_id": "pool-1",
                        "deployment_plan_id": "plan-1",
                        "persona_capital_binding_id": "pcb-1",
                    },
                }
            if "entries" in query:
                return {
                    "payload": json.dumps({
                        "checksum": "sha256-from-registry",
                        "version": "1.2.3",
                        "artifact_state": "approved",
                        "owner_tenant": "tenant-a",
                    })
                }
            return None

        async def close(self):
            pass

    class TransactionContext:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    conn = Connection()
    conn.transaction = lambda **kwargs: TransactionContext(conn)

    monkeypatch.setitem(
        sys.modules,
        "asyncpg",
        types.SimpleNamespace(connect=lambda dsn: asyncio.sleep(0, result=conn)),
    )
    src = probe.AsyncpgCaseSource("postgresql://unit")
    case = asyncio.run(src.get_case("key-1"))
    assert case is not None
    assert case["artifact_checksum"] == "sha256-from-registry"
    assert case["artifact_version"] == "1.2.3"


@pytest.mark.parametrize(
    "registry_row,expected_code",
    [
        (None, "registry_artifact_missing"),
        ({"payload": json.dumps({"artifact_state": "draft", "owner_tenant": "tenant-a", "checksum": "cs", "version": "1"})}, "registry_artifact_not_approved"),
        ({"payload": json.dumps({"artifact_state": "approved", "owner_tenant": "other-tenant", "checksum": "cs", "version": "1"})}, "registry_tenant_mismatch"),
        ({"payload": json.dumps({"artifact_state": "approved", "owner_tenant": "", "checksum": "cs", "version": "1"})}, "registry_tenant_mismatch"),
        ({"payload": json.dumps({"artifact_state": "approved", "checksum": "cs", "version": "1"})}, "registry_tenant_mismatch"),
        ({"payload": json.dumps({"artifact_state": "approved", "owner_tenant": "tenant-a", "checksum": "", "version": "1"})}, "registry_checksum_missing"),
        ({"payload": json.dumps({"artifact_state": "approved", "owner_tenant": "tenant-a", "checksum": "different-cs", "version": "1"})}, "case_checksum_mismatch"),
        ({"payload": json.dumps({"artifact_state": "approved", "owner_tenant": "tenant-a", "checksum": "sha256-from-case", "version": ""})}, "registry_version_missing"),
        ({"payload": json.dumps({"artifact_state": "approved", "owner_tenant": "tenant-a", "checksum": "sha256-from-case", "version": "9.9.9"})}, "case_version_mismatch"),
    ],
)
def test_asyncpg_case_source_registry_adversarial_rejections(monkeypatch, registry_row, expected_code):
    class Connection:
        async def fetchrow(self, query: str, *args):
            if "persona_provisioning" in query:
                return {
                    "tenant_id": "tenant-a",
                    "persona_id": "persona-1",
                    "idempotency_key": "key-1",
                    "state": "succeeded",
                    "references": {
                        "runtime_binding_id": "rb-1",
                        "runtime_id": "rt-1",
                        "strategy_artifact_approved": {
                            "entry": {"registry_id": "art-1", "version": "1.2.3", "checksum": "sha256-from-case"}
                        },
                    },
                    "result": {"capital_pool_id": "pool-1", "deployment_plan_id": "plan-1", "persona_capital_binding_id": "pcb-1"},
                }
            if "entries" in query:
                return registry_row
            return None

        async def close(self):
            pass

    class TransactionContext:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    conn = Connection()
    conn.transaction = lambda **kwargs: TransactionContext(conn)
    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=lambda dsn: asyncio.sleep(0, result=conn)))
    src = probe.AsyncpgCaseSource("postgresql://unit")
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.get_case("key-1"))
    assert exc_info.value.code == expected_code


@pytest.mark.parametrize(
    "mutator,expected_code",
    [
        (lambda p: p.pop("source_worker"), "invalid_producer"),
        (lambda p: p.update(source_worker="wrong-worker"), "invalid_producer"),
        (lambda p: p.pop("artifact_interpreter"), "invalid_interpreter"),
        (lambda p: p.update(artifact_interpreter="wrong.interpreter:fn"), "invalid_interpreter"),
        (lambda p: p.pop("artifact_checksum"), "invalid_checksum"),
        (lambda p: p.update(artifact_checksum=""), "invalid_checksum"),
        (lambda p: p.pop("artifact_version"), "invalid_version"),
        (lambda p: p.update(artifact_version=""), "invalid_version"),
        (lambda p: p.update(is_real_capital=True), "invalid_capital_mode"),
        (lambda p: p.update(is_real_order=True), "invalid_capital_mode"),
        (lambda p: p.pop("market_input_ref"), "invalid_lineage"),
        (lambda p: p.update(market_input_ref="invalid-ref-format"), "invalid_lineage"),
        (lambda p: p.pop("market_input_snapshot_id"), "invalid_snapshot_id"),
        (lambda p: p.update(market_input_snapshot_id="mss-different-snapshot"), "invalid_snapshot_id"),
        (lambda p: p.pop("market_input_observed_at"), "invalid_lineage"),
        (lambda p: p.pop("market_input_event_time"), "invalid_lineage"),
        (lambda p: p.update(market_input_observed_at="bad-iso"), "invalid_lineage"),
        (lambda p: p.update(market_input_event_time="2026-07-15T00:00:10Z", market_input_observed_at="2026-07-15T00:00:01Z"), "invalid_freshness"),
        (lambda p: p.update(market_input_observed_at="2026-07-15T00:00:10Z", signal_event_time="2026-07-15T00:00:01Z"), "invalid_freshness"),
        (lambda p: p.update(market_input_observed_at="2000-01-01T00:00:00Z", market_input_event_time="2000-01-01T00:00:00Z", signal_event_time="2000-01-01T00:00:01Z"), "invalid_freshness"),
        (lambda p: p.update(market_input_observed_at="2400-01-01T00:00:00Z", market_input_event_time="2400-01-01T00:00:00Z", signal_event_time="2400-01-01T00:00:01Z"), "invalid_freshness"),
        (lambda p: p.update(market_input_observed_at="2026-07-15T00:00:00Z", market_input_event_time="2026-07-15T00:00:00Z", signal_event_time="2026-07-15T00:10:00Z"), "invalid_freshness"),
        (lambda p: p.update(raw_symbol="2330.TW", market_input_lineage={"source_ids": ["s"], "connector_ids": ["c"], "content_refs": ["r"], "ingest_run_ids": ["i"]}), "invalid_freshness"),
        (lambda p: p.pop("market_input_lineage"), "invalid_lineage"),
        (lambda p: p.update(market_input_lineage={"source_ids": []}), "invalid_lineage"),
        (lambda p: p.update(market_input_lineage={"source_ids": ["s"], "connector_ids": []}), "invalid_lineage"),
    ],
)
def test_validate_natural_candidate_provenance_rejections(mutator, expected_code):
    rows = _natural_lifecycle_rows()
    cands = probe._complete_candidates(rows, mode="controlled-stimulus")
    cand = json.loads(json.dumps(cands[0]))
    mutator(cand["signal_provenance"])
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cand, DEFAULT_TEST_CASE)
    assert exc_info.value.code == expected_code


def test_validate_natural_candidate_rejects_non_approved_case():
    rows = _natural_lifecycle_rows()
    cands = probe._complete_candidates(rows, mode="controlled-stimulus")
    case = dict(DEFAULT_TEST_CASE, artifact_state="draft")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands[0], case)
    assert exc_info.value.code == "artifact_not_approved"


def test_asyncpg_case_source_verify_source_lineage_unit_rejections(monkeypatch):
    class Connection:
        def __init__(self, record_payload=None):
            self.payload = record_payload or {
                "source_id": "src-1",
                "connector_id": "conn-1",
                "content_ref": "ref-1",
                "metadata": {
                    "tenant_id": "tenant-a",
                    "source_ingest_run_id": "run-1",
                    "content_hash": "sha256-test-checksum",
                },
            }

        async def fetch(self, query: str, *args):
            return [{"record_id": "src-1", "payload": json.dumps(self.payload)}]

        async def close(self):
            pass

    class TransactionContext:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def make_src(payload=None):
        conn = Connection(payload)
        conn.transaction = lambda **kwargs: TransactionContext(conn)
        monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=lambda dsn: asyncio.sleep(0, result=conn)))
        return probe.AsyncpgCaseSource("postgresql://unit")

    good_lineage = {
        "source_ids": ["src-1"],
        "connector_ids": ["conn-1"],
        "content_refs": ["ref-1"],
        "ingest_run_ids": ["run-1"],
        "checksums": ["sha256-test-checksum"],
    }
    src = make_src()
    asyncio.run(src.verify_source_lineage(good_lineage, "tenant-a"))

    bad_source = dict(good_lineage, source_ids=["src-unobserved"])
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.verify_source_lineage(bad_source, "tenant-a"))
    assert exc_info.value.code == "unobserved_source_record"

    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.verify_source_lineage(good_lineage, "tenant-b"))
    assert exc_info.value.code == "source_tenant_mismatch"

    bad_conn = dict(good_lineage, connector_ids=["conn-other"])
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.verify_source_lineage(bad_conn, "tenant-a"))
    assert exc_info.value.code == "source_connector_mismatch"

    bad_ref = dict(good_lineage, content_refs=["ref-other"])
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.verify_source_lineage(bad_ref, "tenant-a"))
    assert exc_info.value.code == "source_content_ref_mismatch"

    bad_run = dict(good_lineage, ingest_run_ids=["run-other"])
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.verify_source_lineage(bad_run, "tenant-a"))
    assert exc_info.value.code == "source_ingest_run_mismatch"

    bad_chk = dict(good_lineage, checksums=["sha256-other"])
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.verify_source_lineage(bad_chk, "tenant-a"))
    assert exc_info.value.code == "source_checksum_mismatch"

    missing_tenant_src = make_src({"source_id": "src-1", "connector_id": "conn-1", "content_ref": "ref-1", "metadata": {"source_ingest_run_id": "run-1", "content_hash": "chk-1"}})
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(missing_tenant_src.verify_source_lineage(good_lineage, "tenant-a"))
    assert exc_info.value.code == "source_tenant_missing"

    missing_conn_src = make_src({"source_id": "src-1", "content_ref": "ref-1", "metadata": {"tenant_id": "tenant-a", "source_ingest_run_id": "run-1", "content_hash": "chk-1"}})
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(missing_conn_src.verify_source_lineage(good_lineage, "tenant-a"))
    assert exc_info.value.code == "source_connector_missing"

    missing_ref_src = make_src({"source_id": "src-1", "connector_id": "conn-1", "metadata": {"tenant_id": "tenant-a", "source_ingest_run_id": "run-1", "content_hash": "chk-1"}})
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(missing_ref_src.verify_source_lineage(good_lineage, "tenant-a"))
    assert exc_info.value.code == "source_content_ref_missing"

    missing_run_src = make_src({"source_id": "src-1", "connector_id": "conn-1", "content_ref": "ref-1", "metadata": {"tenant_id": "tenant-a", "content_hash": "chk-1"}})
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(missing_run_src.verify_source_lineage(good_lineage, "tenant-a"))
    assert exc_info.value.code == "source_ingest_run_missing"

    missing_chk_src = make_src({"source_id": "src-1", "connector_id": "conn-1", "content_ref": "ref-1", "metadata": {"tenant_id": "tenant-a", "source_ingest_run_id": "run-1"}})
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(missing_chk_src.verify_source_lineage(good_lineage, "tenant-a"))
    assert exc_info.value.code == "source_checksum_missing"


LOOPBACK_HOSTS = frozenset({"localhost", "localhost.localdomain", "127.0.0.1", "::1"})


def _is_loopback_host(host: str) -> bool:
    normalized = (host or "").strip().lower()
    if normalized in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _validate_owned_loopback_pg_dsn(dsn: str) -> str:
    """Validate that DSN targets an owned disposable loopback PostgreSQL instance.

    Rejects non-loopback hosts, unknown ownership, query injection options,
    and non-postgresql schemes without leaking credentials or raw DSN in exceptions.
    """
    if not dsn or not dsn.strip():
        raise ValueError("Test database DSN is empty")
    try:
        parsed = urlsplit(dsn.strip())
    except Exception:
        raise ValueError("Invalid test database DSN") from None

    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError("Test database must use postgresql scheme")
    if parsed.query or parsed.fragment:
        raise ValueError("Test database DSN must not contain query parameters or fragments")

    host = (parsed.hostname or "").strip().lower()
    if not host or not _is_loopback_host(host):
        raise ValueError("Test database must target an owned loopback address")

    # Guard against accidental use of the shared docker-compose dev container (port 15432)
    # without explicit owned disposable declaration.
    if parsed.port == 15432:
        owned_flag = os.getenv("PROBE_TEST_POSTGRES_OWNED") or os.getenv("PANTHEON_TEST_POSTGRES_OWNED")
        if not (owned_flag and owned_flag.strip().lower() in {"1", "true", "yes", "disposable"}):
            raise ValueError(
                "Port 15432 is reserved for shared development container; explicit owned disposable opt-in required"
            )

    return dsn.strip()


def test_owned_loopback_dsn_guard_rejections(monkeypatch):
    """Fail-closed on non-loopback hosts, non-postgres schemes, query params, and DSN leakage."""
    monkeypatch.delenv("PROBE_TEST_POSTGRES_OWNED", raising=False)
    monkeypatch.delenv("PANTHEON_TEST_POSTGRES_OWNED", raising=False)
    for bad_dsn in (
        "postgresql://user:pass@192.168.1.10:5432/testdb",
        "postgresql://user:pass@example.com:5432/testdb",
        "postgresql://user:pass@10.0.0.1:5432/testdb",
        "postgresql://user:pass@8.8.8.8:5432/testdb",
    ):
        with pytest.raises(ValueError) as exc_info:
            _validate_owned_loopback_pg_dsn(bad_dsn)
        msg = str(exc_info.value)
        assert "owned loopback address" in msg
        assert "user:pass" not in msg
        assert "192.168.1.10" not in msg
        assert "example.com" not in msg

    with pytest.raises(ValueError) as exc_info:
        _validate_owned_loopback_pg_dsn("mysql://root:secret@127.0.0.1:3306/db")
    assert "postgresql scheme" in str(exc_info.value)
    assert "root:secret" not in str(exc_info.value)

    with pytest.raises(ValueError) as exc_info:
        _validate_owned_loopback_pg_dsn("postgresql://postgres:secret@127.0.0.1:5432/db?sslmode=disable")
    assert "query parameters" in str(exc_info.value)
    assert "secret" not in str(exc_info.value)

    with pytest.raises(ValueError) as exc_info:
        _validate_owned_loopback_pg_dsn("postgresql://postgres:secret@127.0.0.1:15432/postgres")
    assert "shared development container" in str(exc_info.value)
    assert "secret" not in str(exc_info.value)


def test_owned_loopback_dsn_guard_accepts_valid_loopback(monkeypatch):
    """Accepts valid loopback endpoints with clean DSN."""
    valid = "postgresql://postgres:pass@127.0.0.1:32845/postgres"
    assert _validate_owned_loopback_pg_dsn(valid) == valid

    valid_v6 = "postgresql://postgres:pass@[::1]:32845/postgres"
    assert _validate_owned_loopback_pg_dsn(valid_v6) == valid_v6

    monkeypatch.setenv("PROBE_TEST_POSTGRES_OWNED", "true")
    p15432 = "postgresql://postgres:pass@localhost:15432/postgres"
    assert _validate_owned_loopback_pg_dsn(p15432) == p15432


def test_asyncpg_case_source_live_postgres_queries(tmp_path):
    import asyncpg

    raw_dsn = (
        os.getenv("PROBE_TEST_POSTGRES_DSN")
        or os.getenv("PANTHEON_TEST_POSTGRES_DSN")
        or ""
    ).strip()
    if not raw_dsn:
        pytest.skip(
            "Explicit owned loopback test PostgreSQL DSN is not configured "
            "(opt-in via PROBE_TEST_POSTGRES_DSN or PANTHEON_TEST_POSTGRES_DSN)"
        )

    dsn = _validate_owned_loopback_pg_dsn(raw_dsn)
    run_id = uuid.uuid4().hex[:12]
    schema = f"probe_bff_scratch_{run_id}"
    reg_schema = f"probe_reg_scratch_{run_id}"
    source_schema = f"probe_src_scratch_{run_id}"

    snap_file = tmp_path / "latest_market_snapshots.jsonl"
    snap_store = probe.LatestMarketSnapshotStore(snap_file)
    rec = types.SimpleNamespace(
        metadata={
            "symbol_canonical": "BTC-USDT",
            "close": 50000.0,
            "event_time": "2026-07-15T00:00:00Z",
        },
        source_id="src-live-01",
        connector_id="conn-live-01",
        content_ref="ref-live-01",
    )
    snap_store.append_normalized_records([rec], ingest_run_id="run-01", observed_at="2026-07-15T00:00:01Z")
    expected_snap = snap_store.get("BTC-USDT")
    assert expected_snap is not None

    async def run_live():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(f'CREATE SCHEMA "{reg_schema}"')
            await conn.execute(f'CREATE SCHEMA "{source_schema}"')

            await conn.execute(f"""
                CREATE TABLE {schema}.persona_provisioning (
                    idempotency_key TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    persona_id TEXT NOT NULL,
                    "references" JSONB NOT NULL,
                    result JSONB NOT NULL,
                    state TEXT NOT NULL
                )
            """)
            await conn.execute(f"""
                CREATE TABLE {reg_schema}.entries (
                    record_id TEXT PRIMARY KEY,
                    payload JSONB NOT NULL
                )
            """)
            await conn.execute(f"""
                CREATE TABLE {source_schema}.source_evidence (
                    append_id BIGSERIAL PRIMARY KEY,
                    record_id TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    UNIQUE (record_type, record_id)
                )
            """)

            await conn.execute(f"""
                INSERT INTO {schema}.persona_provisioning (idempotency_key, tenant_id, persona_id, "references", result, state)
                VALUES ('case-live-01', 'tenant-live', 'persona-01', '{{"runtime_binding_id": "rb-1", "runtime_id": "rt-1", "strategy_artifact_approved": {{"entry": {{"registry_id": "art-live-01", "version": "1.0.0"}}}}}}'::jsonb, '{{"capital_pool_id": "pool-1", "deployment_plan_id": "plan-1", "persona_capital_binding_id": "pcb-1"}}'::jsonb, 'succeeded')
            """)

            await conn.execute(f"""
                INSERT INTO {reg_schema}.entries (record_id, payload)
                VALUES ('art-live-01', '{{"checksum": "sha256-live-checksum", "version": "1.0.0", "artifact_state": "approved", "owner_tenant": "tenant-live"}}'::jsonb)
            """)

            await conn.execute(f"""
                INSERT INTO {source_schema}.source_evidence (record_id, record_type, payload)
                VALUES ('@t11:tenant-live:src-live-01', 'source_record', '{{"source_id": "src-live-01", "connector_id": "conn-live-01", "content_ref": "ref-live-01", "metadata": {{"tenant_id": "tenant-live", "source_ingest_run_id": "run-01", "content_hash": "sha256-live-checksum"}}}}'::jsonb)
            """)

            await conn.execute(f"""
                INSERT INTO {source_schema}.source_evidence (record_id, record_type, payload)
                VALUES ('@t12:tenant-rogue:src-live-01', 'source_record', '{{"source_id": "src-live-01", "connector_id": "conn-live-01", "content_ref": "ref-live-01", "metadata": {{"tenant_id": "tenant-rogue", "source_ingest_run_id": "run-01", "content_hash": "sha256-live-checksum"}}}}'::jsonb)
            """)

            await conn.execute(f"""
                INSERT INTO {source_schema}.source_evidence (record_id, record_type, payload)
                VALUES ('@t13:tenant-live:src-malformed', 'source_record', '{{"source_id": "src-malformed", "connector_id": "conn-live-01", "content_ref": "ref-live-01", "metadata": "corrupted_non_mapping"}}'::jsonb)
            """)

            src = probe.AsyncpgCaseSource(
                dsn,
                schema=schema,
                registry_schema=reg_schema,
                source_evidence_schema=source_schema,
                snapshot_store=snap_store,
            )

            case = await src.get_case("case-live-01")
            assert case is not None
            assert case["tenant_id"] == "tenant-live"
            assert case["artifact_checksum"] == "sha256-live-checksum"
            assert case["artifact_version"] == "1.0.0"
            assert case["artifact_state"] == "approved"

            snap = await src.get_source_snapshot(expected_snap.snapshot_id, "tenant-live", symbol="BTC-USDT")
            assert snap is not None
            assert snap["snapshot_id"] == expected_snap.snapshot_id
            assert snap["checksum"] is not None

            missing_snap = await src.get_source_snapshot("mss-unknown", "tenant-live", symbol="BTC-USDT")
            assert missing_snap is None

            lineage = {
                "source_ids": ["src-live-01"],
                "connector_ids": ["conn-live-01"],
                "content_refs": ["ref-live-01"],
                "ingest_run_ids": ["run-01"],
                "checksums": ["sha256-live-checksum"],
            }
            await src.verify_source_lineage(lineage, "tenant-live")

            bad_lineage = dict(lineage, source_ids=["src-nonexistent"])
            with pytest.raises(probe.ProbeError) as exc_info:
                await src.verify_source_lineage(bad_lineage, "tenant-live")
            assert exc_info.value.code == "unobserved_source_record"

            with pytest.raises(probe.ProbeError) as exc_info:
                await src.verify_source_lineage(lineage, "wrong-tenant")
            assert exc_info.value.code in {"source_tenant_mismatch", "unobserved_source_record"}

            malformed_lineage = dict(lineage, source_ids=["src-malformed"])
            with pytest.raises(probe.ProbeError) as exc_info:
                await src.verify_source_lineage(malformed_lineage, "tenant-live")
            assert exc_info.value.code in {"source_tenant_missing", "unobserved_source_record"}
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.execute(f'DROP SCHEMA IF EXISTS "{reg_schema}" CASCADE')
            await conn.execute(f'DROP SCHEMA IF EXISTS "{source_schema}" CASCADE')
            await conn.close()

    asyncio.run(run_live())


def test_adversarial_qa_future_2029_candidate_strictly_rejected():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    future = json.loads(json.dumps(candidate))
    future["signal_provenance"].update(
        market_input_event_time="2029-01-01T00:00:00Z",
        market_input_observed_at="2029-01-01T00:00:01Z",
        signal_event_time="2029-01-01T00:00:02Z",
    )
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(future, DEFAULT_TEST_CASE)
    assert exc_info.value.code == "invalid_freshness"


def test_adversarial_qa_fake_connection_empty_metadata_strictly_rejected(monkeypatch):
    class FakeConnection:
        async def fetch(self, *args):
            return [{"record_id": "src-binance", "payload": {"source_id": "src-binance", "metadata": {}}}]

        async def close(self):
            pass

    class FakeContext:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_conn = FakeConnection()
    fake_conn.transaction = lambda **kwargs: FakeContext(fake_conn)
    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=lambda dsn: asyncio.sleep(0, result=fake_conn)))
    src = probe.AsyncpgCaseSource("unused-unit-test-dsn")
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(
            src.verify_source_lineage(
                candidate["signal_provenance"]["market_input_lineage"],
                DEFAULT_TEST_CASE["tenant_id"],
            )
        )
    assert exc_info.value.code == "source_tenant_missing"


def test_adversarial_qa_source_snapshot_binding_validation():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]

    # Wrong snapshot ID
    bad_id_snap = dict(DEFAULT_TEST_SNAPSHOT, snapshot_id="mss-wrong")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_id_snap, prov)
    assert exc_info.value.code == "invalid_snapshot_id"

    # Wrong ref
    bad_ref_snap = dict(DEFAULT_TEST_SNAPSHOT, source_ref="source-ingest://snapshots/mss-wrong")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_ref_snap, prov)
    assert exc_info.value.code == "invalid_lineage"

    # Wrong event time
    bad_evt_snap = dict(DEFAULT_TEST_SNAPSHOT, event_time="2026-07-14T00:00:00Z")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_evt_snap, prov)
    assert exc_info.value.code == "invalid_freshness"

    # Wrong observed at
    bad_obs_snap = dict(DEFAULT_TEST_SNAPSHOT, observed_at="2026-07-14T00:00:01Z")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_obs_snap, prov)
    assert exc_info.value.code == "invalid_freshness"

    # Wrong lineage
    bad_lin_snap = dict(DEFAULT_TEST_SNAPSHOT, lineage=dict(DEFAULT_TEST_SNAPSHOT["lineage"], source_ids=["src-wrong"]))
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_lin_snap, prov)
    assert exc_info.value.code == "invalid_lineage"

    # Missing checksum
    no_chk_snap = dict(DEFAULT_TEST_SNAPSHOT, checksum="", data_checksum="")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(no_chk_snap, prov)
    assert exc_info.value.code == "invalid_checksum"

    # Missing snapshot on case fails closed
    case_no_snap = {k: v for k, v in DEFAULT_TEST_CASE.items() if k != "source_snapshot"}
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(candidate, case_no_snap)
    assert exc_info.value.code == "source_snapshot_missing"


def test_case_blob_cannot_bypass_independent_source_snapshot_lookup(tmp_path):
    root, rows = _publish(tmp_path)

    # Case has source_snapshot, but case_source has NO snapshot in store (returns None)
    case_with_snapshot = dict(DEFAULT_TEST_CASE, source_snapshot=DEFAULT_TEST_SNAPSHOT)
    case_source_missing_snapshot = InMemoryCaseSource(
        {DEFAULT_TEST_CASE_KEY: case_with_snapshot},
        snapshots={},
    )

    code, artifact = _execute(
        tmp_path,
        root=root,
        rows=rows,
        mode="natural",
        case_key=DEFAULT_TEST_CASE_KEY,
        case_source=case_source_missing_snapshot,
    )
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "source_snapshot_missing"


def test_adversarial_qa_28ab_snapshot_only_id_strictly_rejected(monkeypatch):
    """Preserve 28ab counterexample: patched urlopen returning only snapshot_id must fail closed."""
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    fake_response = io.BytesIO(
        json.dumps({"snapshot_id": prov["market_input_snapshot_id"]}).encode("utf-8")
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=5: fake_response)
    src = probe.AsyncpgCaseSource("unused-dsn", source_base_url="http://mock-source-ingest:8097")
    with pytest.raises(probe.ProbeError) as exc_info:
        asyncio.run(src.get_source_snapshot(prov["market_input_snapshot_id"], "tenant-a", symbol="BTC-USDT"))
    assert exc_info.value.code == "source_snapshot_api_error"


def test_bind_source_snapshot_rejects_snapshot_only_id():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot({"snapshot_id": prov["market_input_snapshot_id"]}, prov)
    assert exc_info.value.code in {"invalid_snapshot_schema", "invalid_lineage", "invalid_freshness"}


def test_bind_source_snapshot_rejects_id_derived_checksum_placeholder():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    placeholder_snap = dict(DEFAULT_TEST_SNAPSHOT, checksum=prov["market_input_snapshot_id"], data_checksum=prov["market_input_snapshot_id"])
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(placeholder_snap, prov)
    assert exc_info.value.code == "invalid_checksum"


def test_bind_source_snapshot_rejects_unsupported_schema_version():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    bad_schema_snap = dict(DEFAULT_TEST_SNAPSHOT, schema_version="source_ingest_snapshot.v999")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_schema_snap, prov)
    assert exc_info.value.code == "invalid_snapshot_schema"


def test_bind_source_snapshot_rejects_insufficient_closes():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    bad_closes_snap = dict(DEFAULT_TEST_SNAPSHOT, closes=[50000.0])
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_closes_snap, prov)
    assert exc_info.value.code == "invalid_lineage"


def test_bind_source_snapshot_rejects_corrupted_points_derived_sha():
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    corrupted_points = list(DEFAULT_TEST_SNAPSHOT["points"])
    corrupted_points[0] = dict(corrupted_points[0], close=99999.0)
    bad_points_snap = dict(DEFAULT_TEST_SNAPSHOT, points=corrupted_points)
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._bind_source_snapshot(bad_points_snap, prov)
    assert exc_info.value.code in {"invalid_snapshot_id", "invalid_lineage"}


def test_source_api_full_dto_producer_to_verifier(monkeypatch):
    candidate = probe._complete_candidates(
        _natural_lifecycle_rows(), mode="natural", case=DEFAULT_TEST_CASE
    )[0]
    prov = candidate["signal_provenance"]
    fake_response = io.BytesIO(json.dumps(DEFAULT_TEST_SNAPSHOT).encode("utf-8"))
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=5: fake_response)
    src = probe.AsyncpgCaseSource("unused-dsn", source_base_url="http://source-ingest:8097")
    snap = asyncio.run(src.get_source_snapshot(prov["market_input_snapshot_id"], "tenant-a", symbol="BTC-USDT"))
    assert snap is not None
    assert snap["snapshot_id"] == prov["market_input_snapshot_id"]
    assert snap["checksum"] == DEFAULT_TEST_SNAPSHOT["checksum"]
    probe._bind_source_snapshot(snap, prov)


def _taiwan_snapshot_and_rows(
    *,
    trade_date: str = "2026-10-08",
    event_time: str = "2026-10-08T05:30:00Z",
    observed_at: str = "2026-10-10T03:12:00Z",
    signal_event_time_base: str = "2026-10-10T03:15:0",
    with_evidence: bool = True,
    evidence_in_lineage: bool = False,
):
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
    from services.source_ingestion.requirement_state import MARKET_SNAPSHOT_SCHEMA_VERSION

    ev = (
        governed_taiwan_calendar_evidence(venue="TWSE", trade_date=trade_date)
        if with_evidence
        else None
    )
    lineage = {
        "source_ids": ["tw-official:twse:stock_day_all"],
        "connector_ids": ["tw-twse-tpex-official-market"],
        "content_refs": ["ref-tw-001"],
        "ingest_run_ids": ["run-tw-001"],
    }
    if with_evidence and evidence_in_lineage:
        lineage["calendar_evidence"] = ev

    snap_id = "mss-30acb1675bc853346f828b8d"
    snap = {
        "schema_version": MARKET_SNAPSHOT_SCHEMA_VERSION,
        "snapshot_id": snap_id,
        "symbol": "2330.TW",
        "market": "TW",
        "event_time": event_time,
        "observed_at": observed_at,
        "source_ref": f"source-ingest://snapshots/{snap_id}",
        "closes": [950.0, 960.0],
        "lineage": lineage,
        "checksum": "chk-30acb1675bc853346f828b8d-dummy",
        "data_checksum": "chk-30acb1675bc853346f828b8d-dummy",
    }
    if with_evidence and not evidence_in_lineage:
        snap["calendar_evidence"] = ev

    rows = _natural_lifecycle_rows()
    for i, row in enumerate(rows, start=1):
        ts = f"{signal_event_time_base}{i}Z"
        row["created_at"] = ts
        p = row["payload"]
        p["created_at"] = ts
        p["correlation_envelope"]["event_time"] = ts
        p["correlation_envelope"]["received_at"] = ts
        if p["event_type"] == "signal_generation":
            p["raw_symbol"] = "2330.TW"
            p["market_input_ref"] = snap["source_ref"]
            p["market_input_snapshot_id"] = snap["snapshot_id"]
            p["market_input_observed_at"] = snap["observed_at"]
            p["market_input_event_time"] = snap["event_time"]
            p["market_input_lineage"] = snap["lineage"]
            p["market_input_checksum"] = snap["checksum"]

    case = dict(DEFAULT_TEST_CASE, source_snapshot=snap)
    return snap, rows, case


def test_natural_probe_taiwan_calendar_evidence_passes_after_holiday(tmp_path):
    snap, rows, case = _taiwan_snapshot_and_rows(with_evidence=True, evidence_in_lineage=False)
    now_dt = datetime.fromisoformat("2026-10-10T04:00:00+00:00")

    # Stage 1 filter succeeds
    cands = probe._complete_candidates(rows, mode="natural", case=case, now_dt=now_dt)
    assert len(cands) == 1

    # Stage 2 validation succeeds with explicit calendar evidence
    probe._validate_natural_candidate(cands[0], case=case, now_dt=now_dt, snap=snap, require_snapshot=True)

    # Full probe execute passes
    case_key = "dev-paper-release-tw-passed-1"
    case["idempotency_key"] = case_key
    case_source = InMemoryCaseSource({case_key: case}, {snap["snapshot_id"]: snap})
    root, pub_rows = _publish(tmp_path, rows=rows)
    out = tmp_path / "out.json"
    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=FakeSource(len(pub_rows), pub_rows),
            projection_root=root,
            case_source=case_source,
            expected_sha="deployed-sha",
            output=out,
            timeout_seconds=0.1,
            poll_seconds=0.01,
            case_key=case_key,
            now_dt=now_dt,
        )
    )
    assert code == 0
    assert artifact["outcome"] == "passed"


def test_natural_probe_taiwan_lineage_calendar_evidence_passes_after_holiday():
    snap, rows, case = _taiwan_snapshot_and_rows(with_evidence=True, evidence_in_lineage=True)
    now_dt = datetime.fromisoformat("2026-10-10T04:00:00+00:00")
    cands = probe._complete_candidates(rows, mode="natural", case=case, now_dt=now_dt)
    assert len(cands) == 1
    probe._validate_natural_candidate(cands[0], case=case, now_dt=now_dt, snap=snap, require_snapshot=True)


def test_natural_probe_taiwan_snapshot_without_calendar_evidence_fails_calendar_unverifiable(tmp_path):
    snap, rows, case = _taiwan_snapshot_and_rows(with_evidence=False)
    now_dt = datetime.fromisoformat("2026-10-10T04:00:00+00:00")

    # Stage 1 filter does not reject Taiwan candidate for missing calendar evidence
    cands = probe._complete_candidates(rows, mode="natural", case=case, now_dt=now_dt)
    assert len(cands) == 1

    # Stage 2 validation with bound snapshot fails closed
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands[0], case=case, now_dt=now_dt, snap=snap, require_snapshot=True)
    assert exc_info.value.code == "market_input_calendar_unverifiable"
    assert "2026-10-09" in exc_info.value.safe_message

    # Full probe execute reports last natural rejection in failure artifact
    case_key = "dev-paper-release-tw-missing-ev-1"
    case["idempotency_key"] = case_key
    case_source = InMemoryCaseSource({case_key: case}, {snap["snapshot_id"]: snap})
    root, pub_rows = _publish(tmp_path, rows=rows)
    out = tmp_path / "out.json"
    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=FakeSource(len(pub_rows), pub_rows),
            projection_root=root,
            case_source=case_source,
            expected_sha="deployed-sha",
            output=out,
            timeout_seconds=0.1,
            poll_seconds=0.01,
            case_key=case_key,
            now_dt=now_dt,
        )
    )
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "market_input_calendar_unverifiable"
    assert "2026-10-09" in artifact["failure"]["message"]


def test_natural_probe_taiwan_missed_regular_weekday_fails_stale(tmp_path):
    # 2026-10-07 close evaluated on 2026-10-10, missing regular trading session on 2026-10-08
    snap, rows, case = _taiwan_snapshot_and_rows(
        trade_date="2026-10-07",
        event_time="2026-10-07T05:30:00Z",
        with_evidence=True,
    )
    now_dt = datetime.fromisoformat("2026-10-10T04:00:00+00:00")

    case_key = "dev-paper-release-tw-stale-1"
    case["idempotency_key"] = case_key
    case_source = InMemoryCaseSource({case_key: case}, {snap["snapshot_id"]: snap})
    root, pub_rows = _publish(tmp_path, rows=rows)
    out = tmp_path / "out.json"
    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=FakeSource(len(pub_rows), pub_rows),
            projection_root=root,
            case_source=case_source,
            expected_sha="deployed-sha",
            output=out,
            timeout_seconds=0.1,
            poll_seconds=0.01,
            case_key=case_key,
            now_dt=now_dt,
        )
    )
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "market_input_stale"
    assert "2026-10-08" in artifact["failure"]["message"]


def test_natural_probe_reports_last_natural_rejection_when_candidate_fails_stage1(tmp_path):
    # Candidate with non-approved artifact state fails stage 1 and reports artifact_not_approved
    snap, rows, case = _taiwan_snapshot_and_rows(with_evidence=True)
    case["artifact_state"] = "draft"
    case_key = "dev-paper-release-tw-draft-1"
    case["idempotency_key"] = case_key
    case_source = InMemoryCaseSource({case_key: case}, {snap["snapshot_id"]: snap})
    now_dt = datetime.fromisoformat("2026-10-10T04:00:00+00:00")
    root, pub_rows = _publish(tmp_path, rows=rows)
    out = tmp_path / "out.json"
    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=FakeSource(len(pub_rows), pub_rows),
            projection_root=root,
            case_source=case_source,
            expected_sha="deployed-sha",
            output=out,
            timeout_seconds=0.1,
            poll_seconds=0.01,
            case_key=case_key,
            now_dt=now_dt,
        )
    )
    assert code == 1
    assert artifact["outcome"] == "failed"
    assert artifact["failure"]["code"] == "artifact_not_approved"


def test_natural_probe_taiwan_weekend_original_time_passes_after_caller_repair(tmp_path):
    # Reproduces Root 38167902596: 10/8 event, 10/10 receipt, 10/11 original failure time.
    # The old caller flat age check rejected Taiwan with invalid_freshness (age <= 86400s)
    # even though canonical admission admitted the unchanged snapshot with governed calendar.
    from services.execution.market_snapshot_admission import admit_market_snapshot

    snap, rows, case = _taiwan_snapshot_and_rows(
        trade_date="2026-10-08",
        event_time="2026-10-08T05:30:00Z",
        observed_at="2026-10-10T03:12:18Z",
        signal_event_time_base="2026-10-11T19:53:0",
        with_evidence=True,
    )
    now_dt = datetime.fromisoformat("2026-10-11T19:53:07+00:00")

    # 1. Old caller rejection reproduction: age > 86400s
    t_sig = datetime.fromisoformat("2026-10-11T19:53:01+00:00")
    t_obs = datetime.fromisoformat("2026-10-10T03:12:18+00:00")
    assert (t_sig - t_obs).total_seconds() > 86400.0

    # 2. Existing canonical admission succeeds at original failure time
    decision = admit_market_snapshot(
        snap,
        expected_symbol="2330.TW",
        max_age_seconds=86400,
        now_iso=now_dt.isoformat(),
        calendar_evidence=snap["calendar_evidence"],
    )
    assert decision.admitted is True
    assert decision.reason_code is None

    # 3. Stage 1 candidate filter succeeds
    cands = probe._complete_candidates(rows, mode="natural", case=case, now_dt=now_dt)
    assert len(cands) == 1

    # 4. Stage 2 candidate validation succeeds with governed calendar
    probe._validate_natural_candidate(cands[0], case=case, now_dt=now_dt, snap=snap, require_snapshot=True)

    # 5. Full probe execution succeeds end-to-end
    case_key = "dev-paper-release-tw-root38167902596-pass"
    case["idempotency_key"] = case_key
    case_source = InMemoryCaseSource({case_key: case}, {snap["snapshot_id"]: snap})
    root, pub_rows = _publish(tmp_path, rows=rows)
    out = tmp_path / "out.json"
    code, artifact = asyncio.run(
        _execute_on_fake_clock(
            source=FakeSource(len(pub_rows), pub_rows),
            projection_root=root,
            case_source=case_source,
            expected_sha="deployed-sha",
            output=out,
            timeout_seconds=0.1,
            poll_seconds=0.01,
            case_key=case_key,
            now_dt=now_dt,
        )
    )
    assert code == 0
    assert artifact["outcome"] == "passed"


def test_natural_probe_non_taiwan_flat_age_check_preserved():
    # Non-Taiwan symbol must continue to enforce flat 24h refresh age limit
    snap, rows, case = _taiwan_snapshot_and_rows(
        trade_date="2026-10-08",
        event_time="2026-10-08T05:30:00Z",
        observed_at="2026-10-10T03:12:18Z",
        signal_event_time_base="2026-10-11T19:53:0",
        with_evidence=False,
    )
    for row in rows:
        p = row["payload"]
        if p.get("event_type") == "signal_generation":
            p["raw_symbol"] = "AAPL"
    case["source_snapshot"]["symbol"] = "AAPL"
    snap["symbol"] = "AAPL"

    now_dt = datetime.fromisoformat("2026-10-11T19:53:07+00:00")
    rejections = []
    cands = probe._complete_candidates(rows, mode="natural", case=case, now_dt=now_dt, rejections=rejections)
    assert len(cands) == 0
    assert len(rejections) == 1
    assert rejections[0].code == "invalid_freshness"
    assert "market input timestamps violate age <= 86400.0s" in rejections[0].safe_message

    cands_controlled = probe._complete_candidates(rows, mode="controlled-stimulus")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_controlled[0], case=case, now_dt=now_dt, snap=snap, require_snapshot=True)
    assert exc_info.value.code == "invalid_freshness"
    assert "market input timestamps violate age <= 86400.0s" in exc_info.value.safe_message


def test_natural_probe_taiwan_negatives_preserved():
    # 1. 14-day stale receipt ceiling
    snap_stale_14d, rows_stale_14d, case_stale_14d = _taiwan_snapshot_and_rows(
        trade_date="2026-09-20",
        event_time="2026-09-20T00:00:00Z",
        observed_at="2026-09-20T03:12:18Z",
        signal_event_time_base="2026-10-11T19:53:0",
        with_evidence=True,
    )
    now_dt = datetime.fromisoformat("2026-10-11T19:53:07+00:00")
    cands_14d = probe._complete_candidates(rows_stale_14d, mode="controlled-stimulus")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_14d[0], case=case_stale_14d, now_dt=now_dt, snap=snap_stale_14d, require_snapshot=True)
    assert exc_info.value.code == "market_input_stale_refresh"
    assert "maximum is 14 days" in exc_info.value.safe_message

    # 2. Post-new-session stale data
    snap_post_session, rows_post_session, case_post_session = _taiwan_snapshot_and_rows(
        trade_date="2026-10-08",
        event_time="2026-10-08T05:30:00Z",
        observed_at="2026-10-12T05:35:00Z",
        signal_event_time_base="2026-10-12T06:00:0",
        with_evidence=True,
    )
    now_dt_post = datetime.fromisoformat("2026-10-12T06:01:00+00:00")
    cands_post = probe._complete_candidates(rows_post_session, mode="controlled-stimulus")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_post[0], case=case_post_session, now_dt=now_dt_post, snap=snap_post_session, require_snapshot=True)
    assert exc_info.value.code == "market_input_stale"
    assert "a newer official Taiwan session closed" in exc_info.value.safe_message

    # 3. Unverified/tampered official calendar
    snap_tampered, rows_tampered, case_tampered = _taiwan_snapshot_and_rows(
        trade_date="2026-10-08",
        event_time="2026-10-08T05:30:00Z",
        observed_at="2026-10-10T03:12:18Z",
        signal_event_time_base="2026-10-11T19:53:0",
        with_evidence=True,
    )
    snap_tampered["calendar_evidence"]["checksum"] = "0" * 64
    cands_tampered = probe._complete_candidates(rows_tampered, mode="controlled-stimulus")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_tampered[0], case=case_tampered, now_dt=now_dt, snap=snap_tampered, require_snapshot=True)
    assert exc_info.value.code == "market_input_calendar_unverifiable"

    # 4. Future timestamps
    cands_future = probe._complete_candidates(rows_tampered, mode="controlled-stimulus")
    cands_future[0]["signal_provenance"]["market_input_event_time"] = "2026-10-15T00:00:00Z"
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_future[0], case=case_tampered, now_dt=now_dt, snap=snap_tampered, require_snapshot=True)
    assert exc_info.value.code == "invalid_freshness"
    assert "in the future" in exc_info.value.safe_message

    # 5. Incorrect snapshot checksum & snapshot ID mismatch
    snap_mismatch, rows_mismatch, case_mismatch = _taiwan_snapshot_and_rows(
        trade_date="2026-10-08",
        event_time="2026-10-08T05:30:00Z",
        observed_at="2026-10-10T03:12:18Z",
        signal_event_time_base="2026-10-11T19:53:0",
        with_evidence=True,
    )
    bad_snap_chk = dict(snap_mismatch, checksum="wrong-checksum-digest")
    cands_mismatch = probe._complete_candidates(rows_mismatch, mode="controlled-stimulus")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_mismatch[0], case=case_mismatch, now_dt=now_dt, snap=bad_snap_chk, require_snapshot=True)
    assert exc_info.value.code == "invalid_checksum"

    bad_snap_id = dict(snap_mismatch, snapshot_id="mss-000000000000000000000000")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_mismatch[0], case=case_mismatch, now_dt=now_dt, snap=bad_snap_id, require_snapshot=True)
    assert exc_info.value.code == "invalid_snapshot_id"

    # 6. Case/tenant mismatch
    bad_case_tenant = dict(case_mismatch, tenant_id="mismatched-tenant-id")
    with pytest.raises(probe.ProbeError) as exc_info:
        probe._validate_natural_candidate(cands_mismatch[0], case=bad_case_tenant, now_dt=now_dt, snap=snap_mismatch, require_snapshot=True)
    assert exc_info.value.code == "case_identity_mismatch"


def _sell_without_holdings_rejection_rows(
    *,
    reason: str = "sell_without_holdings",
) -> list[dict]:
    full_rows = _natural_lifecycle_rows()
    signal_row = json.loads(json.dumps(full_rows[0]))
    decision_row = json.loads(json.dumps(full_rows[1]))
    rejection_row = json.loads(json.dumps(full_rows[3]))
    rejection_event_id = "00000000-0000-0000-0000-000000000999"
    rejection_row["ingested_seq"] = 3
    rejection_row["event_id"] = rejection_event_id
    rejection_row["event_type"] = "order_rejection"
    event = rejection_row["payload"]
    event["event_id"] = rejection_event_id
    event["event_type"] = "order_rejection"
    event["sequence_no"] = 3
    event["causal_parent_id"] = decision_row["event_id"]
    event["broker_submission_status"] = reason
    event["submitted_to_broker"] = False
    event["metadata"] = {
        **dict(event.get("metadata") or {}),
        "sequence_no": 3,
        "causal_parent_id": decision_row["event_id"],
        "source_mode": "live",
        "reason": reason,
        "broker_submission_status": reason,
        "requested_quantity": 1.0,
        "holding_quantity": 0.0,
        "correlation_envelope": json.loads(
            json.dumps(decision_row["payload"]["correlation_envelope"])
        ),
    }
    for key in (
        "client_order_id",
        "order_id",
        "broker_order_id",
        "broker_trade_id",
        "ledger_entry_id",
        "reconciliation_id",
    ):
        event.pop(key, None)
        event["metadata"].pop(key, None)
    event["correlation_envelope"].update(
        {
            "event_id": rejection_event_id,
            "causation_event_id": decision_row["event_id"],
            "producer": "execution.paper_runtime",
            "producer_revision": 1,
        }
    )
    return [signal_row, decision_row, rejection_row]


def test_lifecycle_projector_classifies_sell_without_holdings_as_terminal_non_fill_with_no_unreconciled_order():
    from datetime import timedelta
    from services.trade_journey.materializer import TERMINAL_STATUSES
    from services.trade_journey.test_lifecycle_projector import _RecordingRelationalStore

    rows = _sell_without_holdings_rejection_rows(reason="sell_without_holdings")
    store = _RecordingRelationalStore()
    projector = LifecycleProjector(
        store,
        deployment_sha="deployed-sha",
        clock=lambda: "2026-08-22T00:00:00Z",
    )
    result = projector.project_records(
        rows,
        mode="live",
        source_high_watermark=len(rows),
    )
    assert result.accepted == 3
    assert result.quarantined == 0
    assert len(store.mutations) == 1
    mutation = store.mutations[-1]
    assert len(mutation.journeys) == 1
    journey_row = mutation.journeys[0]
    assert journey_row.is_terminal is True
    assert journey_row.status in TERMINAL_STATUSES
    assert journey_row.status == "failed"
    assert journey_row.status != "unreconciled"

    assert len(mutation.loop_runs) == 1
    loop_row = mutation.loop_runs[0]
    loop = loop_row.contract_payload
    assert loop_row.status == "failed"
    assert loop["status"] == "failed"
    assert loop["status"] != "unreconciled"
    assert loop["fill_event_count"] == 0
    assert loop["activePeriod"]["end"] is not None
    assert journey_row.stage_coverage["order_submission"]["status"] == "failed"

    rejection_stages = [
        stage.contract_fields
        for stage in mutation.stages
        if stage.stage_name == "order_submission"
    ]
    assert len(rejection_stages) == 1
    assert rejection_stages[0]["stage_status"] == "failed"
    assert rejection_stages[0]["reason_code"] == "sell_without_holdings"

    # Past the reconciliation deadline,JourneyMaterializer still keeps it terminal non-fill, never 'unreconciled'
    late_materializer = JourneyMaterializer(
        as_of=datetime(2026, 8, 22, tzinfo=timezone.utc) + timedelta(days=10)
    )
    late_materializer.rebuild([s.contract_fields for s in mutation.stages])
    late_proj = late_materializer.get(
        journey_row.journey_id,
        tenant_id=journey_row.tenant_id,
        environment=journey_row.environment,
    )
    assert late_proj is not None
    assert late_proj.snapshot["status"] == "failed"
    assert late_proj.snapshot["status"] != "unreconciled"


def test_probe_accepts_sell_without_holdings_order_rejection_chain(tmp_path):
    rows = _sell_without_holdings_rejection_rows(reason="sell_without_holdings")
    root, _ = _publish(tmp_path, rows=rows)
    gen_dir = (root / "current").resolve(strict=True)
    journeys = json.loads((gen_dir / "trade_journey_events.json").read_text(encoding="utf-8"))
    for ev in journeys["events"]:
        if ev.get("stage") == "order_submission":
            ev["stage_status"] = "rejected"
            ev["reason_code"] = "sell_without_holdings"
    loops = json.loads((gen_dir / "loop_runs.json").read_text(encoding="utf-8"))
    for rec in loops["records"].values():
        rec["status"] = "failed"
        rec["is_terminal"] = True
        rec["fill_event_count"] = 0
    manifest = json.loads((gen_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["journey_sha256"] = _fingerprint(journeys)
    manifest["loop_runs_sha256"] = _fingerprint(loops)
    (gen_dir / "trade_journey_events.json").write_text(json.dumps(journeys), encoding="utf-8")
    (gen_dir / "loop_runs.json").write_text(json.dumps(loops), encoding="utf-8")
    (gen_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert [ev["event_type"] for ev in artifact["proof"]["events"]] == [
        "signal_generation",
        "trade_decision",
        "order_rejection",
    ]
    assert artifact["proof"]["projection"]["loop_status"] == "failed"


def test_probe_rejects_other_order_rejection_reasons(tmp_path):
    rows = _sell_without_holdings_rejection_rows(reason="tw_broker_error")
    root, _ = _publish(tmp_path, rows=rows)

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "no_complete_paper_aggregate"







def _terminal_rows(event_type: str, *, reason: str | None = None, metadata: dict | None = None) -> list[dict]:
    """Real three-event terminal chain (signal, decision, terminal) for one outcome."""
    rows = _sell_without_holdings_rejection_rows(reason=reason or "sell_without_holdings")
    terminal = rows[2]
    terminal["event_type"] = event_type
    payload = terminal["payload"]
    payload["event_type"] = event_type
    meta = payload["metadata"]
    if event_type != "order_rejection":
        for key in ("reason", "holding_quantity", "requested_quantity"):
            meta.pop(key, None)
        payload.pop("broker_submission_status", None)
        meta.pop("broker_submission_status", None)
    meta.update(metadata or {})
    return rows


def _rewrite_generation(tmp_path, rows, *, stage_status: str, loop_status: str, reason_code: str | None):
    root, _ = _publish(tmp_path, rows=rows)
    gen_dir = (root / "current").resolve(strict=True)
    journeys = json.loads((gen_dir / "trade_journey_events.json").read_text(encoding="utf-8"))
    for ev in journeys["events"]:
        if ev.get("stage") == "order_submission":
            ev["stage_status"] = stage_status
            if reason_code:
                ev["reason_code"] = reason_code
    loops = json.loads((gen_dir / "loop_runs.json").read_text(encoding="utf-8"))
    for rec in loops["records"].values():
        rec["status"] = loop_status
        rec["is_terminal"] = True
        rec["fill_event_count"] = 0
    manifest = json.loads((gen_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["journey_sha256"] = _fingerprint(journeys)
    manifest["loop_runs_sha256"] = _fingerprint(loops)
    (gen_dir / "trade_journey_events.json").write_text(json.dumps(journeys), encoding="utf-8")
    (gen_dir / "loop_runs.json").write_text(json.dumps(loops), encoding="utf-8")
    (gen_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "reason",
    [
        "leverage_limit",
        "gross_limit",
        "net_limit",
        "asset_class_not_allowed",
        "insufficient_initial_margin",
        "price_stale",
        "instrument_not_in_candidates",
    ],
)
def test_probe_accepts_every_risk_gate_order_rejection_chain(tmp_path, reason):
    """INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 (AC 6)."""
    rows = _terminal_rows(
        "order_rejection",
        reason=reason,
        metadata={"instrument_id": "ssf:QFF:202611", "risk_status": "rejected"},
    )
    root = _rewrite_generation(tmp_path, rows, stage_status="rejected", loop_status="failed", reason_code=reason)

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert [ev["event_type"] for ev in artifact["proof"]["events"]][-1] == "order_rejection"
    assert artifact["proof"]["events"][-1]["rejection_reason"] == reason
    assert artifact["proof"]["projection"]["loop_status"] == "failed"


def test_probe_accepts_recorded_no_trade_chain(tmp_path):
    rows = _terminal_rows(
        "paper_order_simulated",
        metadata={
            "noop_reason": "already_at_target",
            "decision_status": "no_order",
            "order_status": "not_submitted",
            "broker_submission_status": "not_submitted_signal_noop",
        },
    )
    root = _rewrite_generation(tmp_path, rows, stage_status="skipped", loop_status="no_order", reason_code="already_at_target")

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert [ev["event_type"] for ev in artifact["proof"]["events"]] == [
        "signal_generation",
        "trade_decision",
        "paper_order_simulated",
    ]
    assert artifact["proof"]["projection"]["loop_status"] == "no_order"


def test_probe_rejects_paper_order_simulated_without_no_trade_evidence(tmp_path):
    rows = _terminal_rows("paper_order_simulated")
    root = _rewrite_generation(tmp_path, rows, stage_status="skipped", loop_status="no_order", reason_code=None)

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "no_complete_paper_aggregate"


def test_probe_accepts_paper_futures_settled_terminal(tmp_path):
    rows = _terminal_rows(
        "paper_futures_settled",
        metadata={
            "instrument_id": "ssf:QFF:202611",
            "kind": "stock_future",
            "multiplier": 100.0,
            "final_settlement_price": 2310.0,
            "order_status": "not_submitted",
            "decision_status": "no_order",
            "broker_submission_status": "not_submitted_expiry_settlement",
        },
    )
    root = _rewrite_generation(tmp_path, rows, stage_status="skipped", loop_status="no_order", reason_code=None)

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 0
    assert artifact["outcome"] == "passed"
    assert artifact["proof"]["events"][-1]["event_type"] == "paper_futures_settled"


def test_probe_rejection_loop_must_stay_failed_even_for_gate_reasons(tmp_path):
    rows = _terminal_rows("order_rejection", reason="leverage_limit")
    root = _rewrite_generation(tmp_path, rows, stage_status="rejected", loop_status="no_order", reason_code="leverage_limit")

    code, artifact = _execute(tmp_path, root=root, rows=rows)

    assert code == 1
    assert artifact["failure"]["code"] == "loop_run_not_terminal"


def test_gate_rejection_reason_sets_are_identical_across_probes_and_persona_validation():
    """The dev probe, hosted probe/stimulus and persona validation share one closed set."""
    from scripts import probe_dev_runtime_paper_lifecycle as dev_probe
    from services.persona import agent_usability_validation, remaining_gap_validation
    from services.trade_journey import hosted_lifecycle_stimulus

    expected = {
        "sell_without_holdings",
        "leverage_limit",
        "gross_limit",
        "net_limit",
        "asset_class_not_allowed",
        "insufficient_initial_margin",
        "price_stale",
        "instrument_not_in_candidates",
    }
    assert set(probe.PAPER_GATE_REJECTION_REASONS) == expected
    assert set(dev_probe.GATE_REJECTION_REASONS) == expected
    assert set(agent_usability_validation.PAPER_GATE_REJECTION_REASONS) == expected
    assert set(remaining_gap_validation.PAPER_GATE_REJECTION_REASONS) == expected
    assert hosted_lifecycle_stimulus.PAPER_GATE_REJECTION_REASONS is probe.PAPER_GATE_REJECTION_REASONS
    # A broker error is never a gate terminal.
    assert "tw_broker_error" not in expected
