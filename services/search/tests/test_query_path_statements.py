"""The Search query path must not aggregate or list the evidence table (SEARCH-QUERY-NO-FULL-TABLE-SUMMARY-20261210).

Measured on hosted dev on 2026-12-10: every query paid two aggregates over JSON payloads
(source_watermarks over 88,517 source_record rows, knowledge_object_index_summary over 98,762
knowledge_object rows), about 8-10 s, while the case-file client gives up after 8 s.

Nothing here asserts elapsed time. The statement test records every SQL statement the Postgres evidence
repository receives during one query and allows only point reads by record id; the refill tests use an
injected clock; the hosted-shape rows are the research rows the case files actually read
(collector_public_web licence, research access scope, news/social entitlement tags).
"""
from __future__ import annotations

import io
import json
from typing import Any, Sequence
from unittest.mock import Mock
from urllib.error import HTTPError

import psycopg
import pytest
from fastapi.testclient import TestClient

from services.knowledge import case_file as cf
from services.knowledge.evidence import InMemoryEvidenceRepository
from services.search import pg_retrieval, pg_store
from services.search.filters import (
    INDEX_WRITE_STATEMENT_TIMEOUT_MS,
    QUERY_READ_STATEMENT_TIMEOUT_MS,
    SearchAccessContext,
    SearchCapabilityUnavailableError,
    SearchFilters,
    SearchRequest,
)
from services.search.gateway import SearchGateway
from services.search.main import JsonlMaterializedIndexStore, create_app
from services.search.pg_retrieval import RetrievalHitItem
from services.search.tests.test_e2e_eligibility_before_rank import _seed_doc
from services.search.tests.test_index_one_active_row_per_page import _CountingEmbedder
from services.search.tests.test_index_one_active_row_per_page import dsn as pgvector_dsn  # noqa: F401 - fixture

TENANT = "tenant-dev"
LICENSE_BODY = {"redistribution_allowed": False, "attribution_required": True, "attribution": "public web collector"}
SENTENCE = "鴻海（2317）近期營收、股價動能與下跌風險"
# (id, source_type, title, entitlement tag): titles are the real research-row shapes behind the case files.
ROWS = (
    ("social-2317-rev", "social", "[情報] 2317 鴻海 115年11月營收", "social-research"),
    ("news-2317-1", "news", "鴻海11月營收年增 AI伺服器出貨動能強", "news-research"),
    ("news-2330-1", "news", "台積電法說會 資本支出上修", "news-research"),
    ("paper-mom-1", "paper", "Returns to Buying Winners and Selling Losers", "paper-research"),
)


def _seeded_repository() -> InMemoryEvidenceRepository:
    repo = InMemoryEvidenceRepository()
    for ko_id, source_type, title, tag in ROWS:
        _seed_doc(
            repo, ko_id=ko_id, bundle_id=f"b-{ko_id}", tenant_id=TENANT, source_type=source_type,
            license_scope="collector_public_web", entitlement_tags=(tag,), title=title,
            body=f"{title}。內文摘要。", content_ref=f"https://example.test/{ko_id}",
            ko_metadata=LICENSE_BODY, bundle_metadata=LICENSE_BODY,
        )
    return repo


class _EvidenceTable:
    """Fake ``source_ingest.source_evidence`` that records every statement it receives."""

    def __init__(self, repo: InMemoryEvidenceRepository) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        for ko in repo.list_knowledge_objects(tenant_id=TENANT):
            for record_type, obj in (
                ("source_record", repo.get_source_record(ko.source_id, tenant_id=TENANT)),
                ("evidence_item", repo.get_evidence_item(ko.evidence_item_id, tenant_id=TENANT)),
                ("evidence_bundle", repo.get_bundle(ko.evidence_bundle_id, tenant_id=TENANT)),
                ("knowledge_object", ko),
            ):
                oid = {
                    "source_record": getattr(obj, "source_id", None),
                    "evidence_item": getattr(obj, "evidence_item_id", None),
                    "evidence_bundle": getattr(obj, "evidence_bundle_id", None),
                    "knowledge_object": getattr(obj, "knowledge_object_id", None),
                }[record_type]
                self.rows[(record_type, pg_store._scoped_record_id(obj.tenant_id, oid))] = obj.to_dict()
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def connect(self) -> Any:
        table = self

        class _Result:
            def __init__(self, rows: list[Any]) -> None:
                self._rows = rows

            def fetchall(self) -> list[Any]:
                return self._rows

        class _Conn:
            def __enter__(self) -> "_Conn":
                return self

            def __exit__(self, *exc: Any) -> bool:
                return False

            def execute(self, sql: str, params: Sequence[Any] = ()) -> _Result:
                flat = " ".join(sql.split())
                table.statements.append((flat, tuple(params)))
                if flat.startswith("SET LOCAL"):
                    return _Result([])
                if "WHERE record_type = %s AND record_id = %s" in flat:
                    payload = table.rows.get((params[0], params[1]))
                    return _Result([(payload,)] if payload is not None else [])
                if "GROUP BY" in flat and "'source_record'" in flat:  # source_watermarks
                    return _Result([("social", "2026-12-10T08:00:00Z"), ("news", "2026-12-10T07:30:00Z")])
                if "GROUP BY" in flat:  # knowledge_object_index_summary
                    return _Result([("news", "2026-12-10T07:31:00Z"), ("social", "2026-12-10T08:01:00Z")])
                if flat.startswith("SELECT count(*)"):
                    return _Result([(len(table.rows),)])
                return _Result([])

        return _Conn()


