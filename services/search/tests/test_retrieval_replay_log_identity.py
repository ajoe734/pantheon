"""Per-row query_log_id attribution and duplicate refusal tests for Search replay."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import permutations
import json
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem, JsonlEvidenceRepository
from services.knowledge.evidence.models import KnowledgeObject
from services.search import pg_store
from services.search.evaluation import replay_context, replay_rankings, run_retrieval_eval as runner
from services.search.evaluation.replay_context import ReplayContextError, build_replay_context
from services.search.filters import SearchAccessContext, SearchRequest
from services.search.index_pipeline import _knowledge_object_to_retrieval_record
from services.source_ingestion.connectors import SourceRecord

KEY = b"isolated-log-identity-test-key"
QUERY = "  營收 growth  "
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _served(request_id: str = "req-1", *, access_scopes=("research",), as_of=None):
    context = SearchAccessContext(
        tenant_id="default",
        persona_id="owner",
        workspace_id="w1",
        actor_ref="caller",
        role_refs=("researcher",),
        environment="sandbox",
        access_scopes=access_scopes,
        license_scopes=("internal",),
        sensitivity_scopes=("public",),
        capital_pool_scopes=(),
        entitlements=("feed-a",),
        as_of=as_of,
    )
    request = SearchRequest(
        request_id=request_id,
        query=QUERY,
        retrieval_mode="hybrid",
        top_k=10,
        actor_ref=context.actor_ref,
        persona_id=context.persona_id,
        workspace_id=context.workspace_id,
        role_refs=context.role_refs,
        environment=context.environment,
        purpose="decision_case_file",
    )
    return request, context


def _row(query_log_id: str | uuid.UUID = "q0", *, request_id: str = "req-1", query_text: str = QUERY, recorded_at=NOW):
    return {
        "query_log_id": query_log_id,
        "tenant_id": "default",
        "persona_id": "owner",
        "workspace_id": "w1",
        "persona_private": True,
        "origin": "live_request",
        "request_id": request_id,
        "query_text": query_text,
        "recorded_at": recorded_at,
        "retrieval_mode": "hybrid",
        "model_name": "test-vectors",
        "returned_source_event_ids": ["evi-long"],
        "latency_ms": 5.0,
    }


def _corpus(path):
    repository = JsonlEvidenceRepository(path)
    for name, text, rel in (
        ("long", "營收 法說 毛利 " * 3, 0.1),
        ("short", "營收 法說", 0.1),
        ("flagged", "營收", 0.9),
    ):
        src = SourceRecord(
            source_id=f"src-{name}",
            connector_id="notes",
            source_type="internal_note",
            title=name,
            content_ref=f"note://{name}",
            metadata={"tenant_id": "default", "access_scope": ["research"]},
        )
        item = EvidenceItem(
            evidence_item_id=f"evi-{name}",
            source_id=src.source_id,
            item_type="text_chunk",
            content_ref=f"note://{name}#1",
            citation_label=f"{name}#1",
            body=text,
            access_scope=["research"],
            metadata={"tenant_id": "default"},
        )
        bundle = EvidenceBundleBuilder(repository).build_bundle(
            source_records=[src],
            evidence_items=[item],
            summary=name,
            created_by="test",
            evidence_bundle_id=f"bundle-{name}",
        )
        repository.add_knowledge_object(
            KnowledgeObject(
                knowledge_object_id=f"ko-{name}",
                source_id=src.source_id,
                evidence_item_id=item.evidence_item_id,
                evidence_bundle_id=bundle.evidence_bundle_id,
                title=name,
                text=text,
                source_type="internal_note",
                license_scope="internal",
                access_scope=["research"],
                metadata={"tenant_id": "default", "relevance_score": rel},
            )
        )
    return repository


class _SpyIndex:
    embedding_engine = SimpleNamespace(model_name="test-vectors", manifest={"revision": "test"})

    def __init__(self, repository, calls_log):
        self.repository = repository
        self.calls_log = calls_log
        self.objects = repository.list_knowledge_objects()

    def search(self, *, query, context, filters, top_k, mode, record_kind, exclude_ids=(), keyword_terms=()):
        self.calls_log.append(mode)
        ranker = {
            "full_text": "postgres-fts-v1",
            "semantic": "postgres-pgvector-v1",
            "hybrid": "postgres-hybrid-rrf-v1",
        }[mode]
        return [
            SimpleNamespace(
                id=ko.knowledge_object_id,
                ranker_version=ranker,
                score=0.5,
                component_scores={},
                matched_terms=(),
                metadata={},
                evidence_item_id=ko.evidence_item_id,
                evidence_bundle_id=ko.evidence_bundle_id,
                title=_knowledge_object_to_retrieval_record(ko, self.repository).title,
                search_text=_knowledge_object_to_retrieval_record(ko, self.repository).search_text,
            )
            for ko in self.objects
            if ko.knowledge_object_id not in set(exclude_ids or ())
        ][:top_k]


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    monkeypatch.setenv(replay_rankings.SIGNING_KEY_ENV, KEY.decode())
    monkeypatch.setattr(replay_rankings, "lexical_text", str)


def _install_backend_spy(monkeypatch):
    backend_inits: list[str] = []
    repo_builds: list[object] = []

    class _NoOpenBackend:
        def __init__(self, dsn):
            backend_inits.append(dsn)

    def _no_open_repo(*args, **kwargs):
        repo_builds.append((args, kwargs))
        raise AssertionError("evidence repository should not be opened")

    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", _NoOpenBackend)
    monkeypatch.setattr(pg_store, "build_search_evidence_repository", _no_open_repo)
    return backend_inits, repo_builds


@pytest.mark.parametrize("dup_mode", ["invalid_then_valid", "valid_then_conflict", "identical", "extra_key"])
def test_duplicate_top_level_json_key_refuses_entire_batch_without_opening_backend(
    monkeypatch, tmp_path, dup_mode
):
    backend_inits, repo_builds = _install_backend_spy(monkeypatch)
    rows = [_row("q0"), _row("q1", request_id="req-2", query_text="毛利")]
    req0, ctx0 = _served("req-1")
    req1, ctx1 = _served("req-2")
    req1 = SearchRequest(
        request_id="req-2",
        query="毛利",
        retrieval_mode="hybrid",
        top_k=10,
        actor_ref=ctx1.actor_ref,
        persona_id=ctx1.persona_id,
        workspace_id=ctx1.workspace_id,
        role_refs=ctx1.role_refs,
        environment=ctx1.environment,
        purpose="decision_case_file",
    )
    e0 = build_replay_context(req0, ctx0, query_log_id="q0", signing_key=KEY, query_text=QUERY)
    e1 = build_replay_context(req1, ctx1, query_log_id="q1", signing_key=KEY, query_text="毛利")

    if dup_mode == "invalid_then_valid":
        raw_json = f'{{"q0": {{"broken": true}}, "q0": {json.dumps(e0)}, "q1": {json.dumps(e1)}}}'
        expected_dup = ["q0"]
    elif dup_mode == "valid_then_conflict":
        e0_other = build_replay_context(
            req0, SearchAccessContext(
                tenant_id=ctx0.tenant_id, persona_id=ctx0.persona_id, workspace_id=ctx0.workspace_id,
                actor_ref=ctx0.actor_ref, role_refs=ctx0.role_refs, environment=ctx0.environment,
                access_scopes=("risk-committee",), license_scopes=ctx0.license_scopes,
                sensitivity_scopes=ctx0.sensitivity_scopes, entitlements=ctx0.entitlements,
            ),
            query_log_id="q0", signing_key=KEY, query_text=QUERY,
        )
        raw_json = f'{{"q0": {json.dumps(e0_other)}, "q0": {json.dumps(e0)}, "q1": {json.dumps(e1)}}}'
        expected_dup = ["q0"]
    elif dup_mode == "identical":
        raw_json = f'{{"q0": {json.dumps(e0)}, "q0": {json.dumps(e0)}, "q1": {json.dumps(e1)}}}'
        expected_dup = ["q0"]
    else:
        e_extra = build_replay_context(req0, ctx0, query_log_id="q99", signing_key=KEY, query_text=QUERY)
        raw_json = (
            f'{{"q0": {json.dumps(e0)}, "q1": {json.dumps(e1)}, '
            f'"q99": {json.dumps(e_extra)}, "q99": {json.dumps(e_extra)}}}'
        )
        expected_dup = ["q99"]

    ctx_path = tmp_path / "contexts.json"
    ctx_path.write_text(raw_json, encoding="utf-8")
    labels = {"q0": {"evi-long"}, "q1": {"evi-long"}}

    ranked, refusals = runner.replay_batch(
        rows,
        labels,
        dsn="postgresql://unused/unused",
        contexts_path=ctx_path,
        evidence_store=tmp_path / "missing.jsonl",
    )
    assert ranked == []
    assert backend_inits == []
    assert repo_builds == []
    assert [(r["reason"], r["query_log_ids"]) for r in refusals] == [
        ("access_context_duplicate", expected_dup)
    ]

    assessment, _ = runner.assess_comparison(rows, labels, ranked, refusals=refusals)
    assert assessment["status"] == "incomplete"
    assert assessment["metrics"] == []
    assert any(m["reason"] == "access_context_duplicate" for m in assessment["missing"])


def test_cli_duplicate_json_key_exits_2_without_opening_backend_or_metrics(monkeypatch, tmp_path, capsys):
    backend_inits, repo_builds = _install_backend_spy(monkeypatch)
    vocab = ("營收", "法說", "毛利", "訂單", "庫存", "匯率", "殖利", "擴產")
    queries = [QUERY] + [" ".join(words) for words in permutations(vocab, 3)][:149]
    rows = [_row(f"q{i}", request_id=f"req-{i + 1}", query_text=q) for i, q in enumerate(queries)]
    req0, ctx0 = _served("req-1")
    e0 = build_replay_context(req0, ctx0, query_log_id="q0", signing_key=KEY, query_text=QUERY)
    ctx_path = tmp_path / "contexts.json"
    ctx_path.write_text(f'{{"q0": {json.dumps(e0)}, "q0": {json.dumps(e0)}}}', encoding="utf-8")

    monkeypatch.setattr(
        runner,
        "load_recorded_cohort",
        lambda *a, **k: (
            rows,
            {r["query_log_id"]: {"evi-long"} for r in rows},
            {"queries_scanned": 150, "queries_truncated": False, "duplicate_source_event_ids": []},
        ),
    )
    code = runner.main([
        "--dsn", "postgresql://unused/unused",
        "--persona", "owner",
        "--replay-contexts", str(ctx_path),
        "--evidence-store", str(tmp_path / "missing.jsonl"),
    ])
    assert code == 2
    assert backend_inits == []
    assert repo_builds == []
    report = json.loads(capsys.readouterr().out)
    assert report["comparison"]["status"] == "incomplete"
    assert report["comparison"]["metrics"] == []
    assert any(m["reason"] == "access_context_duplicate" for m in report["comparison"]["missing"])


def test_duplicate_nested_json_key_refuses_batch_without_opening_backend(monkeypatch, tmp_path):
    backend_inits, repo_builds = _install_backend_spy(monkeypatch)
    rows = [_row("q0")]
    req, ctx = _served("req-1")
    e0 = build_replay_context(req, ctx, query_log_id="q0", signing_key=KEY, query_text=QUERY)
    entry_raw = json.dumps(e0)
    # Inject a duplicate nested key inside q0's JSON object.
    dup_entry_raw = entry_raw[:-1] + ', "purpose": "decision_case_file"}'
    ctx_path = tmp_path / "contexts.json"
    ctx_path.write_text(f'{{"q0": {dup_entry_raw}}}', encoding="utf-8")

    ranked, refusals = runner.replay_batch(
        rows, {"q0": {"evi-long"}}, dsn="postgresql://unused/unused", contexts_path=ctx_path, evidence_store=None
    )
    assert ranked == []
    assert backend_inits == []
    assert repo_builds == []
    assert [r["reason"] for r in refusals] == ["access_context_invalid"]


@pytest.mark.parametrize("same_identity", [True, False])
def test_duplicate_query_log_id_in_batch_rows_refuses_without_opening_backend(
    monkeypatch, tmp_path, same_identity
):
    backend_inits, repo_builds = _install_backend_spy(monkeypatch)
    req, ctx = _served("req-1")
    e0 = build_replay_context(req, ctx, query_log_id="q0", signing_key=KEY, query_text=QUERY)
    ctx_path = tmp_path / "contexts.json"
    ctx_path.write_text(json.dumps({"q0": e0}), encoding="utf-8")

    second_row = _row("q0") if same_identity else _row("q0", query_text="毛利")
    rows = [_row("q0"), second_row]
    ranked, refusals = runner.replay_batch(
        rows, {"q0": {"evi-long"}}, dsn="postgresql://unused/unused", contexts_path=ctx_path, evidence_store=None
    )
    assert ranked == []
    assert backend_inits == []
    assert repo_builds == []
    assert [(r["reason"], r["query_log_ids"]) for r in refusals] == [("access_context_duplicate", ["q0"])]


def test_misplaced_legacy_or_tampered_query_log_id_refused_without_opening_backend(monkeypatch, tmp_path):
    backend_inits, repo_builds = _install_backend_spy(monkeypatch)
    rows = [_row("q0")]
    req, ctx = _served("req-1")
    e0 = build_replay_context(req, ctx, query_log_id="q0", signing_key=KEY, query_text=QUERY)
    e1 = build_replay_context(req, ctx, query_log_id="q1", signing_key=KEY, query_text=QUERY)

    cases = [
        # Missing query_log_id (legacy entry without compat fallback)
        ("legacy", {"q0": {k: v for k, v in e0.items() if k != "query_log_id"}}, "access_context_invalid"),
        # Outer key matches row q0, but inner query_log_id belongs to q1
        ("inner_mismatch", {"q0": e1}, "access_context_mismatch"),
        # Valid q0 plus an out-of-batch extra entry whose outer key != inner query_log_id
        ("extra_misplaced", {"q0": e0, "q99": e1}, "access_context_mismatch"),
        # Valid q0 plus an out-of-batch legacy entry missing query_log_id
        ("extra_legacy", {"q0": e0, "q99": {k: v for k, v in e1.items() if k != "query_log_id"}}, "access_context_invalid"),
        # Tampered query_log_id without valid signature
        ("tampered_sig", {"q0": {**e1, "query_log_id": "q0"}}, "access_context_untraceable"),
        # Whitespace-padded query_log_id
        ("padded", {"q0": {**e0, "query_log_id": " q0 "}}, "access_context_invalid"),
    ]
    for idx, (label, payload, expected_reason) in enumerate(cases):
        ctx_path = tmp_path / f"ctx_{idx}_{label}.json"
        ctx_path.write_text(json.dumps(payload), encoding="utf-8")
        ranked, refusals = runner.replay_batch(
            rows, {"q0": {"evi-long"}}, dsn="postgresql://unused/unused", contexts_path=ctx_path, evidence_store=None
        )
        assert ranked == [], label
        assert [r["reason"] for r in refusals] == [expected_reason], label
    assert backend_inits == []
    assert repo_builds == []


def test_uuid_row_query_log_id_matches_string_context_key(monkeypatch, tmp_path):
    store = tmp_path / "e.jsonl"
    repo = _corpus(store)
    calls = []
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda _dsn: _SpyIndex(repo, calls))

    uid = uuid.uuid4()
    row = _row(uid)
    req, ctx = _served("req-1")
    entry = build_replay_context(req, ctx, query_log_id=str(uid), signing_key=KEY, query_text=QUERY)
    ctx_path = tmp_path / "contexts.json"
    ctx_path.write_text(json.dumps({str(uid): entry}), encoding="utf-8")

    ranked, refusals = runner.replay_batch(
        [row], {str(uid): {"evi-long"}}, dsn="postgresql://unused/unused", contexts_path=ctx_path, evidence_store=store
    )
    assert refusals == []
    assert len(ranked) == 5
    assert {r["query_log_id"] for r in ranked} == {str(uid)}
    assert calls


def test_same_text_and_request_different_query_log_ids_are_distinguishable(monkeypatch, tmp_path):
    store = tmp_path / "e.jsonl"
    repo = _corpus(store)
    req, ctx = _served("shared-req-id")
    entry_a = build_replay_context(req, ctx, query_log_id="log-a", signing_key=KEY, query_text=QUERY)
    entry_b = build_replay_context(req, ctx, query_log_id="log-b", signing_key=KEY, query_text=QUERY)
    assert entry_a["query_log_id"] == "log-a"
    assert entry_b["query_log_id"] == "log-b"
    assert entry_a["signature"] != entry_b["signature"]

    row_a = _row("log-a", request_id="shared-req-id", recorded_at=NOW)
    row_b = _row("log-b", request_id="shared-req-id", recorded_at=NOW - timedelta(seconds=30))

    # 1. Reusing log-a's receipt for log-b must fail without opening backend.
    with monkeypatch.context() as m:
        backend_inits, repo_builds = _install_backend_spy(m)
        bad_ctx_path = tmp_path / "swapped.json"
        bad_ctx_path.write_text(json.dumps({"log-a": entry_a, "log-b": entry_a}), encoding="utf-8")
        ranked_bad, refusals_bad = runner.replay_batch(
            [row_a, row_b],
            {"log-a": {"evi-long"}, "log-b": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=bad_ctx_path,
            evidence_store=store,
        )
        assert ranked_bad == []
        assert [r["reason"] for r in refusals_bad] == ["access_context_mismatch"]
        assert backend_inits == []
        assert repo_builds == []

    # 2. Consistent pair succeeds across all 5 modes and reports earliest as_of row (log-b).
    calls = []
    with monkeypatch.context() as m:
        m.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda _dsn: _SpyIndex(repo, calls))
        good_ctx_path = tmp_path / "good.json"
        good_ctx_path.write_text(json.dumps({"log-a": entry_a, "log-b": entry_b}), encoding="utf-8")
        ranked_ok, refusals_ok = runner.replay_batch(
            [row_a, row_b],
            {"log-a": {"evi-long"}, "log-b": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=good_ctx_path,
            evidence_store=store,
        )
        assert refusals_ok == []
        assert len(ranked_ok) == 5
        assert {r["query_log_id"] for r in ranked_ok} == {"log-b"}
        assert calls

    # 3. Conflicting scopes across log-a and log-b still refuse the group without backend reads.
    with monkeypatch.context() as m:
        backend_inits2, repo_builds2 = _install_backend_spy(m)
        _, ctx_other = _served("shared-req-id", access_scopes=("research", "risk-committee"))
        entry_b_conflict = build_replay_context(req, ctx_other, query_log_id="log-b", signing_key=KEY, query_text=QUERY)
        conflict_ctx_path = tmp_path / "conflict.json"
        conflict_ctx_path.write_text(json.dumps({"log-a": entry_a, "log-b": entry_b_conflict}), encoding="utf-8")
        ranked_conf, refusals_conf = runner.replay_batch(
            [row_a, row_b],
            {"log-a": {"evi-long"}, "log-b": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=conflict_ctx_path,
            evidence_store=store,
        )
        assert ranked_conf == []
        assert [r["reason"] for r in refusals_conf] == ["access_context_conflict"]
        assert backend_inits2 == []
        assert repo_builds2 == []


def test_importing_replay_context_does_not_load_heavy_search_or_eval_modules():
    code = (
        "import sys; "
        "import services.search.evaluation.replay_context; "
        "forbidden = [m for m in ("
        "'services.search.main', 'services.search.pg_retrieval', "
        "'services.search.evaluation.replay_rankings', 'ranx'"
        ") if m in sys.modules]; "
        "assert not forbidden, forbidden"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_persisted_row_replay_context_enforces_log_id_binding_without_contexts_file(monkeypatch, tmp_path):
    store = tmp_path / "e.jsonl"
    repo = _corpus(store)
    req, ctx = _served("shared-req-id")
    entry_a = build_replay_context(req, ctx, query_log_id="log-a", signing_key=KEY, query_text=QUERY)
    entry_b = build_replay_context(req, ctx, query_log_id="log-b", signing_key=KEY, query_text=QUERY)

    # 1. Swapped persisted receipt (log-b carries log-a's receipt) refuses before opening backend.
    with monkeypatch.context() as m:
        backend_inits, repo_builds = _install_backend_spy(m)
        row_a = {**_row("log-a", request_id="shared-req-id", recorded_at=NOW), "replay_context": entry_a}
        row_b_swapped = {**_row("log-b", request_id="shared-req-id", recorded_at=NOW), "replay_context": entry_a}
        ranked_bad, refusals_bad = runner.replay_batch(
            [row_a, row_b_swapped],
            {"log-a": {"evi-long"}, "log-b": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=None,
            evidence_store=store,
        )
        assert ranked_bad == []
        assert [r["reason"] for r in refusals_bad] == ["access_context_mismatch"]
        assert backend_inits == [] and repo_builds == []

    # 2. Tampered persisted signature refuses before opening backend.
    with monkeypatch.context() as m:
        backend_inits, repo_builds = _install_backend_spy(m)
        row_tampered = {**_row("log-a", request_id="shared-req-id"), "replay_context": {**entry_a, "signature": "0" * 64}}
        ranked_t, refusals_t = runner.replay_batch(
            [row_tampered],
            {"log-a": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=None,
            evidence_store=store,
        )
        assert ranked_t == []
        assert [r["reason"] for r in refusals_t] == ["access_context_untraceable"]
        assert backend_inits == [] and repo_builds == []

    # 3. Duplicate query_log_id rows in batch refuse without opening backend.
    with monkeypatch.context() as m:
        backend_inits, repo_builds = _install_backend_spy(m)
        row_a = {**_row("log-a", request_id="shared-req-id"), "replay_context": entry_a}
        ranked_dup, refusals_dup = runner.replay_batch(
            [row_a, dict(row_a)],
            {"log-a": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=None,
            evidence_store=store,
        )
        assert ranked_dup == []
        assert [(r["reason"], r["query_log_ids"]) for r in refusals_dup] == [("access_context_duplicate", ["log-a"])]
        assert backend_inits == [] and repo_builds == []

    # 4. Valid distinct persisted receipts on same query text + request_id select earliest as_of row.
    calls = []
    with monkeypatch.context() as m:
        m.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda _dsn: _SpyIndex(repo, calls))
        row_a = {**_row("log-a", request_id="shared-req-id", recorded_at=NOW), "replay_context": entry_a}
        row_b = {
            **_row("log-b", request_id="shared-req-id", recorded_at=NOW - timedelta(seconds=30)),
            "replay_context": entry_b,
        }
        ranked_ok, refusals_ok = runner.replay_batch(
            [row_a, row_b],
            {"log-a": {"evi-long"}, "log-b": {"evi-long"}},
            dsn="postgresql://unused/unused",
            contexts_path=None,
            evidence_store=store,
        )
        assert refusals_ok == []
        assert len(ranked_ok) == 5
        assert {r["query_log_id"] for r in ranked_ok} == {"log-b"}
        assert calls
