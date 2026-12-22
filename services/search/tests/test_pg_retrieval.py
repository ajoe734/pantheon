"""Unit and integration tests for PostgresRetrievalBackend.

Tests table schema setup, upsert, soft/hard deletion, pre-retrieval filtering,
CJK full-text search, semantic vector retrieval, and hybrid RRF retrieval.
"""

from __future__ import annotations

import math
import os
import re
import unittest
import uuid
from unittest.mock import MagicMock, patch

from services.search.filters import SearchAccessContext, SearchFilters
from services.search.pg_retrieval import (
    PostgresRetrievalBackend,
    RetrievalIndexRecord,
)

POSTGRES_TEST_DSN = os.getenv(
    "PANTHEON_SEARCH_POSTGRES_DSN",
    "postgresql://postgres:postgres@localhost:25432/pantheon_search",
)


class TestPostgresRetrievalBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.backend = PostgresRetrievalBackend(dsn=POSTGRES_TEST_DSN)
            health = cls.backend.check_health()
            cls.has_postgres = health.get("status") == "ok"
        except Exception:
            cls.has_postgres = False

    def setUp(self):
        if not self.has_postgres:
            self.skipTest("PostgreSQL test container not available at localhost:25432")

    def test_health_check(self):
        health = self.backend.check_health()
        self.assertEqual(health.get("status"), "ok")
        self.assertEqual(health.get("backend"), "postgres_pgvector")
        self.assertEqual(health.get("vector_dimension"), 1024)

    def test_upsert_and_keyword_retrieval(self):
        doc_id = f"test-doc-{uuid.uuid4()}"
        record = RetrievalIndexRecord(
            id=doc_id,
            record_kind="knowledge_object",
            tenant_id="default",
            persona_id=None,
            workspace_id=None,
            environment_scope=["paper"],
            access_scope=["public"],
            license_scope="open",
            role_scope=[],
            sensitivity="public",
            capital_pool_scope=[],
            source_type="research_paper",
            asset_class=["equity"],
            strategy_id="strat-alpha",
            title="Statistical Arbitrage in US Equities",
            search_text="Pairs trading on S&P 500 equities using mean reversion and cointegration.",
            content_ref=f"/docs/{doc_id}",
            citation_label=f"paper:{doc_id}",
            evidence_bundle_id="bundle-1",
            evidence_item_id="item-1",
            event_time="2026-08-01T00:00:00Z",
            available_time="2026-08-01T00:00:00Z",
            relevance_score=0.85,
            metadata={"strategy_family": "mean_reversion"},
        )
        self.backend.index_documents([record])

        context = SearchAccessContext(
            environment="paper",
            access_scopes=["public"],
            license_scopes=["open"],
        )
        filters = SearchFilters(source_types=["research_paper"], strategy_id="strat-alpha")

        hits = self.backend.search(
            query="cointegration pairs trading",
            mode="keyword",
            access_context=context,
            filters=filters,
            limit=5,
        )
        self.assertTrue(len(hits) >= 1)
        found = [h for h in hits if h.id == doc_id]
        self.assertEqual(len(found), 1)
        self.assertIn("cointegration", found[0].matched_terms)

    def test_cjk_fulltext_retrieval(self):
        doc_id = f"test-cjk-{uuid.uuid4()}"
        record = RetrievalIndexRecord(
            id=doc_id,
            record_kind="knowledge_object",
            tenant_id="default",
            persona_id=None,
            workspace_id=None,
            environment_scope=["paper"],
            access_scope=["public"],
            license_scope="internal",
            role_scope=[],
            sensitivity="internal",
            capital_pool_scope=[],
            source_type="incident_lesson",
            asset_class=["futures"],
            strategy_id=None,
            title="台股期貨高頻停損檢討報告",
            search_text="因瞬時買賣單失衡導致強制平倉，建議增設流動性門檻與動態滑價保護。",
            content_ref=f"/docs/{doc_id}",
            citation_label=f"cjk:{doc_id}",
            evidence_bundle_id="bundle-cjk",
            evidence_item_id="item-cjk",
            event_time="2026-08-15T00:00:00Z",
            available_time="2026-08-15T00:00:00Z",
            relevance_score=0.9,
            metadata={},
        )
        self.backend.index_documents([record])

        context = SearchAccessContext(
            environment="paper",
            access_scopes=["public"],
            license_scopes=["internal"],
        )
        hits = self.backend.search(
            query="台股 期貨 停損",
            mode="full_text",
            access_context=context,
            limit=20,
        )
        self.assertTrue(any(h.id == doc_id for h in hits))

    def test_hybrid_rrf_retrieval(self):
        doc_id = f"test-hyb-{uuid.uuid4()}"
        record = RetrievalIndexRecord(
            id=doc_id,
            record_kind="knowledge_object",
            tenant_id="default",
            persona_id=None,
            workspace_id=None,
            environment_scope=["paper"],
            access_scope=["public"],
            license_scope="open",
            role_scope=[],
            sensitivity="public",
            capital_pool_scope=[],
            source_type="research_paper",
            asset_class=["crypto"],
            strategy_id="strat-crypto-mm",
            title="High-Frequency Market Making on Order Book Extremes",
            search_text="Inventory risk management and queue priority modeling in limit order books.",
            content_ref=f"/docs/{doc_id}",
            citation_label=f"hyb:{doc_id}",
            evidence_bundle_id="bundle-hyb",
            evidence_item_id="item-hyb",
            event_time="2026-08-20T00:00:00Z",
            available_time="2026-08-20T00:00:00Z",
            relevance_score=0.92,
            metadata={},
        )
        self.backend.index_documents([record])

        context = SearchAccessContext(
            environment="paper",
            access_scopes=["public"],
            license_scopes=["open"],
        )
        hits = self.backend.search(
            query="order book market making inventory risk",
            mode="hybrid",
            access_context=context,
            limit=5,
        )
        self.assertTrue(any(h.id == doc_id for h in hits))
        match = next(h for h in hits if h.id == doc_id)
        self.assertIn("rrf_score", match.component_scores)

    def test_pre_retrieval_filtering_acls(self):
        doc_id = f"test-sec-{uuid.uuid4()}"
        record = RetrievalIndexRecord(
            id=doc_id,
            record_kind="knowledge_object",
            tenant_id="tenant-a",
            persona_id="persona-secret",
            workspace_id="ws-private",
            environment_scope=["live"],
            access_scope=["restricted"],
            license_scope="restricted",
            role_scope=["admin"],
            sensitivity="confidential",
            capital_pool_scope=["pool-1"],
            source_type="internal_strategy",
            asset_class=["fx"],
            strategy_id="strat-fx-secret",
            title="Classified FX Momentum Strategy",
            search_text="Proprietary latency arbitrage and forward curve momentum.",
            content_ref=f"/docs/{doc_id}",
            citation_label=f"sec:{doc_id}",
            evidence_bundle_id="bundle-sec",
            evidence_item_id="item-sec",
            event_time="2026-08-01T00:00:00Z",
            available_time="2026-08-01T00:00:00Z",
            relevance_score=0.99,
            metadata={},
        )
        self.backend.index_documents([record])

        # Wrong access scope and wrong environment
        unauth_context = SearchAccessContext(
            persona_id="persona-other",
            workspace_id="ws-public",
            environment="paper",
            access_scopes=["public"],
            license_scopes=["open"],
        )
        hits = self.backend.search(
            query="Classified FX Momentum",
            mode="keyword",
            access_context=unauth_context,
            limit=10,
        )
        self.assertFalse(any(h.id == doc_id for h in hits))

    def test_soft_and_hard_deletion(self):
        doc_id = f"test-del-{uuid.uuid4()}"
        record = RetrievalIndexRecord(
            id=doc_id,
            record_kind="knowledge_object",
            tenant_id="default",
            persona_id=None,
            workspace_id=None,
            environment_scope=["paper"],
            access_scope=["public"],
            license_scope="open",
            role_scope=[],
            sensitivity="public",
            capital_pool_scope=[],
            source_type="research_paper",
            asset_class=["equity"],
            strategy_id="strat-del",
            title="Temporary Research Document",
            search_text="This document will be deleted to test tombstone mechanics.",
            content_ref=f"/docs/{doc_id}",
            citation_label=f"del:{doc_id}",
            evidence_bundle_id="bundle-del",
            evidence_item_id="item-del",
            event_time="2026-08-01T00:00:00Z",
            available_time="2026-08-01T00:00:00Z",
            relevance_score=0.5,
            metadata={},
        )
        self.backend.index_documents([record])

        context = SearchAccessContext(environment="paper", access_scopes=["public"], license_scopes=["open"])
        hits = self.backend.search(query="Temporary Research Document", mode="keyword", access_context=context, limit=5)
        self.assertTrue(any(h.id == doc_id for h in hits))

        # Soft delete
        self.backend.delete_document(doc_id, hard=False)
        hits_after_soft = self.backend.search(query="Temporary Research Document", mode="keyword", access_context=context, limit=5)
        self.assertFalse(any(h.id == doc_id for h in hits_after_soft))

        # Hard delete
        self.backend.delete_document(doc_id, hard=True)

    def test_hybrid_and_semantic_fail_closed_when_embedding_unavailable(self):
        from unittest.mock import MagicMock
        from services.search.filters import SearchCapabilityUnavailableError

        unready_engine = MagicMock(dimension=1024)
        unready_engine.is_ready.return_value = False
        unready_backend = PostgresRetrievalBackend(dsn=POSTGRES_TEST_DSN, embedding_engine=unready_engine)
        context = SearchAccessContext(environment="paper", access_scopes=["public"], license_scopes=["open"])

        with self.assertRaises(SearchCapabilityUnavailableError):
            unready_backend.search(query="test fail closed", mode="semantic", access_context=context)

        with self.assertRaises(SearchCapabilityUnavailableError):
            unready_backend.search(query="test fail closed", mode="hybrid", access_context=context)

    @staticmethod
    def _unit_vector(angle: float) -> list[float]:
        return [math.cos(angle), math.sin(angle)] + [0.0] * 1022

    @staticmethod
    def _hnsw_record(
        *,
        doc_id: str,
        tenant_id: str,
        license_scope: str,
        embedding: list[float],
        title: str = "HNSW test document",
        search_text: str = "deterministic vector fixture",
    ) -> RetrievalIndexRecord:
        return RetrievalIndexRecord(
            id=doc_id,
            record_kind="knowledge_object",
            tenant_id=tenant_id,
            persona_id=None,
            workspace_id=None,
            environment_scope=["paper"],
            access_scope=["public"],
            license_scope=license_scope,
            role_scope=[],
            sensitivity="public",
            capital_pool_scope=[],
            source_type="research_paper",
            asset_class=["crypto"],
            strategy_id=None,
            title=title,
            search_text=search_text,
            content_ref=f"/docs/{doc_id}",
            citation_label=f"hnsw:{doc_id}",
            evidence_bundle_id="bundle-hnsw",
            evidence_item_id=f"item-{doc_id}",
            event_time="2026-08-20T00:00:00Z",
            available_time="2026-08-20T00:00:00Z",
            relevance_score=0.5,
            embedding=embedding,
            metadata={},
        )

    def _delete_tenant_rows(self, tenant_id: str) -> None:
        with self.backend._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant_id,))
                cur.execute("DELETE FROM search_retrieval_index WHERE tenant_id = %s", (tenant_id,))
            conn.commit()

    def test_semantic_and_hybrid_candidate_plans_use_hnsw_index(self):
        tenant_id = f"test-hnsw-plan-{uuid.uuid4().hex[:8]}"
        query_vec = self._unit_vector(0.0)
        records = [
            self._hnsw_record(
                doc_id=f"{tenant_id}-{i}",
                tenant_id=tenant_id,
                license_scope="collector_public_web" if i % 2 == 0 else "open",
                embedding=self._unit_vector(0.05 * (i + 1)),
            )
            for i in range(12)
        ]
        self.backend.index_documents(records)
        try:
            captured: dict[str, str] = {}
            original = self.backend._get_connection

            def explain_conn(*args, **kwargs):
                conn = original(*args, **kwargs)
                real_cursor = conn.cursor

                class _ExplainCursor:
                    def __init__(self, cur):
                        self._cur = cur

                    def __enter__(self):
                        self._cur.__enter__()
                        return self

                    def __exit__(self, *exc):
                        return self._cur.__exit__(*exc)

                    def execute(self, sql, params=None):
                        text = str(sql)
                        if "raw_sem" in text or "semantic_raw" in text:
                            # Run EXPLAIN with the exact transaction settings issued by search()
                            # (no test-only planner overrides).
                            self._cur.execute("EXPLAIN " + text, params)
                            captured["plan"] = "\n".join(
                                str(next(iter(row.values()))) for row in self._cur.fetchall()
                            )
                            return None
                        return self._cur.execute(sql, params)

                    def fetchall(self):
                        return []

                conn.cursor = lambda *ca, **ck: _ExplainCursor(real_cursor(*ca, **ck))
                return conn

            context = SearchAccessContext(
                tenant_id=tenant_id,
                environment="paper",
                access_scopes=["public"],
                license_scopes=["internal", "open", "collector_public_web"],
            )
            filters = SearchFilters(source_types=["research_paper"])
            with patch.object(self.backend.embedding_engine, "embed_query", return_value=query_vec):
                for mode in ("semantic", "hybrid"):
                    captured.clear()
                    with patch.object(self.backend, "_get_connection", side_effect=explain_conn):
                        self.backend.search(
                            query="hnsw index scan plan",
                            mode=mode,
                            access_context=context,
                            filters=filters,
                            limit=5,
                        )
                    plan = captured.get("plan", "")
                    self.assertIn("Index Scan using idx_search_retrieval_embedding", plan, f"{mode} plan:\n{plan}")
        finally:
            self._delete_tenant_rows(tenant_id)

    def test_filtered_minority_eligible_query_returns_top_k_in_distance_order(self):
        tenant_id = f"test-hnsw-minority-{uuid.uuid4().hex[:8]}"
        prefix = f"hnswmin-{uuid.uuid4().hex[:8]}"
        query_vec = self._unit_vector(0.0)
        # 120 ineligible rows strictly closer to query_vec than all 6 eligible rows
        # (exceeds ef_search=40 and hybrid candidate_limit=60 so iterative scan is required).
        ineligible = [
            self._hnsw_record(
                doc_id=f"{prefix}-ineligible-{i}",
                tenant_id=tenant_id,
                license_scope="internal",
                embedding=self._unit_vector(0.001 * (i + 1)),
            )
            for i in range(120)
        ]
        eligible = [
            self._hnsw_record(
                doc_id=f"{prefix}-open-{j}",
                tenant_id=tenant_id,
                license_scope="open",
                embedding=self._unit_vector(0.40 + 0.10 * j),
            )
            for j in range(6)
        ]
        self.backend.index_documents(ineligible + eligible)
        try:
            context = SearchAccessContext(
                tenant_id=tenant_id,
                environment="paper",
                access_scopes=["public"],
                license_scopes=["open"],
            )
            expected_ids = [f"{prefix}-open-{j}" for j in range(5)]
            with patch.object(self.backend.embedding_engine, "embed_query", return_value=query_vec):
                sem_hits = self.backend.search(
                    query="unmatchedtokenforsemanticordering",
                    mode="semantic",
                    access_context=context,
                    limit=5,
                )
                self.assertEqual([h.id for h in sem_hits], expected_ids)
                sem_scores = [h.component_scores["semantic_cosine_score"] for h in sem_hits]
                self.assertEqual(sem_scores, sorted(sem_scores, reverse=True))
                self.assertGreater(sem_scores[0], sem_scores[-1])

                hyb_hits = self.backend.search(
                    query="unmatchedtokenforhybridordering",
                    mode="hybrid",
                    access_context=context,
                    limit=5,
                )
                self.assertEqual([h.id for h in hyb_hits], expected_ids)
                hyb_scores = [h.component_scores["semantic_score"] for h in hyb_hits]
                self.assertEqual(hyb_scores, sorted(hyb_scores, reverse=True))
                self.assertGreater(hyb_scores[0], hyb_scores[-1])
        finally:
            self._delete_tenant_rows(tenant_id)