class _Backend:
    """PostgresRetrievalBackend stand-in: returns the given ids in order and logs what it is asked."""

    def __init__(self, ordered_ids: Sequence[str]) -> None:
        self.ordered_ids = list(ordered_ids)
        self.search_calls: list[dict[str, Any]] = []
        self.recorded: list[dict[str, Any]] = []

    def check_health(self) -> dict[str, Any]:
        return {"status": "ok", "backend": "postgres_pgvector"}

    def search(self, query, context=None, filters=None, top_k=10, mode="hybrid", record_kind=None, *,
               exclude_ids=None, keyword_terms=None):
        self.search_calls.append({"query": query, "keyword_terms": keyword_terms, "top_k": top_k})
        excluded = set(exclude_ids or ())
        return [
            RetrievalHitItem(
                id=doc_id, record_kind="knowledge_object", score=0.9, title=doc_id, search_text=doc_id,
                content_ref=f"https://example.test/{doc_id}", citation_label=f"cite:{doc_id}",
                evidence_bundle_id=f"b-{doc_id}", evidence_item_id=f"evi-{doc_id}", component_scores={},
                metadata={}, updated_at="", ranker_version="postgres-hybrid-rrf-v1",
            )
            for doc_id in [d for d in self.ordered_ids if d not in excluded][:top_k]
        ]

    def record_query(self, **kwargs: Any) -> str:
        self.recorded.append(kwargs)
        return "q1"


def _body(path_version: str = "v2", **extra: Any) -> dict[str, Any]:
    return {
        "query": SENTENCE, "retrieval_mode": "hybrid", "purpose": "decision_case_file",
        "request_id": f"stmt-{path_version}", "trace_id": f"trace-stmt-{path_version}",
        "persona_id": "p1", "workspace_id": TENANT, "top_k": 8,
        "source_types": ["news", "social", "paper"],
        "caller_decision_type": "case_file", "source_event_id": "evt-1",
        "access_context": {
            "persona_id": "p1", "workspace_id": TENANT, "tenant_id": TENANT, "environment": "paper",
            "access_scopes": ["research"], "license_scopes": ["internal", "open", "collector_public_web"],
            "entitlements": ["news-research", "social-research", "paper-research"],
        },
        **extra,
    }


@pytest.fixture()
def stack(tmp_path, monkeypatch):
    monkeypatch.setenv("SEARCH_INDEX_STORE_BACKEND", "jsonl")
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    table = _EvidenceTable(_seeded_repository())
    repo = pg_store.PostgresStreamingEvidenceRepository(dsn="postgres://unused")
    repo._connect = table.connect  # the real repository code over a recording connection
    backend = _Backend([ko_id for ko_id, *_ in ROWS])
    materialize_path = tmp_path / "m.jsonl"

    def build(*, clock=None, raise_server_exceptions=True) -> TestClient:
        return TestClient(create_app(
            index_store_path=tmp_path / "i.jsonl", evidence_store_path=tmp_path / "e.jsonl",
            materialize_store_path=materialize_path, pipeline_store_path=tmp_path / "p.jsonl",
            durable_index_only=True, retrieval_backend=backend, evidence_repository=repo, clock=clock,
        ), raise_server_exceptions=raise_server_exceptions)

    return table, backend, build, materialize_path


def _only_point_reads(table: _EvidenceTable) -> None:
    point_read = f"SELECT payload FROM {pg_store._quote_pg('source_ingest.source_evidence')} " \
                 "WHERE record_type = %s AND record_id = %s"
    limit = f"SET LOCAL statement_timeout = {QUERY_READ_STATEMENT_TIMEOUT_MS}"
    assert table.statements, "the query validated hits, so it must have read their owner rows"
    for flat, params in table.statements:
        if flat == limit:
            continue
        assert flat == point_read, f"query path ran a statement that is not a point read by record id: {flat}"
        assert params in {key for key in table.rows}, f"point read of an unknown id: {params}"


@pytest.fixture()
def case_reader(monkeypatch):
    """Exercise the shared persona Search reader with isolated test claims."""
    from services.search.tests.test_case_file_collector_grant import SECRET, _issued

    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_ISSUER", "dev-issuer")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_AUDIENCE", "dev-aud")
    token, _ = _issued()
    return cf.Owners(search=cf.OwnerEndpoint("http://search.invalid", token))


