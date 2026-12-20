"""search-svc applies its own retrieval schema at start (real PostgreSQL + pgvector).

Incident: #8778 added ``superseded_by`` and ``idx_search_retrieval_page_dedupe_key`` to
sql/retrieval_index.sql, but that file only ran at initdb or a manual rebuild, so a hosted database
created earlier lacked the column and every index refresh failed with UndefinedColumn. These tests
start the service against a table built from the schema file as it was before #8778
(git ce7e652e7a^1) holding the real cmoney 2330 row ids from that incident.

A throwaway ``pgvector/pgvector:pg16`` container (labelled via scripts.disposable_container) is
used and tests skip when Docker is unavailable.
"""

from __future__ import annotations

import subprocess
import threading
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from services.knowledge.evidence import JsonlEvidenceRepository
from services.search import main as search_main
from services.search.pg_retrieval import PostgresRetrievalBackend
from services.search.tests.test_index_one_active_row_per_page import (  # noqa: F401 - fixtures + real row shapes
    CMONEY_KEY,
    CMONEY_PIT,
    CMONEY_ROWS,
    _CountingEmbedder,
    _jieba_dictionary,
    _populate_cmoney_repo,
    dsn,
)

ROOT = Path(__file__).resolve().parents[3]
SCHEMA_FILE = ROOT / "services/search/sql/retrieval_index.sql"
PAGE_INDEX = "idx_search_retrieval_page_dedupe_key"
# The statements #8778 (ce7e652e7a) added; removing exactly them yields the pre-#8778 file.
POST_8778_BLOCK = """-- One active row per page (news, social, paper): an older capture of the same
-- metadata.source_dedupe_key is deactivated, loses its embedding and points at the kept row.
ALTER TABLE search_retrieval_index ADD COLUMN IF NOT EXISTS superseded_by VARCHAR(128);
CREATE INDEX IF NOT EXISTS idx_search_retrieval_page_dedupe_key
    ON search_retrieval_index (tenant_id, is_active, (NULLIF(btrim(metadata ->> 'source_dedupe_key'), '')))
    WHERE source_type IN ('news', 'social', 'paper')
      AND NULLIF(btrim(metadata ->> 'source_dedupe_key'), '') IS NOT NULL;

"""
POST_REPLAY_CONTEXT_BLOCK = """

-- Signed replay context receipt bound 1:1 to query_log_id in the same INSERT transaction.
-- NULL on historical rows and when no replay signing key is configured; bounded to 8 KiB.
ALTER TABLE retrieval_query_log ADD COLUMN IF NOT EXISTS replay_context JSONB;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'retrieval_query_log'::regclass
          AND conname = 'chk_retrieval_query_log_replay_context_bounded'
    ) THEN
        ALTER TABLE retrieval_query_log
            ADD CONSTRAINT chk_retrieval_query_log_replay_context_bounded
            CHECK (
                replay_context IS NULL
                OR (
                    jsonb_typeof(replay_context) = 'object'
                    AND octet_length(replay_context::text) <= 8192
                    AND replay_context ->> 'query_log_id' = query_log_id::text
                )
            );
    END IF;
END $$;"""


def _pre_8778_schema() -> str:
    current = SCHEMA_FILE.read_text(encoding="utf-8")
    assert POST_8778_BLOCK in current, "schema file no longer contains the #8778 block verbatim"
    assert POST_REPLAY_CONTEXT_BLOCK in current, "schema file no longer contains the replay_context block verbatim"
    return current.replace(POST_8778_BLOCK, "").replace(POST_REPLAY_CONTEXT_BLOCK, "")


def test_pre_8778_fixture_is_the_real_historical_file():
    shown = subprocess.run(
        ["git", "show", "ce7e652e7a^1:services/search/sql/retrieval_index.sql"],
        cwd=ROOT, capture_output=True, text=True,
    )
    if shown.returncode != 0:
        pytest.skip("git history for ce7e652e7a not available (shallow checkout)")
    assert _pre_8778_schema() == shown.stdout


def _db_url(base: str, name: str) -> str:
    return base.rsplit("/", 1)[0] + "/" + name


