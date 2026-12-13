"""E2E/probe-written records are excluded from product retrieval by default."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.knowledge.evidence import (
    EvidenceBundleBuilder,
    EvidenceItem,
    InMemoryEvidenceRepository,
)
from services.search import (
    KeywordRetriever,
    SearchAccessContext,
    SearchFilters,
    SearchGateway,
    SearchRequest,
)
from services.search.filters import E2E_OPT_IN_PURPOSE
from services.source_ingestion.connectors import SourceRecord

TITLE = "Deployed E2E Taiwan equity mean-reversion hypothesis"
BODY = (
    "Controlled research evidence for the deployed owner chain. "
    "run_token=h12-01a11-20261026-d834 close-to-close momentum 2317 2330"
)
# Real hosted row shapes (W49 MT-2 case files): ko id, bundle id, run_token.
HOSTED_ROWS = (
    ("ko-evi-7cc5f89d925599f2-8a53b61dd533", "evbundle-ingest-3301673d8257-4eda66b3e981", "h12-01a11-20261026-d834"),
    ("ko-evi-04275e27f59d0886-15f6d52a7ec6", "evbundle-ingest-33375b32af27-cd936292e16f", "h12-claude-20261027-4923"),
    ("ko-evi-1217cd1c8ccc7274-94a73ebc0814", "evbundle-ingest-f098cf134f2f-621abc7c6e63", "h12-01a11-20261023-9aeb"),
)


def _repo() -> InMemoryEvidenceRepository:
    repo = InMemoryEvidenceRepository()
    builder = EvidenceBundleBuilder(repo)
    now = datetime.now(timezone.utc)

    def add(ko_id, bundle_id, source_id, connector_id, content_ref, title, body):
        src = SourceRecord(
            source_id=source_id, connector_id=connector_id, source_type="internal_note",
            title=title, content_ref=content_ref,
            metadata={"license_scope": "internal", "access_scope": ["research"]},
            trace_id=f"trace-{source_id}",
        )
        item = EvidenceItem(
            evidence_item_id=f"evi-{source_id}", source_id=source_id, item_type="text_chunk",
            content_ref=content_ref, citation_label=title, body=body,
            event_time=now - timedelta(days=2), available_time=now - timedelta(days=1),
            access_scope=["research"],
        )
        repo.add_source_record(src)
        repo.add_evidence_item(item)
        bundle = builder.build_bundle(
            source_records=[src], evidence_items=[item], summary="s", created_by="source-ingest",
            evidence_bundle_id=bundle_id, metadata={"connector_id": connector_id},
        )
        builder.build_knowledge_object(
            knowledge_object_id=ko_id, source_record=src, evidence_item=item,
            evidence_bundle=bundle, title=title, text=body,
            metadata={"connector_id": connector_id, "content_ref": content_ref},
        )

    for ko_id, bundle_id, token in HOSTED_ROWS:
        add(ko_id, bundle_id, f"src-{token}", f"hosted-all12-chain-conn-{token}",
            f"urn:pantheon:l12-e2e:{token}", TITLE, BODY.replace("h12-01a11-20261026-d834", token))
    add("ko-ordinary", "evbundle-ordinary", "src-ordinary", "conn-research-notes",
        "note://pantheon/ordinary", "Ordinary momentum note",
        "Controlled research evidence for the deployed owner chain is a phrase in a real note about momentum.")
    return repo


def _search(purpose="decision_case_file", filters=None):
    gateway = SearchGateway(_repo(), retriever=KeywordRetriever(_repo()))
    request = SearchRequest(
        query="momentum research evidence", purpose=purpose,
        source_types=["internal_note", "research_finding", "source_document"],
        filters=filters, persona_id="p", workspace_id="w", top_k=20,
    )
    ctx = SearchAccessContext(persona_id="p", workspace_id="w", access_scopes=("research",))
    return gateway.search(request, ctx)


def _ids(response):
    return {m["knowledge_object_id"] for r in response.results for m in r.matched_items}


def test_case_file_purpose_excludes_the_three_recorded_ko_ids():
    ids = _ids(_search())
    assert "ko-ordinary" in ids
    for ko_id, _, _ in HOSTED_ROWS:
        assert ko_id not in ids


@pytest.mark.parametrize("purpose", ["research", "decision_case_file", "meeting", "panel"])
def test_opt_in_flag_is_ignored_outside_e2e_purpose(purpose):
    ids = _ids(_search(purpose, filters={"include_test_origin": True}))
    assert not any(k.startswith("ko-evi-") for k in ids)
    assert "ko-ordinary" in ids


def test_e2e_readback_purpose_can_opt_in():
    ids = _ids(_search(E2E_OPT_IN_PURPOSE, filters={"include_test_origin": True}))
    assert {k for k, _, _ in HOSTED_ROWS} <= ids
    assert "ko-ordinary" in ids


def test_e2e_purpose_without_flag_still_excludes():
    ids = _ids(_search(E2E_OPT_IN_PURPOSE))
    assert not any(k.startswith("ko-evi-") for k in ids)


def test_filters_roundtrip_carries_opt_in():
    assert SearchFilters.from_dict({"include_test_origin": True}).to_dict()["include_test_origin"] is True
    assert SearchFilters().to_dict()["include_test_origin"] is False
