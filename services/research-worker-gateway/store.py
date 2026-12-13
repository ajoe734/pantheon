from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _quote_pg_identifier(identifier: str) -> str:
    parts = identifier.split(".")
    if not parts or any(_PG_IDENTIFIER_RE.fullmatch(part) is None for part in parts):
        raise ValueError(f"Invalid Postgres identifier: {identifier}")
    return ".".join(f'"{part}"' for part in parts)


class PostgresWorkerEventStore:
    def __init__(self, dsn: str, table: str = "research_worker_gateway.worker_events", bootstrap: bool = True) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required")
        self.dsn = dsn
        self.table = _quote_pg_identifier(table)
        self.schema = table.split(".", 1)[0] if "." in table else ""
        if bootstrap:
            self.bootstrap()

    def _connect(self):
        try:
            import psycopg  # type: ignore[import]
        except ImportError as exc:
            raise RuntimeError("psycopg is required when RESEARCH_WORKER_GATEWAY_EVENT_STORE_BACKEND=postgres") from exc
        return psycopg.connect(self.dsn)

    def bootstrap(self) -> None:
        with self._connect() as conn:
            if self.schema:
                conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_pg_identifier(self.schema)}")
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.table} (
                    append_id BIGSERIAL PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    job_id TEXT,
                    event_type TEXT,
                    sequence_number INTEGER,
                    emitted_at TEXT,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )

    def append_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        record = json.loads(json.dumps(event))
        event_id = str(record.get("event_id") or "").strip()
        if not event_id:
            raise ValueError("event_id is required")
        with self._connect() as conn:
            conn.execute(
                f"""
                INSERT INTO {self.table}
                    (event_id, job_id, event_type, sequence_number, emitted_at, payload)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (event_id) DO NOTHING
                """,
                (
                    event_id,
                    record.get("job_id"),
                    record.get("event_type"),
                    record.get("sequence_number"),
                    record.get("emitted_at") or record.get("created_at"),
                    json.dumps(record, ensure_ascii=True, sort_keys=True),
                ),
            )
        return record

    def list_events(self, job_id: str | None = None) -> List[Dict[str, Any]]:
        params: tuple[Any, ...] = ()
        where = ""
        if job_id is not None:
            where = "WHERE job_id = %s"
            params = (job_id,)
        with self._connect() as conn:
            cursor = conn.execute(f"SELECT payload FROM {self.table} {where} ORDER BY append_id ASC", params)
            rows = cursor.fetchall()
        records: List[Dict[str, Any]] = []
        for row in rows:
            payload = row[0] if isinstance(row, tuple) else row.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict):
                records.append(payload)
        return records


_TERMINAL_JOB_STATUSES = frozenset(
    {"completed", "complete", "succeeded", "success", "failed", "canceled", "cancelled", "rejected", "expired", "error", "timeout", "timed_out"}
)


def _cap_from_env(env_name: str, default: int) -> int:
    try:
        value = int(os.getenv(env_name, str(default)))
    except ValueError:
        return default
    return value if value >= 1 else default


def _record_stamp(record: Dict[str, Any]) -> str:
    return str(record.get("updated_at") or record.get("completed_at") or record.get("created_at") or "")


