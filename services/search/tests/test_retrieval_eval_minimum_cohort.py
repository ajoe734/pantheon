"""Pre-replay minimum qualified cohort and authenticity gate regressions for run_retrieval_eval."""
from __future__ import annotations

from datetime import datetime, timezone
from itertools import permutations
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem, JsonlEvidenceRepository
from services.knowledge.evidence.models import KnowledgeObject
from services.search import pg_store
from services.search.evaluation import replay_rankings, run_retrieval_eval as runner
from services.search.evaluation.replay_context import build_replay_context
from services.search.filters import SearchAccessContext, SearchRequest
from services.search.index_pipeline import _knowledge_object_to_retrieval_record
from services.source_ingestion.connectors import SourceRecord

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
VOCAB = ("營收", "法說", "毛利", "訂單", "庫存", "匯率", "殖利", "擴產")
QUERIES = [" ".join(words) for words in permutations(VOCAB, 3)][:160]
KEY = b"minimum-cohort-test-signing-key"


def _corpus(path: Path) -> JsonlEvidenceRepository:
    repository = JsonlEvidenceRepository(path)
    common = " ".join(VOCAB)
    source = SourceRecord(
        source_id="src-long",
        connector_id="notes",
        source_type="internal_note",
        title="long",
        content_ref="note://long",
        metadata={"tenant_id": "default", "access_scope": ["research"]},
    )
    item = EvidenceItem(
        evidence_item_id="evi-long",
        source_id=source.source_id,
        item_type="text_chunk",
        content_ref="note://long#1",
        citation_label="long#1",
        body=common,
        access_scope=["research"],
        metadata={"tenant_id": "default"},
    )
    bundle = EvidenceBundleBuilder(repository).build_bundle(
        source_records=[source],
        evidence_items=[item],
        summary="long",
        created_by="test",
        evidence_bundle_id="bundle-long",
    )
    repository.add_knowledge_object(
        KnowledgeObject(
            knowledge_object_id="ko-long",
            source_id=source.source_id,
            evidence_item_id=item.evidence_item_id,
            evidence_bundle_id=bundle.evidence_bundle_id,
            title="long",
            text=common,
            source_type="internal_note",
            license_scope="internal",
            access_scope=["research"],
            metadata={"tenant_id": "default", "relevance_score": 0.5},
        )
    )
    return repository


def _row(
    index: int,
    *,
    query_log_id: str | None = None,
    query_text: str | None = None,
    retrieval_mode: str = "hybrid",
    tenant_id: str = "default",
    persona_id: str | None = "owner",
    persona_private: bool = True,
    origin: str = "live_request",
    request_id: str | None = None,
    source_event_id: str | None = None,
    caller_decision_type: str | None = None,
    returned_source_event_ids: list[str] | None = None,
    returned_ids: list[str] | None = None,
) -> dict:
    return {
        "query_log_id": query_log_id or f"q{index}",
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "workspace_id": "w1",
        "persona_private": persona_private,
        "origin": origin,
        "request_id": request_id if request_id is not None else f"r-{index}",
        "query_text": query_text if query_text is not None else QUERIES[index],
        "recorded_at": NOW,
        "retrieval_mode": retrieval_mode,
        "model_name": "test-vectors",
        "returned_ids": returned_ids if returned_ids is not None else ["ko-long"],
        "returned_source_event_ids": (
            returned_source_event_ids if returned_source_event_ids is not None else ["evi-long"]
        ),
        "latency_ms": 5.0,
        **({"source_event_id": source_event_id} if source_event_id is not None else {}),
        **({"caller_decision_type": caller_decision_type} if caller_decision_type is not None else {}),
    }


def _signed_context(row: dict) -> dict:
    context = SearchAccessContext(
        tenant_id=row["tenant_id"],
        persona_id=row["persona_id"],
        workspace_id=row["workspace_id"],
        access_scopes=("research",),
    )
    request = SearchRequest(
        query=row["query_text"],
        request_id=row["request_id"],
        retrieval_mode=row["retrieval_mode"],
        persona_id=context.persona_id,
        workspace_id=context.workspace_id,
    )
    return build_replay_context(
        request,
        context,
        query_log_id=row["query_log_id"],
        signing_key=KEY,
        query_text=row["query_text"],
    )