def _case_query(client, monkeypatch, case_reader, decision, *, tenant=TENANT):
    """Bridge only urllib transport so the composer and the route own both wire formats."""
    if decision == "consult":
        subject = cf.Subject(decision, "p1", tenant, "MT-2", question="鴻海 2317 近期營收如何?")
        caller = cf.Caller("consultation-svc", ("consultation_session",), "meeting-mtg-1", source_event_id="mtg-1")
        terms = ["鴻海", "2317"]
    else:
        subject = cf.Subject(decision, "p1", tenant, "daily_learning_paper_momentum",
                             underlyings=("2330",), member_artifact_refs=("reg-1",) if decision == "weight_change" else ())
        caller = cf.Caller("persona_cycle_controller", ("persona_session",), "packet-1",
                           persona_id="p1", source_event_id="packet-1")
        terms = ["台積電", "2330"]

    statuses = []

    def send(request, timeout):
        assert request.method == "POST" and request.selector == "/api/search/v2/query"
        assert request.get_header("X-tenant-id") == tenant
        assert timeout == cf.search_timeout_seconds()
        body = json.loads(request.data)
        assert body["caller_decision_type"] == decision and body["source_event_id"] == caller.source_event_id
        assert body["request_id"] == body["trace_id"] == f"case-file-{caller.session_id}"
        assert body["keyword_terms"] == terms
        assert body["query"] == (f"Recent news, filings and research about {terms[0]} ({terms[1]})"
                                 + (f": {subject.question}" if subject.question else ""))
        assert body["retrieval_mode"] == "hybrid" and body["purpose"] == "decision_case_file"
        assert body["top_k"] == 8 and body["require_citations"] is True
        assert body["source_types"] == list(cf.CASE_FILE_SEARCH_SOURCE_TYPES)
        assert body["access_context"]["tenant_id"] == body["workspace_id"] == tenant
        response = client.post(request.selector, content=request.data, headers=dict(request.header_items()))
        if response.status_code == 504:
            assert response.json() == {"detail": "search_timeout"}
        statuses.append(response.status_code)
        stream = io.BytesIO(response.content)
        if response.is_error:
            raise HTTPError(request.full_url, response.status_code, response.reason_phrase, response.headers, stream)
        return stream

    monkeypatch.setattr(cf.urllib.request, "urlopen", send)
    group = cf._Group("evidence")
    budgets = cf.Budgets()
    cf._evidence(subject, caller, case_reader, budgets, group)
    # Only a timeout is sent again, once; the request assertions above hold for every attempt.
    (status,) = set(statuses)
    assert len(statuses) == (2 if status == 504 else 1)
    return status, group.render(budgets, with_search=decision == "consult")


@pytest.mark.parametrize("decision", ["weight_change", "research_demand", "consult"])
@pytest.mark.parametrize("outcome", ["hit", "empty", "foreign", "retrieval", "evidence", "capability", "log", "schema"])
def test_case_search_outcomes(stack, case_reader, monkeypatch, decision, outcome):
    table, backend, build, _ = stack
    target = "news-2317-1" if decision == "consult" else "news-2330-1"
    backend.ordered_ids = [] if outcome == "empty" else [target]
    failure = Mock(side_effect=psycopg.errors.QueryCanceled("canceling statement due to statement timeout"))
    if outcome in ("retrieval", "capability"):
        if outcome == "capability":
            failure.side_effect = SearchCapabilityUnavailableError("Local embedding engine is unavailable")
        monkeypatch.setattr(backend, "search", failure)
    elif outcome == "evidence":
        monkeypatch.setattr(pg_store.PostgresStreamingEvidenceRepository, "_query", failure)
    elif outcome == "log":
        monkeypatch.setattr(backend, "record_query", failure)
    elif outcome == "schema":
        monkeypatch.setattr(backend, "setup_schema", failure, raising=False)

    with build(raise_server_exceptions=False) as client:
        table.statements.clear()
        status, group = _case_query(client, monkeypatch, case_reader, decision,
                                    tenant="other" if outcome == "foreign" else TENANT)
    if outcome in ("hit", "empty"):
        assert status == 200 and not group["unavailable"]
        (logged,) = backend.recorded
        assert logged["caller_decision_type"] == decision
        assert [h.id for h in logged["hits"]] == backend.ordered_ids
        if outcome == "hit":
            _only_point_reads(table)
            assert group["status"] == "ok" and group["items"][0]["citations"]
        else:
            assert not table.statements
            assert group["status"] == "empty" and group["reason"] == "search_no_results"
        return

    assert not backend.recorded
    if outcome == "foreign":
        assert not backend.search_calls and not table.statements
    else:
        assert failure.call_count == (2 if outcome in ("retrieval", "evidence") else 1)
    if status == 504:
        assert not backend.recorded  # a definite Search 504 wrote no query-log row on either attempt
    assert status == {"foreign": 403, "capability": 501, "log": 501, "schema": 503,
                      "retrieval": 504, "evidence": 504}[outcome]
    assert group["status"] == "unavailable" and not group["items"]
    reason = {503: "http_503:timeout", 504: "owner_timeout:http_504"}.get(status, f"http_{status}")
    assert group["unavailable"] == [{"owner": "search_gateway", "reason": reason}]


def test_case_search_lost_response_retries_identically_and_keeps_both_log_rows(stack, case_reader, monkeypatch):
    """The first query is served and logged but its response never arrives (client-side timeout)."""
    _, backend, build, _ = stack
    backend.ordered_ids = ["news-2330-1"]
    sent = []

    with build() as client:
        def send(request, timeout):
            sent.append((request.data, dict(request.header_items()), timeout))
            response = client.post(request.selector, content=request.data, headers=dict(request.header_items()))
            assert response.status_code == 200
            if len(sent) == 1:
                raise TimeoutError("response lost")
            return io.BytesIO(response.content)

        monkeypatch.setattr(cf.urllib.request, "urlopen", send)
        group, waits = cf._Group("evidence"), []
        subject = cf.Subject("research_demand", "p1", TENANT, "momentum", underlyings=("2330",))
        caller = cf.Caller("persona_cycle_controller", ("persona_session",), "packet-1",
                           persona_id="p1", source_event_id="packet-1")
        cf._evidence(subject, caller, case_reader, cf.Budgets(), group, sleep=waits.append)

    assert len(sent) == 2 and sent[0] == sent[1] and waits == [cf.SEARCH_RETRY_BACKOFF_SECONDS]
    first, second = backend.recorded
    for key in ("request_id", "query", "caller_decision_type", "source_event_id"):
        assert first[key] == second[key], key
    assert len(group.items) == 1 and not group.unavailable