@pytest.fixture()
def old_db(dsn):
    """A fresh database holding the pre-#8778 table and three real cmoney rows."""
    name = f"schema_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = _db_url(dsn, name)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(_pre_8778_schema())
        conn.execute("SET row_security = off")
        vec = "[" + ",".join(["0.5"] * 1024) + "]"
        for row_id, event_time in CMONEY_ROWS:
            conn.execute(
                "INSERT INTO search_retrieval_index (id, tenant_id, source_type, record_kind, title, search_text, "
                "lexical_text, event_time, embedding, metadata, content_ref) "
                "VALUES (%s,'default','social','knowledge_object',%s,%s,%s,%s::timestamptz,%s::vector,"
                "jsonb_build_object('tenant_id','default','source_dedupe_key',%s::text,'pit',%s::jsonb),%s)",
                (row_id, f"cmoney {row_id}", f"台積電 2330 討論 {row_id}", f"台積電 2330 討論 {row_id}", event_time, vec,
                 CMONEY_KEY, '{"event_time": "2026-11-12T06:18:44Z", "available_time": "2026-11-12T06:18:44Z"}',
                 f"https://www.cmoney.tw/forum/stock/2330#{row_id[-12:]}"),
            )
    yield url
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _backend(url: str) -> PostgresRetrievalBackend:
    return PostgresRetrievalBackend(dsn=url, embedding_engine=_CountingEmbedder())


def _app(backend, tmp_path: Path, repo=None):
    return search_main.create_app(
        index_store_path=tmp_path / "index.jsonl",
        evidence_store_path=tmp_path / "evidence.jsonl",
        materialize_store_path=tmp_path / "materialize.jsonl",
        pipeline_store_path=tmp_path / "pipeline.jsonl",
        retrieval_backend=backend,
        evidence_repository=repo,
        durable_index_only=True,
    )


def _schema_facts(url: str) -> dict:
    with psycopg.connect(url, autocommit=True) as conn:
        column = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name='search_retrieval_index' "
            "AND column_name='superseded_by'"
        ).fetchone()
        index = conn.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = %s",
            (PAGE_INDEX,),
        ).fetchone()
    return {"column": column is not None, "index_valid": None if index is None else index[0]}