class _SpyIndex:
    embedding_engine = SimpleNamespace(model_name="test-vectors", manifest={"revision": "test"})

    def __init__(self, repository: JsonlEvidenceRepository, *, broken_mode: str | None = None, calls: list[str] | None = None):
        self.repository = repository
        self.objects = repository.list_knowledge_objects()
        self.broken_mode = broken_mode
        self.calls = calls if calls is not None else []

    def search(self, *, query, context, filters, top_k, mode, record_kind, exclude_ids=(), keyword_terms=()):
        self.calls.append(mode)
        if mode == self.broken_mode:
            raise RuntimeError("boom")
        ranker = {
            "full_text": "postgres-fts-v1",
            "semantic": "postgres-pgvector-v1",
            "hybrid": "postgres-hybrid-rrf-v1",
        }[mode]
        records = {
            o.knowledge_object_id: _knowledge_object_to_retrieval_record(o, self.repository)
            for o in self.objects
        }
        return [
            SimpleNamespace(
                id=o.knowledge_object_id,
                ranker_version=ranker,
                score=0.5,
                component_scores={},
                matched_terms=(),
                metadata={},
                evidence_item_id=o.evidence_item_id,
                evidence_bundle_id=o.evidence_bundle_id,
                title=records[o.knowledge_object_id].title,
                search_text=records[o.knowledge_object_id].search_text,
            )
            for o in self.objects
            if o.knowledge_object_id not in set(exclude_ids or ())
        ][:top_k]


def _install_pipeline_spies(monkeypatch, repository: JsonlEvidenceRepository | None = None):
    counts = {
        "replay_batch": 0,
        "backend_init": 0,
        "backend_search": 0,
        "evidence_repo": 0,
        "evaluate": 0,
    }
    orig_replay_batch = runner.replay_batch
    orig_build_repo = pg_store.build_search_evidence_repository
    orig_evaluate = runner._evaluate

    def spy_replay_batch(*args, **kwargs):
        counts["replay_batch"] += 1
        return orig_replay_batch(*args, **kwargs)

    class _CountingBackend:
        def __init__(self, dsn: str):
            counts["backend_init"] += 1
            if repository is None:
                raise AssertionError("ReplayReadOnlyBackend should not be initialized")
            self._inner = _SpyIndex(repository)
            self.embedding_engine = self._inner.embedding_engine

        def search(self, **kwargs):
            counts["backend_search"] += 1
            return self._inner.search(**kwargs)

    def spy_build_repo(*args, **kwargs):
        counts["evidence_repo"] += 1
        return orig_build_repo(*args, **kwargs)

    def spy_evaluate(*args, **kwargs):
        counts["evaluate"] += 1
        return orig_evaluate(*args, **kwargs)

    monkeypatch.setattr(runner, "replay_batch", spy_replay_batch)
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", _CountingBackend)
    monkeypatch.setattr(pg_store, "build_search_evidence_repository", spy_build_repo)
    monkeypatch.setattr(runner, "_evaluate", spy_evaluate)
    return counts


def _signed_case_file(*, tenant_id: str, persona_id: str, decision_type: str, evidence_ids: list[str],
                      search_request_id: str | None = None) -> dict:
    body = {
        "schema_version": "decision_case_file.v1",
        "composed_at": "2026-12-03T10:00:00+00:00",
        "subject": {
            "decision_type": decision_type,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "strategy_family": "fam-a",
            "underlyings": ["2330"],
            "instrument_class": "equity",
            "member_artifact_refs": ["reg-1"],
            "backtest_run_refs": [],
            "regime_tag": "trend",
        },
        "caller": {"actor_id": "persona-cycle-controller", "is_subject_persona": True},
        "lesson_query": {"query": "fam-a 2330", "tags": ["family:fam-a"]},
        "budgets": {"max_items_per_group": 8, "max_excerpt_chars": 400, "max_total_chars": 12000},
        "groups": {
            "facts": {"status": "empty", "items": [], "truncated": False, "unavailable": []},
            "similar_history": {"status": "empty", "items": [], "truncated": False, "unavailable": []},
            "lessons": {"status": "empty", "items": [], "truncated": False, "unavailable": []},
            "evidence": {
                "status": "ok",
                "items": [
                    {
                        "item_id": f"evidence:search_excerpt:{eid}",
                        "group": "evidence",
                        "kind": "search_excerpt",
                        "source_owner": "search",
                        "source_id": eid,
                        "excerpt": f"excerpt {eid}",
                        "retrieval_score": 0.9,
                        "retrieval_mode": "hybrid",
                        "subject_fields": {},
                    }
                    for eid in evidence_ids
                ],
                "truncated": False,
                "unavailable": [],
            },
        },
        "execution_may_read": False,
    }
    if search_request_id:
        body["groups"]["evidence"]["search_request_id"] = search_request_id
    digest = runner._case_file_digest(body)
    return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}