def test_exact_citation_cancellation_is_a_timeout(stack, case_reader, monkeypatch):
    _, backend, build, _ = stack
    failure = Mock(side_effect=psycopg.errors.QueryCanceled("private database details"))
    monkeypatch.setattr(pg_store.PostgresStreamingEvidenceRepository, "_query", failure)
    with build() as client:
        response = client.post(
            "/api/search/v2/citations/resolve",
            headers={"Authorization": f"Bearer {case_reader.search.token}"},
            json={"knowledge_object_id": "news-2330-1", "evidence_bundle_id": "b-news-2330-1",
                  "access_context": _body()["access_context"], "persona_id": "p1", "workspace_id": TENANT},
        )
    failure.assert_called_once()
    assert response.status_code == 504 and response.json() == {"detail": "search_timeout"}
    assert not backend.search_calls and not backend.recorded


def test_case_search_with_pgvector_and_streaming_evidence(pgvector_dsn, tmp_path, monkeypatch, case_reader):
    """Replay both consumers on one disposable database, including served-only query logging."""
    from services.search.index_pipeline import _knowledge_object_to_retrieval_record
    from services.search.tests.test_retrieval_replay_streaming import _setup_pg_source_evidence

    monkeypatch.setenv("SEARCH_INDEX_STORE_BACKEND", "jsonl")
    # Keep this test independent of the service image's offline jieba dictionary.
    monkeypatch.setattr(pg_retrieval, "lexical_text", str)
    repo = _seeded_repository()
    objects = repo.list_knowledge_objects(tenant_id=TENANT)
    records = [
        (repo.get_source_record(ko.source_id, tenant_id=TENANT),
         repo.get_evidence_item(ko.evidence_item_id, tenant_id=TENANT),
         repo.get_bundle(ko.evidence_bundle_id, tenant_id=TENANT), ko)
        for ko in objects
    ]
    table = _setup_pg_source_evidence(pgvector_dsn, "source_ingest", records)
    evidence = pg_store.PostgresStreamingEvidenceRepository(pgvector_dsn, table)
    backend = pg_retrieval.PostgresRetrievalBackend(pgvector_dsn, embedding_engine=_CountingEmbedder())
    app = create_app(
        index_store_path=tmp_path / "i.jsonl", materialize_store_path=tmp_path / "m.jsonl",
        pipeline_store_path=tmp_path / "p.jsonl", durable_index_only=True,
        retrieval_backend=backend, evidence_repository=evidence,
    )
    decisions = ("weight_change", "research_demand", "consult")
    with TestClient(app) as client, psycopg.connect(pgvector_dsn, autocommit=True) as conn:
        for decision in decisions:
            status, group = _case_query(client, monkeypatch, case_reader, decision)
            assert status == 200 and group["reason"] == "search_no_results"
        assert backend.index_documents([_knowledge_object_to_retrieval_record(ko, repo) for ko in objects]) == len(ROWS)
        for decision in decisions:
            status, group = _case_query(client, monkeypatch, case_reader, decision)
            assert status == 200 and group["status"] == "ok"
            assert any(group["question"]["keyword_terms"][0] in item["excerpt"] for item in group["items"])
        logged = conn.execute(
            "SELECT caller_decision_type, source_event_id, cardinality(returned_ids) "
            "FROM retrieval_query_log WHERE tenant_id = %s", (TENANT,),
        ).fetchall()
        assert sorted(logged) == sorted(
            (decision, "mtg-1" if decision == "consult" else "packet-1", count)
            for count in (0, len(ROWS)) for decision in decisions
        )


# ---------------------------------------------------------------------------
# Hybrid keyword leg: rows read per query (SEARCH-LEXICAL-LEG-EARLY-STOP-20261222)
# ---------------------------------------------------------------------------

LEX_TENANT = "tenant-lexical-leg"
LEX_ROWS = 6000  # active and readable; hosted has 14,705
LEX_WINDOW = 240  # top_k 8