class TestSemanticCandidateHnswQueryShape(unittest.TestCase):
    """Database-free contract tests for semantic candidate HNSW query shape and settings."""

    def _capture_executed(self, mode: str, *, limit: int = 10) -> list[str]:
        engine = MagicMock(dimension=1024)
        engine.is_ready.return_value = True
        engine.embed_query.return_value = [0.0] * 1024
        backend = PostgresRetrievalBackend(dsn="postgresql://unused", embedding_engine=engine)
        executed: list[str] = []
        cur = MagicMock()
        cur.execute.side_effect = lambda sql, *a, **k: executed.append(str(sql))
        cur.fetchall.return_value = []
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        context = SearchAccessContext(
            tenant_id="tenant-dev",
            environment="paper",
            access_scopes=["public"],
            license_scopes=["internal", "open", "collector_public_web"],
        )
        with patch.object(backend, "_get_connection", return_value=conn), patch(
            "services.search.pg_retrieval._format_lexical_query", return_value="case file evidence"
        ):
            backend.search(query="case file evidence", mode=mode, access_context=context, limit=limit)
        return executed

    @staticmethod
    def _extract_cte(sql: str, cte_name: str) -> str:
        match = re.search(rf"\b{cte_name}\s+AS(?:\s+MATERIALIZED)?\s*\(", sql)
        if not match:
            raise AssertionError(f"CTE {cte_name!r} not found in SQL:\n{sql}")
        start = match.end()
        depth = 1
        idx = start
        while idx < len(sql) and depth > 0:
            ch = sql[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            idx += 1
        if depth != 0:
            raise AssertionError(f"Unbalanced parentheses in CTE {cte_name!r}")
        return sql[start : idx - 1]

    def test_semantic_candidate_cte_orders_by_distance_only_and_keeps_post_limit_tiebreaks(self):
        sem_sql = self._capture_executed("semantic")[-1]
        raw_sem = self._extract_cte(sem_sql, "raw_sem")
        order_match = re.search(r"ORDER BY\s+([^\n]+)", raw_sem)
        self.assertIsNotNone(order_match, raw_sem)
        self.assertEqual(order_match.group(1).strip(), "(embedding <=> %(query_vector)s::vector) ASC")
        self.assertIn("ROW_NUMBER() OVER (ORDER BY sem_score DESC, updated_at DESC) AS sem_rank", sem_sql)
        self.assertIn("ORDER BY sem_score DESC, updated_at DESC;", sem_sql)

        hyb_sql = self._capture_executed("hybrid")[-1]
        semantic_raw = self._extract_cte(hyb_sql, "semantic_raw")
        hyb_order_match = re.search(r"ORDER BY\s+([^\n]+)", semantic_raw)
        self.assertIsNotNone(hyb_order_match, semantic_raw)
        self.assertEqual(hyb_order_match.group(1).strip(), "(embedding <=> %(query_vector)s::vector) ASC")
        # Both post-LIMIT orderings still break ties by update time.
        lexical_raw = self._extract_cte(hyb_sql, "lexical_raw")
        self.assertIn("ORDER BY lex_score DESC, updated_at DESC", lexical_raw)
        self.assertIn("ORDER BY f.raw_rrf DESC, p.updated_at DESC", hyb_sql)

    def test_iterative_scan_settings_issued_in_query_transaction(self):
        cases = (
            ("semantic", 10, 40),
            ("semantic", 75, 75),
            ("hybrid", 10, 60),
            ("hybrid", 25, 125),
            ("hybrid", 500, 1000),
        )
        for mode, limit, expected_ef in cases:
            executed = self._capture_executed(mode, limit=limit)
            normalized = [" ".join(stmt.lower().split()) for stmt in executed]
            tenant_idx = next(i for i, s in enumerate(normalized) if "set_config('pantheon.current_tenant'" in s)
            iter_idx = next(i for i, s in enumerate(normalized) if s == "set local hnsw.iterative_scan = relaxed_order")
            ef_idx = next(i for i, s in enumerate(normalized) if s == f"set local hnsw.ef_search = {expected_ef}")
            sort_idx = next(i for i, s in enumerate(normalized) if s == "set local enable_sort = off")
            jit_idx = next(i for i, s in enumerate(normalized) if s == "set local jit = off")
            query_idx = len(executed) - 1
            self.assertLess(tenant_idx, iter_idx)
            self.assertLess(iter_idx, query_idx)
            self.assertLess(ef_idx, query_idx)
            self.assertLess(sort_idx, query_idx)
            self.assertLess(jit_idx, query_idx)

        for lex_mode in ("keyword", "full_text"):
            executed = self._capture_executed(lex_mode, limit=10)
            self.assertFalse(any("hnsw." in stmt.lower() for stmt in executed), lex_mode)
            self.assertFalse(any("enable_sort" in stmt.lower() for stmt in executed), lex_mode)
            self.assertIn("ORDER BY lex_score DESC, updated_at DESC", executed[-1])

    def test_eligibility_precedes_both_candidate_limits(self):
        required_predicates = (
            "is_active = TRUE",
            "tenant_id = %(tenant_id)s::text",
            "environment_scope",
            "access_scope",
            "license_scope = ANY(%(license_scopes)s::text[])",
            "entitlement_tags",
            "persona_id",
            "workspace_id",
            "role_scope",
            "sensitivity = ANY(%(sensitivity)s::text[])",
            "capital_pool_scope",
            "source_type = ANY(%(source_types)s::text[])",
            "asset_class",
            "strategy_id",
            "event_time",
            "available_time",
            "include_test_origin",
            "index_test_origin_key",
        )
        for mode, cte_name in (("semantic", "raw_sem"), ("hybrid", "semantic_raw"), ("hybrid", "lexical_candidates")):
            cte = self._extract_cte(self._capture_executed(mode)[-1], cte_name)
            for predicate in required_predicates:
                self.assertIn(predicate, cte.split("LIMIT")[0], f"{mode}/{cte_name} missing {predicate}")

    def test_hybrid_bounds_matching_rows_before_ranking(self):
        sql = self._capture_executed("hybrid")[-1]
        self.assertIn("lexical_candidates AS MATERIALIZED", sql)
        window = self._extract_cte(sql, "lexical_candidates")
        self.assertNotIn("ts_rank_cd", window)
        self.assertIn("tsv @@ ", window)
        self.assertTrue(" ".join(window.split()).endswith("ORDER BY updated_at DESC, id LIMIT %(lexical_window)s"))
        ranked = self._extract_cte(sql, "lexical_raw")
        self.assertIn("FROM lexical_candidates", ranked)
        self.assertIn("ts_rank_cd", ranked)
        self.assertIn("LIMIT %(candidate_limit)s", ranked)


SENTENCE = "鴻海（2317）近期營收、股價動能與下跌風險"


class TestKeywordTermsAndQueryStatementLimit(unittest.TestCase):
    """Database-free contract: any-term keyword SQL, bound parameters, query-only statement limit."""

    def _run(self, mode: str, **kwargs):
        engine = MagicMock(dimension=1024)
        engine.is_ready.return_value = True
        engine.embed_query.return_value = [0.0] * 1024
        backend = PostgresRetrievalBackend(dsn="postgresql://unused", embedding_engine=engine)
        executed: list[tuple[str, object]] = []
        cur = MagicMock()
        cur.execute.side_effect = lambda sql, params=None: executed.append((str(sql), params))
        cur.fetchall.return_value = []
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        context = SearchAccessContext(
            tenant_id="tenant-dev", environment="paper", access_scopes=["research"],
            license_scopes=["internal", "open", "collector_public_web"],
        )
        with patch.object(backend, "_get_connection", return_value=conn), patch(
            "services.search.pg_retrieval._format_lexical_query",
            side_effect=lambda text: " ".join(str(text).replace("（", " ").replace("）", " ").replace("、", " ").split()),
        ), patch("services.search.pg_retrieval.lexical_text", side_effect=lambda text: str(text)):
            backend.search(query=SENTENCE, mode=mode, access_context=context, limit=8, **kwargs)
        return executed

    def test_statement_limit_is_local_to_the_query_transaction_and_precedes_the_search_sql(self):
        from services.search.filters import INDEX_WRITE_STATEMENT_TIMEOUT_MS, QUERY_READ_STATEMENT_TIMEOUT_MS

        for mode in ("keyword", "full_text", "semantic", "hybrid"):
            executed = self._run(mode)
            statements = [" ".join(sql.split()) for sql, _ in executed]
            self.assertIn(f"SET LOCAL statement_timeout = {QUERY_READ_STATEMENT_TIMEOUT_MS}", statements)
            self.assertLess(
                statements.index(f"SET LOCAL statement_timeout = {QUERY_READ_STATEMENT_TIMEOUT_MS}"),
                len(statements) - 1,
            )
        self.assertEqual(QUERY_READ_STATEMENT_TIMEOUT_MS, 6000)
        # index writes and every other statement keep the connection-level limit they had
        import inspect
        import services.search.pg_retrieval as module
        source = inspect.getsource(module.PostgresRetrievalBackend._get_connection)
        self.assertIn("statement_timeout={INDEX_WRITE_STATEMENT_TIMEOUT_MS}", source)
        self.assertEqual(INDEX_WRITE_STATEMENT_TIMEOUT_MS, 10000)

    def test_hybrid_case_file_window(self):
        _, params = self._run("hybrid", keyword_terms=["鴻海", "2317"])[-1]
        self.assertEqual(params["lexical_window"], 240)
        self.assertEqual(params["candidate_limit"], 60)

    def test_without_keyword_terms_the_keyword_leg_uses_the_query(self):
        for mode in ("keyword", "hybrid"):
            sql, params = self._run(mode)[-1]
            self.assertEqual(sql.count("plainto_tsquery('simple', %(lexical_query)s)"), 2)
            self.assertNotIn("keyword_term_", sql)
            self.assertNotIn("||", sql.replace("OR EXISTS", ""))
            self.assertFalse([k for k in params if k.startswith("keyword_term_")])
        sql, _ = self._run("keyword", keyword_terms=None)[-1]
        self.assertNotIn("keyword_term_", sql)
        sql, _ = self._run("keyword", keyword_terms=[])[-1]
        self.assertNotIn("keyword_term_", sql)

    def test_keyword_terms_become_one_bound_plainto_tsquery_each_joined_by_or(self):
        hostile = "鴻海 & !(x) | y:*"
        for mode in ("keyword", "full_text", "hybrid"):
            sql, params = self._run(mode, keyword_terms=["鴻海", "2317", hostile])[-1]
            expected = (
                "(plainto_tsquery('simple', %(keyword_term_0)s) || plainto_tsquery('simple', %(keyword_term_1)s)"
                " || plainto_tsquery('simple', %(keyword_term_2)s))"
            )
            self.assertIn(f"tsv @@ {expected}", sql)
            self.assertIn(f"ts_rank_cd(tsv, {expected})", sql)
            self.assertNotIn("%(lexical_query)s", sql)
            self.assertEqual(params["keyword_term_0"], "鴻海")
            self.assertEqual(params["keyword_term_1"], "2317")
            # caller text only ever travels as a bound parameter, never inside the SQL text
            self.assertEqual(params["keyword_term_2"], hostile)
            self.assertNotIn("鴻海", sql)
            self.assertNotIn("!(x)", sql)
            # the vector leg keeps using the query
            if mode == "hybrid":
                self.assertEqual(params["query"], SENTENCE)

    def test_filters_are_identical_with_and_without_keyword_terms(self):
        base_sql, _ = self._run("hybrid")[-1]
        term_sql, _ = self._run("hybrid", keyword_terms=["鴻海", "2317"])[-1]
        normalise = lambda sql: " ".join(sql.replace("plainto_tsquery('simple', %(lexical_query)s)", "TSQ").split())
        # both legs keep the byte-identical eligibility WHERE clause; only the tsquery expression differs
        self.assertEqual(
            base_sql.count("is_active = TRUE"), term_sql.count("is_active = TRUE"),
        )
        stripped = " ".join(
            term_sql.replace(
                "(plainto_tsquery('simple', %(keyword_term_0)s) || plainto_tsquery('simple', %(keyword_term_1)s))", "TSQ"
            ).split()
        )
        self.assertEqual(normalise(base_sql), stripped)


_RESEARCH_ROWS = (
    # (suffix, title, license, access, entitlement tags, metadata extra, active)
    ("target", "[情報] 2317 鴻海 115年11月營收", "collector_public_web", ["research"], ["social-research"], {}, True),
    ("no-license", "[情報] 2317 鴻海 授權未開放的營收", "vendor", ["research"], ["social-research"], {}, True),
    ("no-entitlement", "[情報] 2317 鴻海 需另外授權的營收", "collector_public_web", ["research"], ["private-research"], {}, True),
    ("test-origin", "[情報] 2317 鴻海 測試來源營收", "collector_public_web", ["research"], ["social-research"],
     {"connector_id": "conn-l12-e2e-probe"}, True),
    ("no-access", "[情報] 2317 鴻海 風控限定營收", "collector_public_web", ["risk-committee"], ["social-research"], {}, True),
    ("inactive", "[情報] 2317 鴻海 已下架營收", "collector_public_web", ["research"], ["social-research"], {}, False),
    ("other-stock", "[情報] 2330 台積電 法說會", "collector_public_web", ["research"], ["social-research"], {}, True),
)


class TestKeywordTermsOnRealPostgres(unittest.TestCase):
    """Real PostgreSQL + pgvector: the 2026-12-10 case-file sentence finds the 2317 revenue row through the keyword leg."""

    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
        cls.reason = None if cls.dsn else "Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration"
        if cls.dsn:
            from services.search.zh_segmentation import _tokenizer
            try:
                _tokenizer.cache_clear()
                engine = MagicMock(dimension=1024)
                engine.is_ready.return_value = True
                cls.vector = [1.0] + [0.0] * 1023
                engine.embed_query.return_value = cls.vector
                cls.backend = PostgresRetrievalBackend(cls.dsn, embedding_engine=engine)
                cls.backend.setup_schema()
                from services.search.zh_segmentation import lexical_text
                lexical_text("鴻海")
            except Exception as exc:  # no database or no segmentation dictionary in this environment
                cls.reason = f"integration environment unavailable: {exc}"

    def setUp(self):
        if self.reason:
            self.skipTest(self.reason)
        self.tenant = f"kw-terms-{uuid.uuid4().hex[:10]}"
        records = [
            RetrievalIndexRecord(
                id=f"row-{suffix}", record_kind="knowledge_object", tenant_id=self.tenant, title=title,
                search_text=f"{title}。公開網路蒐集的摘要。", environment_scope=["paper"], access_scope=access,
                license_scope=license_scope, source_type="social", sensitivity="internal",
                content_ref=f"https://example.test/{suffix}", embedding=self.vector,
                metadata={"entitlement_tags": tags, **extra},
            )
            for suffix, title, license_scope, access, tags, extra, _ in _RESEARCH_ROWS
        ]
        self.assertEqual(self.backend.upsert_documents(records), len(records))
        for suffix, *_rest, active in _RESEARCH_ROWS:
            if not active:
                self.backend.delete_document(f"row-{suffix}", tenant_id=self.tenant)
        self.context = SearchAccessContext(
            tenant_id=self.tenant, persona_id="p1", workspace_id=self.tenant, environment="paper",
            access_scopes=["research"], license_scopes=["internal", "open", "collector_public_web"],
            entitlements=["social-research"],
        )
        self.filters = SearchFilters(source_types=("social",))

    def tearDown(self):
        if not self.reason:
            for suffix, *_ in _RESEARCH_ROWS:
                self.backend.delete_document(f"row-{suffix}", tenant_id=self.tenant, hard=True)

    def _search(self, mode, **kwargs):
        return self.backend.search(
            query=SENTENCE, mode=mode, context=self.context, filters=self.filters, top_k=20, **kwargs)

    def test_sentence_alone_matches_nothing_on_the_keyword_leg(self):
        self.assertEqual(self._search("keyword"), [])

    def test_broad_hybrid_query_ranks_only_the_latest_eligible_matches(self):
        # 7,161 matches, followed by newer denied matches and non-matches.
        # A strong match just inside the window must outrank newer rows, and
        # the even stronger one immediately outside must not reach RRF.
        import psycopg

        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("SELECT set_config('pantheon.current_tenant', %s, false)", (self.tenant,))
            try:
                conn.execute("""
                    INSERT INTO search_retrieval_index
                        (tenant_id, id, record_kind, source_type, license_scope, title,
                         search_text, lexical_text, updated_at)
                    SELECT %s, 'news-' || n, 'knowledge_object', 'news',
                           CASE WHEN n BETWEEN 7162 AND 7461 THEN 'vendor' ELSE 'internal' END,
                           'news', 'news',
                           CASE WHEN n = 6921 THEN repeat('2330 ', 20)
                                WHEN n = 6922 THEN repeat('2330 ', 10)
                                WHEN n <= 7080 THEN '台積電'
                                WHEN n <= 7461 THEN '2330' ELSE 'unrelated' END,
                           now() + n * interval '1 second'
                    FROM generate_series(1, 7761) n
                """, (self.tenant,))
                hits = self.backend.search(
                    query="台積電 2330", mode="hybrid", context=self.context, top_k=8,
                    filters=SearchFilters(source_types=("news",)), keyword_terms=["台積電", "2330"],
                )
                self.assertEqual([hit.id for hit in hits], ["news-6922", *(f"news-{i}" for i in range(7161, 7154, -1))])
            finally:
                conn.execute("DELETE FROM search_retrieval_index WHERE tenant_id = %s AND source_type = 'news'",
                             (self.tenant,))

    def test_keyword_terms_find_the_revenue_row_and_every_filter_still_applies(self):
        hits = self._search("keyword", keyword_terms=["鴻海", "2317"])
        self.assertEqual([h.id for h in hits], ["row-target"])
        self.assertEqual(hits[0].title, "[情報] 2317 鴻海 115年11月營收")
        self.assertEqual(hits[0].ranker_version, "postgres-fts-v1")
        self.assertIsNotNone(hits[0].component_scores["rank"])
        self.assertIn("鴻海", hits[0].matched_terms)

    def test_any_one_term_is_enough_but_unrelated_terms_do_not_match(self):
        self.assertEqual([h.id for h in self._search("keyword", keyword_terms=["2317"])], ["row-target"])
        self.assertEqual([h.id for h in self._search("keyword", keyword_terms=["鴻海"])], ["row-target"])
        self.assertEqual([h.id for h in self._search("keyword", keyword_terms=["不存在的詞"])], [])
        self.assertEqual(
            sorted(h.id for h in self._search("keyword", keyword_terms=["2317", "2330"])),
            ["row-other-stock", "row-target"],
        )

    def test_hybrid_ranks_the_row_through_the_keyword_leg_while_the_vector_leg_still_uses_query(self):
        without = {h.id: h for h in self._search("hybrid")}
        self.assertIn("row-target", without)  # reached by the vector leg alone
        self.assertIsNone(without["row-target"].component_scores["lexical_rank"])
        with_terms = {h.id: h for h in self._search("hybrid", keyword_terms=["鴻海", "2317"])}
        self.assertEqual(with_terms["row-target"].component_scores["lexical_rank"], 1)
        self.assertIsNotNone(with_terms["row-target"].component_scores["semantic_rank"])
        for refused in ("row-no-license", "row-no-entitlement", "row-test-origin", "row-no-access", "row-inactive"):
            self.assertNotIn(refused, with_terms, refused)
            self.assertNotIn(refused, without, refused)
        self.assertGreater(
            with_terms["row-target"].component_scores["rrf_score"], without["row-target"].component_scores["rrf_score"])

    def test_tsquery_syntax_in_a_term_is_data_not_syntax(self):
        for hostile in ("鴻海 & !(x) | y:*", "' ; DROP TABLE search_retrieval_index; --", "!!", "(((", "a:*b"):
            self._search("keyword", keyword_terms=[hostile])  # must neither raise nor widen the match
            self.assertEqual([h.id for h in self._search("keyword", keyword_terms=[hostile]) if h.id != "row-target"], [])


class TestOneRowPerPageHelpers(unittest.TestCase):
    """Database-free contract tests for one-row-per-page key extraction and deterministic ordering."""

    def test_page_dedupe_key_applies_only_to_news_social_paper_with_non_empty_key(self):
        from services.search.pg_retrieval import page_dedupe_key

        for st in ("news", "social", "paper"):
            rec = RetrievalIndexRecord(
                id="r1", record_kind="knowledge_object", title="t", search_text="s",
                source_type=st, metadata={"source_dedupe_key": "  url:https://example.test/p  "},
            )
            self.assertEqual(page_dedupe_key(rec), "url:https://example.test/p")
            blank = RetrievalIndexRecord(
                id="r2", record_kind="knowledge_object", title="t", search_text="s",
                source_type=st, metadata={"source_dedupe_key": "   "},
            )
            self.assertIsNone(page_dedupe_key(blank))
        for excluded in ("macro", "market", "internal_note"):
            rec = RetrievalIndexRecord(
                id="r3", record_kind="knowledge_object", title="t", search_text="s",
                source_type=excluded, metadata={"source_dedupe_key": "series:TW_CPI"},
            )
            self.assertIsNone(page_dedupe_key(rec))

    def test_capture_order_key_matches_newest_first_sql_including_pre_1970_and_nulls(self):
        from services.search.pg_retrieval import capture_order_key

        rows = [
            ("ko-evi-005121a7a7b5855b-7229d5c27dd7", "2026-12-05T18:18:45Z", "2026-11-12T06:18:44Z"),
            ("ko-evi-008995b414afea16-d33cb40c2381", "2026-11-25T12:19:28Z", "2026-11-12T06:18:44Z"),
            ("ko-evi-00ce4a56cd24d990-4d5b172c788f", "2026-11-11T06:17:45Z", "2026-11-12T06:18:44Z"),
        ]
        winner = max(rows, key=lambda r: capture_order_key(r[1], r[2], r[0]))
        self.assertEqual(winner[0], "ko-evi-005121a7a7b5855b-7229d5c27dd7")
        # Pre-1970 timestamp beats NULL (NULLS LAST).
        self.assertGreater(
            capture_order_key("1965-01-01T00:00:00Z", None, "a"),
            capture_order_key(None, "2026-12-10T00:00:00Z", "z"),
        )
        # Tie on event_time and available_time breaks deterministically by id DESC.
        self.assertGreater(
            capture_order_key("2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z", "ko-b"),
            capture_order_key("2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z", "ko-a"),
        )


class TestRetireMarketRowsContract(unittest.TestCase):
    """Database-free contract tests for Phase D retiring market rows alongside duplicate pages."""

    def test_retire_superseded_duplicates_shares_bounded_limit_with_market_retirement(self):
        from services.search.pg_retrieval import _RETIRE_MARKET_SQL, _RETIRE_SQL

        executed: list[tuple[str, object]] = []
        fetch_results = iter([
            {"retired": 12, "total_duplicates": 12},
            {"retired": 38, "total_market": 100},
        ])

        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.__exit__.return_value = False
        cur.execute.side_effect = lambda sql, params=None: executed.append((sql, params))
        cur.fetchone.side_effect = lambda: next(fetch_results)

        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        conn.cursor.return_value = cur

        engine = MagicMock(dimension=1024)
        backend = PostgresRetrievalBackend(dsn="postgresql://unused", embedding_engine=engine)
        with patch.object(backend, "_get_connection", return_value=conn):
            result = backend.retire_superseded_duplicates("default", 50)

        self.assertEqual(result, {"retired": 50, "remaining": 62})
        sqls = [(sql, params) for sql, params in executed if isinstance(params, dict)]
        self.assertEqual(len(sqls), 2)
        self.assertEqual(sqls[0], (_RETIRE_SQL, {"tenant_id": "default", "limit": 50}))
        self.assertEqual(sqls[1], (_RETIRE_MARKET_SQL, {"tenant_id": "default", "limit": 38}))
        self.assertIn("source_type = 'market'", _RETIRE_MARKET_SQL)
        self.assertIn("is_active = FALSE, embedding = NULL, superseded_by = NULL", _RETIRE_MARKET_SQL)
        conn.commit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