def _meeting_request(key):
    event = f"mtg-{key}"
    return {
        "source_event_id": event,
        "request_id": f"case-file-meeting-{event}",
        "caller_decision_type": "consult",
    }


def _install_meetings(monkeypatch, citations, *, tenant="default", persona="owner"):
    """Supply closed owner decisions at the read boundary, keeping real receipt checks."""
    meetings = {}
    for key, sources in citations.items():
        request = _meeting_request(key)
        event = request["source_event_id"]
        meetings[event] = {
            "meeting_id": event,
            "tenant_id": tenant,
            "status": "closed",
            "case_file": _signed_case_file(
                tenant_id=tenant, persona_id=persona, decision_type="consult",
                evidence_ids=sorted(sources), search_request_id=request["request_id"],
            ),
            "synthesis": {"proposals": [{
                "citations": [f"evidence:search_excerpt:{source}" for source in sorted(sources)]
            }]},
        }

    def get_meeting(self, event):
        return (meetings[event], None) if event in meetings else (None, "http_404")

    monkeypatch.setattr(runner.OwnerReceiptReader, "get_meeting", get_meeting)
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: runner.OwnerEvidenceConfig())
    return meetings


def _install_log(monkeypatch, rows, *, truncated=False, duplicates=()):
    meta = {"queries_scanned": len(rows), "queries_truncated": truncated, "duplicate_source_event_ids": duplicates}
    monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **kw: (rows, meta))


def _install_cited_cohort(monkeypatch, rows, *, citations=None, truncated=False):
    """Bind each cited row to a distinct owner event before signing replay contexts."""
    if citations is None:
        citations = {row["query_log_id"]: {"evi-long"} for row in rows}
    for row in rows:
        key = row["query_log_id"]
        if key in citations:
            row.update(_meeting_request(key))
    _install_meetings(monkeypatch, citations)
    _install_log(monkeypatch, rows, truncated=truncated)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    monkeypatch.setenv(replay_rankings.SIGNING_KEY_ENV, KEY.decode())
    monkeypatch.setattr(replay_rankings, "lexical_text", str)


@pytest.mark.parametrize("count", [0, 1, 149])
def test_cli_below_threshold_stops_before_replay_backend_evidence_and_ranx(tmp_path, monkeypatch, capsys, count):
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i) for i in range(count)]
    _install_cited_cohort(monkeypatch, rows)
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}), encoding="utf-8")
    report_path = tmp_path / "report.json"

    counts = _install_pipeline_spies(monkeypatch, repository)

    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
        "--report", str(report_path),
    ])
    assert code == 2
    assert counts == {"replay_batch": 0, "backend_init": 0, "backend_search": 0, "evidence_repo": 0, "evaluate": 0}

    report = json.loads(capsys.readouterr().out)
    assert report == json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "unavailable"
    assert report["reason"] == f"Only {count} real labelled queries recorded; need at least 150"
    assert report["replay"] == []
    assert report["comparison"]["status"] == "incomplete"
    assert report["comparison"]["batch_queries"] == count
    assert report["comparison"]["metrics"] == []
    assert {"reason": "batch_below_threshold", "queries": count, "required": 150} in report["comparison"]["missing"]
    assert report["comparison"]["missing"][-1] == {"reason": "scoring_unavailable", "detail": report["reason"]}