class ResearchWorkerGatewayStore:
    def __init__(self, data_dir: str | Path, event_store: PostgresWorkerEventStore | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_path = self.data_dir / "worker_jobs.json"
        self.events_path = self.data_dir / "worker_events.jsonl"
        self.outputs_path = self.data_dir / "worker_outputs.json"
        self.event_store = event_store
        self._lock = threading.RLock()
        # Runtime budget: bounded counts; oldest terminal jobs (and their outputs) pruned on write.
        self.max_jobs = _cap_from_env("RESEARCH_WORKER_GATEWAY_MAX_STORED_JOBS", 500)
        self.max_outputs = _cap_from_env("RESEARCH_WORKER_GATEWAY_MAX_STORED_OUTPUTS", 500)

    def _prune_jobs(self, jobs: Dict[str, Dict[str, Any]]) -> List[str]:
        overflow = len(jobs) - self.max_jobs
        if overflow <= 0:
            return []
        terminal = [
            (job_id, job) for job_id, job in jobs.items()
            if str(job.get("status") or "").strip().lower() in _TERMINAL_JOB_STATUSES
        ]
        dropped = [jid for jid, _ in sorted(terminal, key=lambda it: (_record_stamp(it[1]), it[0]))[:overflow]]
        for jid in dropped:
            jobs.pop(jid, None)
        return dropped

    def _prune_outputs(self, outputs: Dict[str, Dict[str, Any]], dropped_job_ids: List[str] | None = None) -> None:
        if dropped_job_ids:
            gone = set(dropped_job_ids)
            for oid in [o for o, rec in outputs.items() if rec.get("job_id") in gone]:
                outputs.pop(oid, None)
        overflow = len(outputs) - self.max_outputs
        if overflow > 0:
            for oid, _ in sorted(outputs.items(), key=lambda it: (_record_stamp(it[1]), it[0]))[:overflow]:
                outputs.pop(oid, None)

    def _read_map(self, path: Path) -> Dict[str, Dict[str, Any]]:
        if not path.exists():
            return {}
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return {}
        payload = json.loads(text)
        if not isinstance(payload, dict):
            return {}
        return {str(key): value for key, value in payload.items() if isinstance(value, dict)}

    def _write_map(self, path: Path, payload: Dict[str, Dict[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, indent=2, ensure_ascii=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._read_map(self.jobs_path).values())

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._read_map(self.jobs_path).get(job_id)

    def put_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_id = str(job.get("job_id") or job.get("id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        with self._lock:
            job["id"] = job_id
            job["job_id"] = job_id
            jobs = self._read_map(self.jobs_path)
            stored = json.loads(json.dumps(job))
            jobs[job_id] = stored
            dropped = self._prune_jobs(jobs)
            self._write_map(self.jobs_path, jobs)
            if dropped and self.outputs_path.exists():
                outputs = self._read_map(self.outputs_path)
                self._prune_outputs(outputs, dropped)
                self._write_map(self.outputs_path, outputs)
            return json.loads(json.dumps(stored))

    def update_job(
        self,
        job_id: str,
        mutator: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
    ) -> Optional[Dict[str, Any]]:
        """Atomically read-modify-write one job under the store lock."""
        with self._lock:
            jobs = self._read_map(self.jobs_path)
            existing = jobs.get(job_id)
            if existing is None:
                return None
            working = json.loads(json.dumps(existing))
            result = mutator(working)
            updated = working if result is None else result
            updated["id"] = job_id
            updated["job_id"] = job_id
            serialized_updated = json.loads(json.dumps(updated))
            if serialized_updated != existing:
                jobs[job_id] = serialized_updated
                dropped = self._prune_jobs(jobs)
                self._write_map(self.jobs_path, jobs)
                if dropped and self.outputs_path.exists():
                    outputs = self._read_map(self.outputs_path)
                    self._prune_outputs(outputs, dropped)
                    self._write_map(self.outputs_path, outputs)
            return json.loads(json.dumps(serialized_updated))

    def append_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        if self.event_store is not None:
            return self.event_store.append_event(event)
        record = json.loads(json.dumps(event))
        if not str(record.get("event_id") or "").strip():
            raise ValueError("event_id is required")
        with self._lock:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=True, sort_keys=True))
                handle.write("\n")
                handle.flush()
        return record

    def list_events(self, job_id: str | None = None) -> List[Dict[str, Any]]:
        if self.event_store is not None:
            return self.event_store.list_events(job_id)
        with self._lock:
            if not self.events_path.exists():
                return []
            lines = self.events_path.read_text(encoding="utf-8").splitlines()
        records: List[Dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            payload = json.loads(line)
            if isinstance(payload, dict):
                records.append(payload)
        if job_id is not None:
            records = [record for record in records if record.get("job_id") == job_id]
        return records

    def put_output(self, output: Dict[str, Any]) -> Dict[str, Any]:
        output_id = str(output.get("output_id") or output.get("id") or "").strip()
        if not output_id:
            raise ValueError("output_id is required")
        with self._lock:
            output["id"] = output_id
            output["output_id"] = output_id
            outputs = self._read_map(self.outputs_path)
            stored = json.loads(json.dumps(output))
            outputs[output_id] = stored
            self._prune_outputs(outputs)
            self._write_map(self.outputs_path, outputs)
            return json.loads(json.dumps(stored))

    def list_outputs(self, job_id: str | None = None) -> List[Dict[str, Any]]:
        with self._lock:
            outputs = list(self._read_map(self.outputs_path).values())
        if job_id is not None:
            outputs = [output for output in outputs if output.get("job_id") == job_id]
        return outputs


def build_research_worker_gateway_store(data_dir: str | Path) -> ResearchWorkerGatewayStore:
    backend = os.getenv("RESEARCH_WORKER_GATEWAY_EVENT_STORE_BACKEND", "jsonl").strip().lower()
    if backend in ("", "jsonl"):
        return ResearchWorkerGatewayStore(data_dir)
    if backend != "postgres":
        raise ValueError("RESEARCH_WORKER_GATEWAY_EVENT_STORE_BACKEND must be jsonl or postgres")

    dsn = os.getenv("RESEARCH_WORKER_GATEWAY_EVENT_STORE_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError("RESEARCH_WORKER_GATEWAY_EVENT_STORE_DSN or DATABASE_URL is required for Postgres event store")
    table = os.getenv("RESEARCH_WORKER_GATEWAY_EVENT_STORE_TABLE", "research_worker_gateway.worker_events")
    bootstrap = os.getenv("RESEARCH_WORKER_GATEWAY_EVENT_STORE_BOOTSTRAP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    return ResearchWorkerGatewayStore(
        data_dir,
        event_store=PostgresWorkerEventStore(dsn=dsn, table=table, bootstrap=bootstrap),
    )