def test_start_adds_superseded_by_to_a_pre_8778_table_and_refresh_writes_it(old_db, tmp_path, caplog):
    assert _schema_facts(old_db) == {"column": False, "index_valid": None}
    with psycopg.connect(old_db, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        before = conn.execute("SELECT id, event_time, embedding IS NOT NULL FROM search_retrieval_index ORDER BY id").fetchall()
        conn.execute(
            "INSERT INTO retrieval_query_log "
            "(query_log_id, tenant_id, persona_id, workspace_id, persona_private, request_id, query_text, "
            "retrieval_mode, model_name, latency_ms) "
            "VALUES ('00000000-0000-0000-0000-000000000099'::uuid, 'default', 'owner', 'w1', TRUE, "
            "'pre-upgrade-req', '歷史查詢', 'hybrid', 'legacy-model', 2.5)"
        )
        qlog_before = conn.execute(
            "SELECT query_log_id::text, request_id, query_text FROM retrieval_query_log ORDER BY query_log_id"
        ).fetchall()
    assert len(before) == 3
    assert len(qlog_before) == 1

    repo = JsonlEvidenceRepository(tmp_path / "evidence.jsonl")
    _populate_cmoney_repo(repo)
    with caplog.at_level("INFO", logger="uvicorn.error"):
        client = TestClient(_app(_backend(old_db), tmp_path, repo))
    assert any("search retrieval schema step completed: applied" in r.getMessage() for r in caplog.records)

    assert _schema_facts(old_db) == {"column": True, "index_valid": True}
    with psycopg.connect(old_db, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        replay_col = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name='retrieval_query_log' "
            "AND column_name='replay_context'"
        ).fetchone()
        replay_chk = conn.execute(
            "SELECT 1 FROM pg_constraint WHERE conrelid = 'retrieval_query_log'::regclass "
            "AND conname = 'chk_retrieval_query_log_replay_context_bounded'"
        ).fetchone()
        qlog_after = conn.execute(
            "SELECT query_log_id::text, request_id, query_text, replay_context FROM retrieval_query_log ORDER BY query_log_id"
        ).fetchall()
    assert replay_col is not None and replay_chk is not None
    assert qlog_after == [(*qlog_before[0], None)], "historical query log rows are preserved with NULL replay_context"
    assert client.get("/readyz").status_code == 200
    with psycopg.connect(old_db, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        after = conn.execute("SELECT id, event_time, embedding IS NOT NULL FROM search_retrieval_index ORDER BY id").fetchall()
    assert after == before, "existing rows are untouched by the start"

    refreshed = client.post("/api/search/index/refresh", json={"triggered_by": "schema_on_start_test", "force_full": True})
    assert refreshed.status_code == 200, refreshed.text
    with psycopg.connect(old_db, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        rows = conn.execute(
            "SELECT id, is_active, superseded_by, embedding IS NOT NULL FROM search_retrieval_index ORDER BY id"
        ).fetchall()
    kept = CMONEY_ROWS[0][0]
    by_id = {r[0]: r for r in rows}
    assert by_id[kept][1:] == (True, None, True)
    for older, _ in CMONEY_ROWS[1:]:
        assert by_id[older][1:] == (False, kept, False), "refresh wrote superseded_by on the older captures"


def test_second_start_on_a_current_schema_writes_nothing_and_takes_no_lock(old_db, tmp_path, caplog):
    backend = _backend(old_db)
    assert backend.setup_schema(skip_if_current=True) is True  # first start applies
    with psycopg.connect(old_db, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        conn.execute(
            "INSERT INTO retrieval_query_log "
            "(query_log_id, tenant_id, persona_id, workspace_id, persona_private, request_id, query_text, "
            "retrieval_mode, model_name, latency_ms) "
            "VALUES ('00000000-0000-0000-0000-000000000098'::uuid, 'default', 'owner', 'w1', TRUE, "
            "'second-start-req', '歷史查詢', 'hybrid', 'legacy-model', 1.5)"
        )

    def snapshot():
        with psycopg.connect(old_db, autocommit=True) as conn:
            conn.execute("SET row_security = off")
            idx_rows = conn.execute(
                "SELECT id, xmin::text, updated_at FROM search_retrieval_index ORDER BY id"
            ).fetchall()
            qlog_rows = conn.execute(
                "SELECT query_log_id::text, xmin::text, replay_context FROM retrieval_query_log ORDER BY query_log_id"
            ).fetchall()
            return idx_rows, qlog_rows

    rows_before = snapshot()
    assert len(rows_before[1]) == 1
    # A writer keeps ROW EXCLUSIVE open for the whole second start: a start that took a conflicting
    # table lock (ALTER TABLE, CREATE INDEX, POLICY) would hit lock_timeout and report not ready.
    writer = psycopg.connect(old_db, autocommit=False)
    writer.execute("SET row_security = off")
    writer.execute("LOCK TABLE search_retrieval_index IN ROW EXCLUSIVE MODE")
    writer.execute("LOCK TABLE retrieval_query_log IN ROW EXCLUSIVE MODE")
    with psycopg.connect(old_db, autocommit=True) as conn:
        conn.execute("ALTER DATABASE CURRENT_DATABASE SET lock_timeout = '5s'".replace("CURRENT_DATABASE", f'"{conn.info.dbname}"'))
    try:
        with caplog.at_level("INFO", logger="uvicorn.error"):
            client = TestClient(_app(_backend(old_db), tmp_path))
        assert any("already current (no DDL)" in r.getMessage() for r in caplog.records)
        assert client.get("/readyz").status_code == 200
    finally:
        writer.rollback()
        writer.close()
    rows_after = snapshot()
    assert rows_after == rows_before, "no row was written (xmin and updated_at unchanged)"


def test_two_concurrent_starts_serialize_on_the_advisory_lock(old_db):
    results, errors = [], []

    def start():
        try:
            results.append(_backend(old_db).setup_schema(skip_if_current=True))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    assert sorted(results) == [False, False, False, True], "exactly one start applied; the rest saw it current"
    assert _schema_facts(old_db) == {"column": True, "index_valid": True}


def test_schema_change_is_reapplied_and_rebuild_path_still_applies_unconditionally(old_db, tmp_path):
    backend = _backend(old_db)
    assert backend.setup_schema(skip_if_current=True) is True
    assert backend.setup_schema(skip_if_current=True) is False
    assert backend.setup_schema() is True, "rebuild_index keeps applying the file every time"
    extended = SCHEMA_FILE.read_text(encoding="utf-8") + "\nALTER TABLE search_retrieval_index ADD COLUMN IF NOT EXISTS probe_col INT;\n"
    custom = tmp_path / "extended.sql"
    custom.write_text(extended, encoding="utf-8")
    try:
        assert backend.setup_schema(str(custom), skip_if_current=True) is True, "a changed schema file is applied"
        assert backend.setup_schema(str(custom), skip_if_current=True) is False
    finally:
        pass


def test_failed_schema_step_reports_not_ready_with_the_error_and_serves_nothing(old_db, tmp_path):
    # A real PostgreSQL error inside the step (the second ALTER hits the column the first one added).
    class Failing(PostgresRetrievalBackend):
        def setup_schema(self, schema_file=None, *, skip_if_current=False):
            with self._get_connection(schema_admin=True) as conn:
                conn.execute("ALTER TABLE search_retrieval_index ADD COLUMN superseded_by VARCHAR(128)")
                conn.execute("ALTER TABLE search_retrieval_index ADD COLUMN superseded_by VARCHAR(128)")

    client = TestClient(_app(Failing(dsn=old_db, embedding_engine=_CountingEmbedder()), tmp_path))
    ready = client.get("/readyz")
    assert ready.status_code == 503
    retrieval = ready.json()["dependencies"]["retrieval"]
    assert retrieval["reason"] == "retrieval_schema_unavailable"
    assert "DuplicateColumn" in retrieval["error"] and "superseded_by" in retrieval["error"]
    for method, path in (
        ("post", "/api/search/index/refresh"),
        ("post", "/api/search/query"),
        ("post", "/api/search/v2/query"),
        ("post", "/api/search/index/materialize"),
        ("get", "/api/search/index/status"),
    ):
        response = getattr(client, method)(path, **({"json": {"query": "x"}} if method == "post" else {}))
        assert response.status_code == 503, (path, response.text)
        assert response.json()["detail"]["reason"] == "retrieval_schema_unavailable"
    with psycopg.connect(old_db, autocommit=True) as conn:
        assert conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name='search_retrieval_index' AND column_name='superseded_by'"
        ).fetchone() is None, "the failed step left no half-applied column"


def test_failed_step_recovers_when_the_database_comes_back_without_a_restart(old_db, tmp_path, monkeypatch):
    monkeypatch.setattr(search_main, "SCHEMA_RETRY_INTERVAL_SECONDS", 0.0)
    flaky = _backend(old_db)
    real = flaky.setup_schema
    calls = []

    def setup(schema_file=None, *, skip_if_current=False):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("retrieval-postgres not accepting connections")
        return real(schema_file, skip_if_current=skip_if_current)

    flaky.setup_schema = setup
    client = TestClient(_app(flaky, tmp_path))
    assert client.post("/api/search/index/refresh", json={}).status_code == 503
    assert client.get("/readyz").status_code == 200
    assert len(calls) == 2
    assert _schema_facts(old_db) == {"column": True, "index_valid": True}


def test_first_run_on_an_up_to_date_unmarked_database_is_idempotent(dsn, tmp_path):
    """Hosted dev after the manual repair: columns exist, no marker yet. The first start must not fail."""
    name = f"schema_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = _db_url(dsn, name)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(SCHEMA_FILE.read_text(encoding="utf-8"))  # what docker-entrypoint-initdb.d does
        client = TestClient(_app(_backend(url), tmp_path))
        assert client.get("/readyz").status_code == 200
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