def test_cli_below_threshold_with_owner_receipt_label_recovery_stops_before_replay(tmp_path, monkeypatch, capsys):
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    pkt_ok = "ooda-persona-" + "a" * 64
    pkt_missing = "ooda-persona-" + "b" * 64
    cf = _signed_case_file(
        tenant_id="default",
        persona_id="owner",
        decision_type="weight_change",
        evidence_ids=["ko-long"],
    )
    ooda_store = tmp_path / "ooda_packets.jsonl"
    ooda_store.write_text(
        json.dumps({
            "packet_id": pkt_ok,
            "tenant_id": "default",
            "persona_ids": ["owner"],
            "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {cf["case_file_id"]: cf},
                "decisions": [{
                    "case_file_id": cf["case_file_id"],
                    "case_file_digest": cf["digest"],
                    "cited_case_file_item_ids": ["evidence:search_excerpt:ko-long"],
                }],
            },
        }) + "\n",
        encoding="utf-8",
    )

    row_ok = _row(
        0,
        query_log_id="q-receipt-ok",
        source_event_id=pkt_ok,
        caller_decision_type="weight_change",
        request_id=f"case-file-{pkt_ok}",
    )
    row_missing = _row(
        1,
        query_log_id="q-receipt-missing",
        source_event_id=pkt_missing,
        caller_decision_type="weight_change",
        request_id=f"case-file-{pkt_missing}",
    )
    rows = [row_ok, row_missing]
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(
        json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}),
        encoding="utf-8",
    )

    counts = _install_pipeline_spies(monkeypatch, repository)
    _install_log(monkeypatch, rows)

    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--ooda-packet-store", str(ooda_store),
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code == 2
    assert counts == {"replay_batch": 0, "backend_init": 0, "backend_search": 0, "evidence_repo": 0, "evaluate": 0}

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable"
    assert report["reason"] == "Only 1 real labelled queries recorded; need at least 150"
    assert report["label_recovery"]["totals"]["scanned"] == 2
    assert report["label_recovery"]["totals"]["labelled"] == 1
    assert report["label_recovery"]["totals"]["labelled_from_owner_citation"] == 1
    assert report["comparison"]["batch_queries"] == 1
    assert report["replay"] == []


@pytest.mark.parametrize("duplicate_kind", ["cross_mode", "same_mode"])
def test_cli_cross_mode_and_same_mode_duplicates_cannot_reach_threshold(
    tmp_path, monkeypatch, capsys, duplicate_kind
):
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i, query_log_id=f"base-{i}") for i in range(149)]
    if duplicate_kind == "cross_mode":
        for mode in ("keyword", "semantic"):
            for i in range(50):
                rows.append(
                    _row(
                        i,
                        query_log_id=f"{mode}-{i}",
                        retrieval_mode=mode,
                    )
                )
    else:
        for extra in range(10):
            rows.append(
                _row(
                    0,
                    query_log_id=f"same-mode-{extra}",
                    retrieval_mode="hybrid",
                )
            )

    _install_cited_cohort(monkeypatch, rows)
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}), encoding="utf-8")

    counts = _install_pipeline_spies(monkeypatch, repository)

    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code == 2
    assert counts == {"replay_batch": 0, "backend_init": 0, "backend_search": 0, "evidence_repo": 0, "evaluate": 0}

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable"
    assert report["reason"] == "Only 149 real labelled queries recorded; need at least 150"
    assert report["comparison"]["batch_queries"] == 149
    assert {"reason": "batch_below_threshold", "queries": 149, "required": 150} in report["comparison"]["missing"]
    assert report["replay"] == []


def test_cli_unlabelled_unauthorized_synthetic_and_non_live_cannot_pad_149_cohort(tmp_path, monkeypatch, capsys):
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i) for i in range(149)]
    # Eligible unlabelled query + 7 ineligible/synthetic/unauthorized rows must not count toward 150.
    extra_rows = [
        _row(149, query_log_id="unlabelled-eligible", request_id="r-unlabelled"),
        _row(150, query_log_id="wrong-tenant", tenant_id="other-tenant", request_id="r-wt"),
        _row(151, query_log_id="unauthorized-persona", persona_id="other-persona", request_id="r-up"),
        _row(152, query_log_id="missing-private-persona", persona_id="", persona_private=True, request_id="r-mp"),
        _row(153, query_log_id="non-live", origin="backfill", request_id="r-nl"),
        _row(154, query_log_id="probe-req", request_id="probe-0"),
        _row(155, query_log_id="synth-req", request_id="synthetic-1"),
        _row(156, query_log_id="smoke-event", request_id="r-smk", source_event_id="smoke-2"),
    ]
    _install_cited_cohort(monkeypatch, rows + extra_rows, citations={r["query_log_id"]: {"evi-long"} for r in rows})

    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(
        json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}),
        encoding="utf-8",
    )

    counts = _install_pipeline_spies(monkeypatch, repository)

    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code == 2
    assert counts == {"replay_batch": 0, "backend_init": 0, "backend_search": 0, "evidence_repo": 0, "evaluate": 0}

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable"
    assert report["reason"] == "Only 149 real labelled queries recorded; need at least 150"
    assert report["label_recovery"]["totals"]["excluded"] >= 7
    assert report["comparison"]["batch_queries"] == 149
    assert report["replay"] == []