@pytest.fixture(scope="module")
def lexical_dsn(pgvector_dsn):  # noqa: F811 - fixture
    """Active rows with a few hundred lexemes each (toasted tsv), plus superseded captures.

    Two rows in three hold 台積電, one in ten 聯電, one in 1,000 冷門詞; 舊聞 is common only among
    superseded rows. The newest 50 台積電 rows need an entitlement the caller does not have.
    """
    backend = pg_retrieval.PostgresRetrievalBackend(pgvector_dsn, embedding_engine=_CountingEmbedder())
    backend.setup_schema()
    with psycopg.connect(pgvector_dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO search_retrieval_index
                (tenant_id, id, record_kind, source_type, access_scope, license_scope, title, search_text,
                 lexical_text, updated_at, is_active, superseded_by, metadata)
            SELECT %s, 'row-' || n, 'knowledge_object', 'news', '{research}', 'collector_public_web', 't', 't',
                   CASE WHEN n %% 3 > 0 THEN '台積電 ' ELSE '' END || CASE WHEN n %% 10 = 0 THEN '聯電 ' ELSE '' END
                   || CASE WHEN n %% 1000 = 0 THEN '冷門詞 ' ELSE '' END
                   || CASE WHEN n > %s OR n %% 500 = 0 THEN '舊聞 ' ELSE '' END
                   || (SELECT string_agg(md5((n * 7 + g)::text), ' ') FROM generate_series(1, 300) g),
                   now() - n * interval '1 minute', n <= %s, CASE WHEN n > %s THEN 'row-1' END,
                   jsonb_build_object('entitlement_tags',
                                      jsonb_build_array(CASE WHEN n <= 75 THEN 'private' ELSE 'news-research' END))
            FROM generate_series(1, %s) n
            """,
            (LEX_TENANT, LEX_ROWS, LEX_ROWS, LEX_ROWS, LEX_ROWS + 3000),
        )
        conn.execute("ANALYZE search_retrieval_index")
    yield pgvector_dsn
    with psycopg.connect(pgvector_dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM search_retrieval_index WHERE tenant_id = %s", (LEX_TENANT,))


def _explained_search(dsn: str, monkeypatch, term: str) -> tuple[list[RetrievalHitItem], dict[str, Any]]:
    """Run the real hybrid search; also EXPLAIN ANALYZE its ranking statement in the same transaction."""
    monkeypatch.setattr(pg_retrieval, "lexical_text", str)
    backend = pg_retrieval.PostgresRetrievalBackend(dsn, embedding_engine=_CountingEmbedder())
    connect, plans = backend._get_connection, []

    def explaining_connection(**kwargs):
        conn = connect(**kwargs)

        class _Cursor(psycopg.Cursor):
            def execute(self, query, params=None, **kw):
                if "lexical_candidates" in str(query):
                    super().execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query, params)
                    plans.append(self.fetchone()["QUERY PLAN"][0]["Plan"])
                return super().execute(query, params, **kw)

        conn.cursor_factory = _Cursor
        return conn

    monkeypatch.setattr(backend, "_get_connection", explaining_connection)
    context = SearchAccessContext(
        persona_id="p1", tenant_id=LEX_TENANT, access_scopes=("research",),
        license_scopes=("collector_public_web",), entitlements=("news-research",),
    )
    hits = backend.search(term, context, SearchFilters(source_types=("news",)), top_k=8,
                          record_kind="knowledge_object", keyword_terms=[term])
    (plan,) = plans
    return hits, plan


def _nodes(plan: dict[str, Any]):
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


def _lexical_leg_reads(plan: dict[str, Any]) -> tuple[str, int]:
    """(index, rows read) of the scan that feeds the keyword window; the statement scans no whole table."""
    table = [n for n in _nodes(plan) if n.get("Relation Name") == "search_retrieval_index"]
    assert table and all(n["Node Type"] == "Index Scan" for n in table), [n["Node Type"] for n in table]
    (leg,) = [n for n in _nodes(plan) if n.get("Subplan Name") == "CTE lexical_candidates"]
    (scan,) = [n for n in _nodes(leg) if n.get("Relation Name") == "search_retrieval_index"]
    per_loop = scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0)
    return scan["Index Name"], per_loop * scan["Actual Loops"]


def test_common_term_stops_after_the_newest_window_of_eligible_matches(lexical_dsn, monkeypatch):
    hits, plan = _explained_search(lexical_dsn, monkeypatch, "台積電")
    index, rows_read = _lexical_leg_reads(plan)
    assert index == "idx_search_retrieval_active_recent"
    # 240 eligible matches at two rows in three, after the 75 newest rows the caller may not read
    assert LEX_WINDOW < rows_read <= 75 + LEX_WINDOW * 3 // 2 + 3
    # Equal text scores: the newest eligible matches win, and no refused row appears.
    assert [h.id for h in hits] == ["row-76", "row-77", "row-79", "row-80", "row-82", "row-83", "row-85", "row-86"]


@pytest.mark.parametrize("term, matches", [("冷門詞", 6), ("聯電", 600), ("舊聞", 12), ("不存在", 0)])
def test_rarer_term_reads_only_its_matches_and_at_most_about_one_window(lexical_dsn, monkeypatch, term, matches):
    hits, plan = _explained_search(lexical_dsn, monkeypatch, term)
    index, rows_read = _lexical_leg_reads(plan)
    assert index == "search_retrieval_index_pkey"
    refused = 7 if term == "聯電" else 0  # rows 10..70 match but need another entitlement
    assert rows_read <= min(matches, LEX_WINDOW + refused)
    step = {"冷門詞": 1000, "聯電": 10, "舊聞": 500, "不存在": 0}[term]
    expected = [f"row-{n}" for n in range(step, LEX_ROWS + 1, step) if n > 75][:8] if step else []
    assert [h.id for h in hits] == expected


def _lookup_plan(conn: psycopg.Connection, term: str) -> dict[str, Any]:
    """The plan search_lexical_match_ids itself ran for the retrieval role (auto_explain, not a copy of its SQL)."""
    messages: list[str] = []
    handler = lambda diagnostic: messages.append(diagnostic.message_primary)
    conn.execute("LOAD 'auto_explain'")
    for name, value in (("log_min_duration", "0"), ("log_analyze", "on"), ("log_buffers", "on"),
                        ("log_format", "json"), ("log_nested_statements", "on")):
        conn.execute("SELECT set_config(%s, %s, false)", (f"auto_explain.{name}", value))
    conn.execute("SELECT set_config('pantheon.current_tenant', %s, false)", (LEX_TENANT,))
    conn.execute("SET client_min_messages = log")
    conn.execute("SET ROLE pantheon_retrieval")
    conn.add_notice_handler(handler)
    try:
        conn.execute("SELECT id FROM search_lexical_match_ids(plainto_tsquery('simple', %s)) AS id", (term,)).fetchall()
    finally:
        conn.remove_notice_handler(handler)
        conn.execute("RESET ROLE")
    logged = [json.loads(m.split("plan:", 1)[1]) for m in messages if "plan:" in m]
    (plan,) = [entry["Plan"] for entry in logged if "tsv @@ match" in entry["Query Text"]]
    return plan


@pytest.mark.parametrize("term", ["台積電", "冷門詞", "聯電", "舊聞", "不存在"])
def test_lexical_lookup_uses_the_gin_index_and_never_detoasts_every_active_row(lexical_dsn, term):
    with psycopg.connect(lexical_dsn, autocommit=True) as conn:
        plan = _lookup_plan(conn, term)
        (heap_pages,) = conn.execute(
            "SELECT pg_relation_size('search_retrieval_index') / current_setting('block_size')::int").fetchone()
    assert "idx_search_retrieval_tsv" in [n.get("Index Name") for n in _nodes(plan)]
    (scan,) = [n for n in _nodes(plan) if n.get("Relation Name") == "search_retrieval_index"]
    assert scan["Node Type"] == "Bitmap Heap Scan" and scan.get("Rows Removed by Index Recheck", 0) == 0
    assert scan.get("Rows Removed by Filter", 0) == 0  # superseded matches (舊聞) are skipped by index too
    # Each heap page at most once, new GIN entries not yet merged by vacuum (at most 4 MB = 512 pages)
    # and a few index pages. Detoasting tsv for all 6,000 active rows takes about 24,000 pages.
    assert plan["Shared Hit Blocks"] + plan["Shared Read Blocks"] <= heap_pages + 512 + 60


def test_start_adds_the_lexical_access_paths_to_an_existing_schema_once(lexical_dsn):
    backend = pg_retrieval.PostgresRetrievalBackend(lexical_dsn, embedding_engine=_CountingEmbedder())
    with psycopg.connect(lexical_dsn, autocommit=True) as conn:  # the database as the previous release left it
        conn.execute("DROP INDEX idx_search_retrieval_active_recent")
        conn.execute("DROP FUNCTION search_lexical_match_ids(tsquery)")
        conn.execute("COMMENT ON TABLE search_retrieval_index IS 'pantheon_search_schema_sha256:previous'")
        assert backend.setup_schema(skip_if_current=True) is True
        assert conn.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = "
                            "'idx_search_retrieval_active_recent'::regclass").fetchone() == (True,)
        assert conn.execute("SELECT to_regprocedure('search_lexical_match_ids(tsquery)') IS NOT NULL").fetchone() == (True,)
    assert backend.setup_schema(skip_if_current=True) is False


def test_lexical_lookup_returns_only_the_current_tenants_active_rows(lexical_dsn):
    lookup = "SELECT search_lexical_match_ids(plainto_tsquery('simple', '舊聞'))"
    active = {f"row-{n}" for n in range(500, LEX_ROWS + 1, 500)}
    with psycopg.connect(lexical_dsn, autocommit=True) as conn:
        conn.execute("SET ROLE pantheon_retrieval")
        assert conn.execute(lookup).fetchall() == []  # no tenant set
        for tenant, expected in (("", set()), ("tenant-other", set()), (LEX_TENANT, active)):
            conn.execute("SELECT set_config('pantheon.current_tenant', %s, false)", (tenant,))
            assert {row[0] for row in conn.execute(lookup)} == expected
        conn.execute("RESET ROLE")
        conn.execute("CREATE ROLE lexical_outsider")
        try:
            conn.execute("SET ROLE lexical_outsider")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(lookup)
        finally:
            conn.execute("RESET ROLE")
            conn.execute("DROP ROLE lexical_outsider")


@pytest.mark.parametrize("path", ["/api/search/query", "/api/search/v2/query"])
def test_query_runs_only_point_reads_by_record_id(stack, path):
    table, backend, build, _ = stack
    with build() as client:
        table.statements.clear()  # app start-up is not the query
        response = client.post(path, json=_body())
        assert response.status_code == 200, response.text
        payload = response.json()
        assert [r["result_id"] for r in payload["results"]] == [ko_id for ko_id, *_ in ROWS]
        _only_point_reads(table)
        assert not any(("GROUP BY" in s or "count(" in s or "MAX(" in s) for s, _ in table.statements)
        # No recorded snapshot: the query still succeeds and says so.
        assert payload["index_adapter"]["snapshot_status"] == "not_recorded"
        assert payload["index_adapter"]["snapshot_recorded_at"] is None
        assert payload["index_adapter"]["adapter_state"] == "durable"


def test_index_adapter_field_is_the_recorded_materialize_snapshot_and_says_when(stack):
    table, backend, build, materialize_path = stack
    with build() as client:
        materialized = client.post("/api/search/index/materialize")  # index maintenance keeps its aggregates
        assert materialized.status_code == 200, materialized.text
        assert any("GROUP BY" in s for s, _ in table.statements), "materialize must still compute the snapshot"
        assert materialized.json()["index"]["adapter_state"] == "materialized"
        table.statements.clear()

        payload = client.post("/api/search/v2/query", json=_body()).json()
        _only_point_reads(table)
        adapter = payload["index_adapter"]
        recorded = materialized.json()["index"]
        assert adapter["snapshot_status"] == "recorded"
        assert adapter["snapshot_recorded_at"] == materialized.json()["materialized_at"]
        assert adapter["indexed_source_types"] == recorded["indexed_source_types"] == ["news", "social"]
        assert adapter["source_watermarks"] == recorded["source_watermarks"]
        assert adapter["snapshot_at"] == recorded["snapshot_at"]

        # index status / reload keep their current content (their own summary, not the recorded one)
        status = client.get("/api/search/index/status").json()
        assert status["index"]["adapter_state"] == "durable"
        assert status["index"]["indexed_source_types"] == ["news", "social"]
        assert "snapshot_status" not in status["index"]
        reloaded = client.post("/api/search/index/reload").json()
        assert reloaded["index"]["adapter_state"] == "durable"
        assert "snapshot_status" not in reloaded["index"]

    # the recorded snapshot survives a restart without any table read
    with build() as client:
        table.statements.clear()
        adapter = client.post("/api/search/v2/query", json=_body()).json()["index_adapter"]
        assert adapter["snapshot_status"] == "recorded"
    assert JsonlMaterializedIndexStore(materialize_path).get_last()["materialized_at"] == adapter["snapshot_recorded_at"]


def test_query_reads_the_recorded_snapshot_from_memory_not_from_the_file(stack, monkeypatch):
    table, backend, build, materialize_path = stack
    with build() as client:
        client.post("/api/search/index/materialize")
        reads: list[str] = []
        original = type(materialize_path).read_text
        monkeypatch.setattr(type(materialize_path), "read_text",
                            lambda self, *a, **k: (reads.append(str(self)), original(self, *a, **k))[1])
        for _ in range(3):
            assert client.post("/api/search/v2/query", json=_body()).status_code == 200
        assert reads == []


def test_statement_limit_ordering_is_stated_and_below_the_case_file_client_limit():
    from services.knowledge.case_file import SEARCH_TIMEOUT_DEFAULT, search_timeout_seconds

    assert INDEX_WRITE_STATEMENT_TIMEOUT_MS == 10000  # index writes keep their present limit
    assert SearchGateway._BACKEND_REFILL_TIME_BUDGET_SECONDS < QUERY_READ_STATEMENT_TIMEOUT_MS / 1000.0
    assert QUERY_READ_STATEMENT_TIMEOUT_MS / 1000.0 < SEARCH_TIMEOUT_DEFAULT == search_timeout_seconds({})


# ---------------------------------------------------------------------------
# Refill budget: bounds additional backend rounds only (injected clock, no sleeping)
# ---------------------------------------------------------------------------

class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _TimedBackend(_Backend):
    """Each search call advances the injected clock by ``round_seconds[i]``."""

    def __init__(self, ordered_ids, clock: _Clock, round_seconds: Sequence[float]) -> None:
        super().__init__(ordered_ids)
        self.clock = clock
        self.round_seconds = list(round_seconds)

    def search(self, *args, **kwargs):
        hits = super().search(*args, **kwargs)
        index = len(self.search_calls) - 1
        self.clock.now += self.round_seconds[min(index, len(self.round_seconds) - 1)]
        return hits


def _gateway_world(rejected: Sequence[str], total: int = 12):
    repo = InMemoryEvidenceRepository()
    ids = []
    for n in range(total):
        ko_id = f"research-{n:02d}"
        ids.append(ko_id)
        denied = ko_id in rejected
        _seed_doc(
            repo, ko_id=ko_id, bundle_id=f"b-{ko_id}", tenant_id=TENANT, source_type="news",
            license_scope="collector_public_web", entitlement_tags=("news-research",),
            title=f"[情報] 2317 鴻海 115年11月營收 {n}", body="鴻海 2317 營收", content_ref=f"https://example.test/{ko_id}",
            item_metadata={"e2e_run_token": "tok"} if denied else None,  # test-origin rows are refused by policy
            ko_metadata=LICENSE_BODY, bundle_metadata=LICENSE_BODY,
        )
    return repo, ids


def _context() -> SearchAccessContext:
    return SearchAccessContext(
        persona_id="p1", workspace_id=TENANT, tenant_id=TENANT, access_scopes=("research",),
        license_scopes=("internal", "open", "collector_public_web"), entitlements=("news-research",),
    )


def _request(top_k: int = 8) -> SearchRequest:
    return SearchRequest(
        query=SENTENCE, retrieval_mode="hybrid", purpose="decision_case_file", persona_id="p1",
        workspace_id=TENANT, source_types=("news",), top_k=top_k,
    )


def test_slow_first_search_with_eight_permitted_hits_serves_eight():
    repo, ids = _gateway_world(rejected=())
    clock = _Clock()
    backend = _TimedBackend(ids, clock, round_seconds=[9.3])  # the 2026-12-10 slow first search (9315 ms)
    response = SearchGateway(repo, retrieval_backend=backend, clock=clock).search(_request(8), _context())
    assert [r.result_id for r in response.results] == ids[:8]
    assert response.results_incomplete is False and response.incomplete_reason is None
    assert len(backend.search_calls) == 1


def test_slow_first_search_validates_every_hit_and_reports_incomplete_instead_of_cutting_hits():
    repo, ids = _gateway_world(rejected=("research-02", "research-05"))
    clock = _Clock()
    backend = _TimedBackend(ids, clock, round_seconds=[6.3])
    response = SearchGateway(repo, retrieval_backend=backend, clock=clock).search(_request(8), _context())
    # all eight first-round hits were checked: six accepted, two refused by policy, none dropped by time
    assert [r.result_id for r in response.results] == [i for i in ids[:8] if i not in ("research-02", "research-05")]
    assert response.rejected_by_reason == {"test_origin": 2}
    # the budget is spent, so no additional round starts and the shortfall is reported honestly
    assert len(backend.search_calls) == 1
    assert response.results_incomplete is True and response.incomplete_reason == "refill_time_budget_exceeded"


def test_refill_round_starts_while_budget_remains_and_fills_to_top_k():
    repo, ids = _gateway_world(rejected=("research-02", "research-05"))
    clock = _Clock()
    backend = _TimedBackend(ids, clock, round_seconds=[1.0, 1.0])
    response = SearchGateway(repo, retrieval_backend=backend, clock=clock).search(_request(8), _context())
    assert len(response.results) == 8 and response.results_incomplete is False
    assert len(backend.search_calls) == 2  # additional round bounded by budget, not by hits


def test_budget_cuts_only_the_additional_round_and_keeps_the_first_round_results():
    repo, ids = _gateway_world(rejected=("research-02", "research-05"))
    clock = _Clock()
    backend = _TimedBackend(ids, clock, round_seconds=[1.0, 6.0])  # the refill search itself is slow
    response = SearchGateway(repo, retrieval_backend=backend, clock=clock).search(_request(8), _context())
    served = [r.result_id for r in response.results]
    assert len(served) >= 6 and set(served) >= set(i for i in ids[:8] if i not in ("research-02", "research-05"))
    assert response.results_incomplete is True and response.incomplete_reason == "refill_time_budget_exceeded"


def test_round_limit_and_excluded_id_cap_still_report_incomplete():
    repo, ids = _gateway_world(rejected=tuple(f"research-{n:02d}" for n in range(0, 12, 2)))
    clock = _Clock()
    rounds = SearchGateway(repo, retrieval_backend=_TimedBackend(ids, clock, [0.0]), clock=clock)
    rounds._MAX_BACKEND_REFILL_ROUNDS = 0
    resp = rounds.search(_request(8), _context())
    assert resp.results_incomplete is True and resp.incomplete_reason == "refill_round_limit_reached"

    capped = SearchGateway(repo, retrieval_backend=_TimedBackend(ids, clock, [0.0]), clock=clock)
    capped._MAX_BACKEND_EXCLUDED_IDS = 1
    resp = capped.search(_request(8), _context())
    assert resp.results_incomplete is True and resp.incomplete_reason == "refill_excluded_id_cap_reached"


def test_keyword_terms_reach_every_backend_round_and_are_reported_in_filters_applied():
    repo, ids = _gateway_world(rejected=("research-02",))
    clock = _Clock()
    backend = _TimedBackend(ids, clock, round_seconds=[0.5])
    request = SearchRequest(
        query=SENTENCE, retrieval_mode="hybrid", purpose="decision_case_file", persona_id="p1",
        workspace_id=TENANT, source_types=("news",), top_k=8, keyword_terms=["鴻海", "2317", "鴻海"],
    )
    response = SearchGateway(repo, retrieval_backend=backend, clock=clock).search(request, _context())
    assert len(backend.search_calls) >= 2
    assert all(call["keyword_terms"] == ["鴻海", "2317"] for call in backend.search_calls)
    assert all(call["query"] == SENTENCE for call in backend.search_calls)  # the vector leg keeps the query
    assert response.filters_applied["keyword_terms"] == ["鴻海", "2317"]


def test_without_keyword_terms_the_backend_call_is_unchanged():
    repo, ids = _gateway_world(rejected=())
    clock = _Clock()
    seen: list[dict[str, Any]] = []

    class _Strict(_TimedBackend):
        def search(self, query, context=None, filters=None, top_k=10, mode="hybrid", record_kind=None, *, exclude_ids=None):
            seen.append({"top_k": top_k})
            return super().search(query, context, filters, top_k, mode, record_kind, exclude_ids=exclude_ids)

    response = SearchGateway(repo, retrieval_backend=_Strict(ids, clock, [0.1]), clock=clock).search(_request(8), _context())
    assert len(response.results) == 8 and "keyword_terms" not in response.filters_applied
    assert seen == [{"top_k": 8}]