def test_cli_templated_150_queries_stops_before_replay(tmp_path, monkeypatch, capsys):
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i, query_text=f"台積電 {i} 營收") for i in range(150)]
    _install_cited_cohort(monkeypatch, rows)
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}), encoding="utf-8")

    counts = _install_pipeline_spies(monkeypatch, repository)

    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code == 2
    assert counts == {"replay_batch": 0, "backend_init": 0, "backend_search": 0, "evidence_repo": 0, "evaluate": 0}

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable"
    assert "templated" in report["reason"]
    assert report["comparison"]["status"] == "incomplete"
    assert report["comparison"]["metrics"] == []
    assert report["comparison"]["missing"][-1] == {"reason": "scoring_unavailable", "detail": report["reason"]}
    assert report["replay"] == []


def test_cli_label_conflict_and_truncation_below_threshold_preserve_diagnostics_without_replay(
    tmp_path, monkeypatch, capsys
):
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i) for i in range(149)]
    # Add a second logged request for query 0 with a different label -> still 149 distinct queries.
    rows.append(_row(0, query_log_id="q0-conflict", returned_source_event_ids=["evi-short"]))
    citations = {r["query_log_id"]: {"evi-long"} for r in rows}
    citations["q0-conflict"] = {"evi-short"}
    _install_cited_cohort(monkeypatch, rows, citations=citations, truncated=True)
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}), encoding="utf-8")

    counts = _install_pipeline_spies(monkeypatch, repository)

    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code == 2
    assert counts == {"replay_batch": 0, "backend_init": 0, "backend_search": 0, "evidence_repo": 0, "evaluate": 0}

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable"
    assert report["reason"] == "Only 149 real labelled queries recorded; need at least 150"
    assert report["comparison"]["batch_queries"] == 149
    reasons = {m["reason"] for m in report["comparison"]["missing"]}
    assert {"label_mismatch", "batch_below_threshold", "cohort_truncated", "scoring_unavailable"} <= reasons
    assert report["replay"] == []


def test_score_and_validate_qualified_cohort_share_exact_refusal_rules(monkeypatch):
    eval_calls = 0

    def spy_evaluate(*args, **kwargs):
        nonlocal eval_calls
        eval_calls += 1
        return {}

    monkeypatch.setattr(runner, "_evaluate", spy_evaluate)

    for count in (0, 1, 149):
        rows = [_row(i) for i in range(count)]
        labels = {r["query_log_id"]: {"evi-long"} for r in rows}
        with pytest.raises(ValueError, match=f"Only {count} real labelled queries"):
            runner.validate_qualified_cohort(rows, labels)
        with pytest.raises(ValueError, match=f"Only {count} real labelled queries"):
            runner.score(rows, labels)

    padded_rows = [_row(i, query_log_id=f"b-{i}") for i in range(149)]
    padded_rows += [_row(0, query_log_id=f"dup-{k}") for k in range(5)]
    padded_rows += [_row(i, query_log_id=f"sem-{i}", retrieval_mode="semantic") for i in range(20)]
    padded_labels = {r["query_log_id"]: {"evi-long"} for r in padded_rows}
    with pytest.raises(ValueError, match="Only 149 real labelled queries"):
        runner.validate_qualified_cohort(padded_rows, padded_labels)
    with pytest.raises(ValueError, match="Only 149 real labelled queries"):
        runner.score(padded_rows, padded_labels)

    templated_rows = [_row(i, query_text=f"台積電 {i} 營收") for i in range(150)]
    templated_labels = {r["query_log_id"]: {"evi-long"} for r in templated_rows}
    with pytest.raises(ValueError, match="templated"):
        runner.validate_qualified_cohort(templated_rows, templated_labels)
    with pytest.raises(ValueError, match="templated"):
        runner.score(templated_rows, templated_labels)

    assert eval_calls == 0


def test_cli_150_qualified_queries_enter_five_mode_flow_and_refuse_missing_context_or_incomplete_mode(
    tmp_path, monkeypatch, capsys
):
    pytest.importorskip("ranx")
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i) for i in range(150)]
    _install_cited_cohort(monkeypatch, rows)
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(json.dumps({r["query_log_id"]: _signed_context(r) for r in rows}), encoding="utf-8")

    # 1. Complete 150-query five-mode positive flow.
    replay_calls = 0
    orig_replay_batch = runner.replay_batch

    def counting_replay(*args, **kwargs):
        nonlocal replay_calls
        replay_calls += 1
        return orig_replay_batch(*args, **kwargs)

    monkeypatch.setattr(runner, "replay_batch", counting_replay)
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda dsn: _SpyIndex(repository))

    code_ok = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code_ok == 0
    assert replay_calls == 1
    rep_ok = json.loads(capsys.readouterr().out)
    assert rep_ok["status"] == "comparison_complete_pending_independent_review"
    assert rep_ok["labelled_queries"] == 150
    assert rep_ok["comparison"]["status"] == "complete"
    assert rep_ok["comparison"]["missing"] == []
    assert [m["mode"] for m in rep_ok["comparison"]["metrics"]] == list(runner.COMPARISON_MODES)
    assert len(rep_ok["replay"]) == 750

    # 2. 150 queries without --replay-contexts enters replay_batch and refuses missing contexts without opening backend/store.
    counts_no_ctx = _install_pipeline_spies(monkeypatch, None)
    code_no_ctx = runner.main(["--dsn", "postgresql://unused/unused", "--persona", "owner"])
    assert code_no_ctx == 2
    assert counts_no_ctx["replay_batch"] == 1
    assert counts_no_ctx["backend_init"] == 0
    assert counts_no_ctx["evidence_repo"] == 0
    rep_no_ctx = json.loads(capsys.readouterr().out)
    assert rep_no_ctx["status"] == "comparison_incomplete"
    assert rep_no_ctx["comparison"]["metrics"] == []
    assert any(m["reason"] == "access_context_unavailable" for m in rep_no_ctx["comparison"]["missing"])

    # 3. 150 queries with an unavailable mode still fails comparison cleanly.
    monkeypatch.setattr(runner, "replay_batch", orig_replay_batch)
    monkeypatch.setattr(
        replay_rankings,
        "ReplayReadOnlyBackend",
        lambda dsn: _SpyIndex(repository, broken_mode="full_text"),
    )
    code_broken = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code_broken == 2
    rep_broken = json.loads(capsys.readouterr().out)
    assert rep_broken["status"] == "comparison_incomplete"
    assert rep_broken["comparison"]["metrics"] == []
    assert ("lexical", "mode_unavailable") in {
        (m.get("mode"), m["reason"]) for m in rep_broken["comparison"]["missing"]
    }

    # 4. 150 queries with truncated cohort or label mismatch remains comparison_incomplete.
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda dsn: _SpyIndex(repository))
    _install_log(monkeypatch, rows, truncated=True)
    code_trunc = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code_trunc == 2
    rep_trunc = json.loads(capsys.readouterr().out)
    assert rep_trunc["status"] == "comparison_incomplete"
    assert rep_trunc["comparison"]["metrics"] == []
    assert any(m["reason"] == "cohort_truncated" for m in rep_trunc["comparison"]["missing"])

    mismatch_rows = rows + [_row(0, query_log_id="q0-other-label", returned_source_event_ids=["evi-short"])]
    citations = {r["query_log_id"]: {"evi-long"} for r in rows}
    citations["q0-other-label"] = {"evi-short"}
    _install_cited_cohort(monkeypatch, mismatch_rows, citations=citations)
    code_mismatch = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(contexts_path),
        "--evidence-store", str(store),
    ])
    assert code_mismatch == 2
    rep_mismatch = json.loads(capsys.readouterr().out)
    assert rep_mismatch["status"] == "comparison_incomplete"
    assert rep_mismatch["comparison"]["metrics"] == []
    assert any(m["reason"] == "label_mismatch" for m in rep_mismatch["comparison"]["missing"])
