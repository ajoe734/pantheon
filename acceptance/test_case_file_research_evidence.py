"""Offline readback of public meeting and packet evidence. No owner calls."""
import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from itertools import combinations, product
from pathlib import Path

import pytest

from scripts import dev_acceptance_stage as stage
from services.knowledge import case_file as composer


def load_probe(name):
    path = Path(__file__).with_name("probes") / name
    loader = SourceFileLoader(name.replace("-", "_"), str(path))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def probe():
    return load_probe("case-file-research-evidence")


def excerpt(page, text):
    return {"kind": "search_excerpt", "item_id": "private-item-" + page,
            "page_ref": page, "excerpt": text}


GOOD = [excerpt("a", "topic first"), excerpt("b", "second topic"), excerpt("c", "other")]


def case(cid, items=GOOD, **fields):
    group = {"question": {"version": "evidence_question.v1", "keyword_terms": ["topic"],
                          "search_query": "private query"},
             "status": "ok", "items": items, "truncated": False, **fields}
    return {"case_file_id": cid, "groups": {"evidence": group}}


def read(probe, cases, meeting=None):
    responses = {
        "/bff/meetings?page_size=50": {"items": [{"meeting_id": "private-m"}] if meeting else []},
        "/bff/meetings/private-m": {"data": {"meeting_id": "private-m", "evidence_search": meeting}},
        "/bff/ooda/packets?page_size=100": {"items": [{"packet_id": "private-p"}],
                                            "meta": {"page_info": {"next_page_token": "next/2"}}},
        "/bff/ooda/packets?page_size=100&page_token=next%2F2": {
            "items": [{"packet_id": "private-p"}, {"packet_id": "second"}]},
        "/bff/ooda/packets/private-p": {"data": {"case_file_view": {"case_files": cases[:1]}}},
        "/bff/ooda/packets/second": {"data": {"case_file_view": {"case_files": cases[1:]}}},
    }
    return probe.run(responses.__getitem__)


@pytest.mark.parametrize("items,metrics,reason", [
    (GOOD, (3, 3, 2), None),
    (GOOD[:2] + [excerpt("c", "fixture topic")], (2, 2, 2), "insufficient_excerpts"),
    (GOOD[:2] + [excerpt("a", "different")], (3, 2, 2), "insufficient_distinct_pages"),
    (GOOD[:2] + [excerpt("c", "TOPIC   first")], (3, 2, 2), "insufficient_distinct_pages"),
    ([*GOOD[1:], excerpt("d", "unrelated")], (3, 3, 1), "insufficient_term_matches"),
    ([excerpt("a", "synthetic topic")], (0, 0, 0), "insufficient_excerpts"),
])
def test_thresholds(probe, items, metrics, reason):
    report = read(probe, [case("c", items)])
    row, = report["case_files"]
    assert (row["excerpts"], row["distinct_pages"], row["term_matches"]) == metrics
    assert row.get("why") == reason
    assert report["passed"] == (reason is None)
    assert sum(report["diagnostics"]["primary_reasons"].values()) == int(bool(reason))


def test_explicit_and_unknown_outcomes_do_not_change_verdicts(probe):
    meeting = {"status": "empty", "query": "private query", "items": [], "result_count": 0,
               "question": {"version": probe.QUESTION_VERSION}}
    cases = [
        case("missing", None), case("other", [{"kind": "fact"}]),
        case("incomplete", [], status="unavailable", truncated=True,
             unavailable=[{"reason": "search_incomplete:refill_time_budget_exceeded"}]),
        case("timeout", [], status="unavailable", unavailable=[{"reason": "owner_timeout:8s"}]),
        case("bad", question={"version": probe.QUESTION_VERSION, "keyword_terms": ["private_internal"]}),
        case("none", [], status="empty", reason="no_question"),
        case("partial", status="partial", truncated=True),
    ]
    report = read(probe, cases, meeting)
    assert not report["passed"] and not report["skipped"]
    assert [report[k] for k in ("relevant", "no_question", "not_relevant", "failed")] == [1, 1, 4, 2]
    diag = report["diagnostics"]
    assert {k: v for k, v in diag["primary_reasons"].items() if v} == {
        "empty_search_readback": 1, "missing_evidence": 2, "unknown": 1,
        "search_timeout": 1, "internal_id_in_query": 1}
    assert diag["not_relevant_shortfalls"] == {"excerpts": 4, "distinct_pages": 4, "term_matches": 4}
    assert diag["evidence_truncated"] == {"yes": 2, "no": 5, "unknown": 1}
    assert diag["by_source"]["meeting"]["not_relevant"] == 1
    assert diag["by_source"]["daily_cycle"]["failed"] == 2
    assert diag["partial_by_source"] == {"daily_cycle": 1, "meeting": 0}
    assert "private" not in probe._output(report)


def test_sample_membership_is_stable_without_inferring_release_from_time(probe):
    early = dict(case("old", GOOD[:1]), composed_at="2026-12-01")
    late = dict(case("recent"), composed_at="2026-12-20")
    legacy = case("legacy", question={"version": "evidence_question.v0"})
    cases = [case("first"), early, late, legacy, early, {"case_file_id": "absent"}]
    report = read(probe, cases)
    assert report["case_files_from_new_composer"] == 3 and report["not_relevant"] == 1
    diag = report["diagnostics"]
    assert diag["composer_release"] == {"unknown": 3}
    assert diag["excluded_missing_or_other_question_version"] == 2
    assert read(probe, [cases[0], *reversed(cases[1:])])["diagnostics"] == diag
    changed = read(probe, [cases[0], case("another", GOOD[:1]), late])["diagnostics"]
    assert all(changed[k] != diag[k] for k in ("sample_sha256", "rejected_sample_sha256"))
    assert read(probe, [legacy])["skipped"]


def test_real_stage_tail_has_full_summary_and_no_raw_fields(probe, monkeypatch, capsys):
    # Same totals as the observed failure. Reason mix here is deliberately synthetic.
    cases = [case(f"private-case-{i}", GOOD if i < 10 else GOOD[:1]) for i in range(22)]
    report = read(probe, cases)
    assert (report["relevant"], report["not_relevant"]) == (10, 12)
    with monkeypatch.context() as patch:
        patch.setattr(probe, "run", lambda fetch, after=None: report)
        patch.setattr(probe, "_request", lambda request: {"access_token": "private-token"})
        for key in probe.REQUIRED:
            patch.setenv(key, "https://private.invalid")
        assert probe.main() == 1
    output = capsys.readouterr().out.strip()
    assert len(output) > stage.DETAIL_LIMIT == probe.DETAIL_LIMIT
    assert not any(s in output for s in ("private", "topic", '"other"', "matched_term", '"excerpt"'))
    tail = stage._clip(output)
    assert '"detail_truncated":"yes"' in tail and '"passed":false' in tail
    assert '"population":"cumulative_history"' in tail and '"reason":"insufficient_excerpts"' in tail
    assert '"diagnostics":' + json.dumps(report["diagnostics"], sort_keys=True, separators=(",", ":")) in tail
    assert report["diagnostics"]["primary_reasons"]["insufficient_excerpts"] == 12
    large = read(probe, [case(str(i)) for i in range(50)] + [case("last", GOOD[:1])])
    assert len(large["case_files"]) == 40 and large["diagnostics"]["examples_omitted"] == 11
    assert '"insufficient_excerpts":1' in stage._clip(probe._output(large)) and not large["passed"]
    assert large["reason"] == "insufficient_excerpts"


def test_composer_selection_agrees_with_exhaustive_three_page_oracle(probe):
    # All 3..8-edge subsets of three pages x four texts, both ranking directions.
    edges = list(product("abc", ("topic x", "topic y", "other", "neutral")))
    for size in range(3, 9):
        for sample in combinations(edges, size):
            possible = any(len({p for p, _ in trio}) == len({t for _, t in trio}) == 3
                           and sum("topic" in t for _, t in trio) >= 2 for trio in combinations(sample, 3))
            for order in (sample, sample[::-1]):
                candidates = [dict(excerpt(p, t), retrieval_score=10 - i) for i, (p, t) in enumerate(order)]
                selected = composer._select_evidence_items(candidates, ["topic"])
                result = probe._judge(case("c", selected[:3]))
                assert (result["verdict"] == "relevant") == possible, order


@pytest.mark.parametrize("fields,expected", [
    ({"reason": "search_gateway:http_401:private"}, "search_access_denied"),
    ({"reason": "search_gateway:http_4010:private"}, "unknown"),
    ({"reason": "search_gateway:private"}, "unknown"),
    ({"reason": "private:http_403"}, "unknown"),
    ({"unavailable": [{"owner": "private", "reason": "http_403"}]}, "unknown"),
    ({"unavailable": [{"owner": "search_gateway", "reason": "http_403"},
                      {"owner": "search_gateway", "reason": "http_503"}]}, "unknown"),
    ({"status": "partial"}, "unknown"),
    ({"status": "empty", "reason": "search_no_results", "truncated": True}, "unknown"),
    ({"status": "empty", "reason": "private"}, "unknown"),
    ({"status": "empty", "result_count": 2}, "missing_evidence"),
    ({"status": "ok", "result_count": 3}, "missing_evidence"),
    ({}, "unknown"),
])
def test_empty_readback_requires_specific_source_evidence(probe, fields, expected):
    report = read(probe, [case("old", [], **{"status": "unavailable", **fields})])
    assert not report["passed"] and report["not_relevant"] == 1
    assert report["diagnostics"]["primary_reasons"][expected] == 1
    assert "private" not in probe._output(report)


def test_all_empty_source_counts_survive_stage_tail(probe):
    def unavailable(reason):
        return {"status": "unavailable", "unavailable": [{"owner": "search_gateway", "reason": reason}]}

    fields = {
        "search_access_denied": unavailable("http_403:private"),
        "search_http_4xx": unavailable("http_400:private"),
        "search_http_5xx": unavailable("http_503:private"),
        "search_unconfigured": unavailable("owner_unconfigured"),
        "search_unreachable": unavailable("owner_unreachable:private"),
        "search_incomplete": unavailable("search_incomplete:refill_round_limit_reached"),
        "search_timeout": unavailable("owner_timeout:8s"),
        "unknown": unavailable("private"),
        "missing_evidence": {"status": "ok", "result_count": 3},
        "empty_search_readback": {"status": "empty"},
        "internal_id_in_query": {"question": {"version": probe.QUESTION_VERSION, "search_query": "private_id"}},
        **{reason: {"status": "empty", "reason": reason} for reason in probe.EMPTY_REASONS},
    }
    responses = {}
    for kind, path, size, key, copies in (("meeting", "/bff/meetings", 50, "meeting_id", 100),
                                         ("daily_cycle", "/bff/ooda/packets", 100, "packet_id", 101)):
        rows = []
        for index, values in enumerate(list(fields.values()) * copies):
            ref = str(index)
            rows.append({key: ref})
            sample = case(ref, [], **values)
            responses[path + "/" + ref] = (
                {"meeting_id": ref, "evidence_search": sample["groups"]["evidence"]} if kind == "meeting"
                else {"case_file_view": {"case_files": [sample]}})
        for start in range(0, len(rows), size):
            url = f"{path}?page_size={size}" + (f"&page_token={start}" if start else "")
            responses[url] = {"items": rows[start:start + size]}
            if start + size < len(rows):
                responses[url]["next_page_token"] = str(start + size)
    report = probe.run(responses.__getitem__)
    diag = report["diagnostics"]
    assert diag["empty_items"] == {"sources": ["meeting", "daily_cycle"],
                                   "by_reason": {reason: [100, 101] for reason in fields}}
    assert sum(diag["primary_reasons"].values()) == report["not_relevant"] + report["failed"] == 201 * len(fields)
    output = probe._output(report)
    assert "private" not in output and "topic" not in output and "http_403" not in output
    tail = stage._clip(output)
    assert '"detail_truncated":"yes"' in tail
    assert '"reason":"multiple_rejection_reasons"' in tail
    assert '"diagnostics":' + json.dumps(diag, sort_keys=True, separators=(",", ":")) in tail


@pytest.mark.parametrize("pages,texts,expected", [
    ("abc", ("台積電公布營收", "台積電提高資本支出", "大盤收盤"), (3, 2, None)),
    ("abc", ("2330 月營收", "2330.TW 法說會", "大盤收盤"), (3, 2, None)),
    ("abc", ("台積電公布營收", "2330 股價", "大盤收盤"), (3, 2, None)),
    ("aac", ("台積電公布營收", "2330 股價", "大盤收盤"), (2, 1, "insufficient_excerpts")),
    ("abc", ("台積電 EPS", "台積電   eps", "大盤收盤"), (2, 1, "insufficient_excerpts")),
    ("abc", ("鴻海公布營收", "2317 股價", "大盤收盤"), (3, 0, "insufficient_term_matches")),
    ("abc", ("台積電公布營收", "2330 股價", "   "), (2, 2, "insufficient_excerpts")),
])
def test_fixed_relevance_cohort_through_both_projections(probe, monkeypatch, pages, texts, expected):
    """Only fixed owner responses enter this cohort. No historical case contributes a pass."""
    from datetime import datetime, timezone

    from services.control_plane.bff.agora.committee.owner import project_packet
    from services.control_plane.bff.meetings.client import shape_meeting_detail

    def owner(endpoint, path, **kwargs):
        if path != "/api/search/v2/query":
            raise composer.OwnerUnavailable("owner_unconfigured")
        assert kwargs["body"]["keyword_terms"] == ["台積電", "2330"]
        return {"results": [
            {"result_id": f"ko-{i}", "answer_context": text,
             "matched_items": [{"content_ref": "urn:page:" + page}]}
            for i, (page, text) in enumerate(zip(pages, texts))
        ]}

    monkeypatch.setattr(composer, "http_json", owner)
    saved = composer.compose_case_file(
        composer.Subject("research_demand", "p", "tenant-a", "a", underlyings=("2330.TWSE",)),
        composer.Caller("reader", ("researcher",), "session"), composer.Owners(),
        now=lambda: datetime(2026, 12, 15, tzinfo=timezone.utc))
    packet = {"tenant_id": "tenant-a", "persona_ids": ["p"],
              "persona_cycle": {"case_files": {saved["case_file_id"]: saved}}}
    view = project_packet(packet)
    meeting = shape_meeting_detail({"meeting_id": "m", "case_file": saved}, is_operator=False,
                                   caller_user_id="reader", snapshot_at=saved["composed_at"])
    report = read(probe, view["case_files"], meeting["evidence_search"])
    assert [row["kind"] for row in report["case_files"]] == ["meeting", "daily_cycle"]
    for row in report["case_files"]:
        assert (row["distinct_pages"], row["term_matches"], row.get("why")) == expected
    assert report["passed"] == (expected[2] is None)
    foreign = project_packet({**packet, "tenant_id": "tenant-b"})
    assert foreign["status"] == "unavailable" and "case_files" not in foreign
    assert not probe._case_files({"case_file_view": foreign})


@pytest.mark.parametrize("change", [{"excerpt": None}, {"excerpt": "   "}, {"item_id": None}])
def test_missing_third_excerpt_cannot_make_two_matches_pass(probe, change):
    report = read(probe, [case("missing", [*GOOD[:2], {**GOOD[2], **change}])])
    assert not report["passed"] and report["case_files"][0]["why"] == "insufficient_excerpts"


def test_bad_term_list_cannot_match_by_individual_character(probe):
    report = read(probe, [case("missing", question={"version": probe.QUESTION_VERSION,
                                                    "keyword_terms": "topic"})])
    assert not report["passed"] and report["case_files"][0]["why"] == "insufficient_term_matches"


@pytest.fixture(scope="module")
def demand_probe():
    return load_probe("case-file-research-demand-evidence")


@pytest.mark.parametrize("outcome,expected", [
    ("timeout", "search_timeout"),
    ("empty", "search_no_results"),
    ("legacy", "empty_without_known_reason"),
    ("filtered", "search_candidates_rejected"),
    ("no_question", "no_question"),
    ("denied", "search_access_denied"),
    ("foreign", "snapshot_unavailable"),
    ("foreign_meta", "snapshot_mismatch"),
    ("expired", "snapshot_unavailable"),
    ("wrong_refs", "snapshot_mismatch"),
    ("tampered", "snapshot_mismatch"),
    ("unavailable", "snapshot_unavailable"),
    ("lost_id", "saved_excerpt_without_inline_id"),
    ("lost_row", "inline_search_id_absent_from_readback"),
    ("hits", None),
])
def test_demand_two_non_search_pairs_have_distinct_causes(tmp_path, monkeypatch, demand_probe, outcome, expected):
    """Replay the count vector. The saved open demand only explains the result."""
    from copy import deepcopy
    from datetime import datetime, timezone

    from services.control_plane.bff.core import owner_reads
    from services.control_plane.bff.management_read_models import cited_evidence
    from services.control_plane.bff.management_read_models.service import ManagementService
    from services.control_plane.bff.models import OperatorIdentity
    from services.control_plane.bff.ports.persona_pool import PersonaPoolViewsPort
    from services.control_plane.bff.research import client
    from services.research.research_demand import DEMAND_TTL, ResearchDemandStore

    def owner(endpoint, path, **kwargs):
        if path.endswith("/strategy-pool"):
            return {"pool_version": 2, "members": []}
        if path.endswith("/strategy-pool/versions"):
            return {"versions": [{"pool_version": 2, "members": [
                {"stage": "removed", "artifact_ref": "private-artifact"}]}]}
        if path.endswith("/instruments"):
            return {"instruments": [] if outcome == "no_question" else ["2330.TWSE"]}
        if path == "/api/search/v2/query":
            assert outcome != "no_question"
            if outcome == "timeout":
                raise composer.OwnerUnavailable("owner_timeout:8s")
            if outcome == "denied":
                raise composer.OwnerUnavailable("http_403:private-detail")
            if outcome in ("hits", "lost_id", "lost_row"):
                return {"results": [{"result_id": "ko-news", "answer_context": "台積電 2330 月營收"}]}
            if outcome == "legacy":
                return {"results": []}
            return {"results": [], "results_incomplete": False, "rejected_items_count": int(outcome == "filtered")}
        raise composer.OwnerUnavailable("owner_unconfigured")

    monkeypatch.setattr(composer, "http_json", owner)
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ID", "reader")
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ROLES", "researcher")
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    store = ResearchDemandStore(tmp_path / "demands.json", now=lambda: now)
    body = {"persona_id": "private-persona", "mandate": "momentum", "tried_families": ["a"],
            "short_measure": "no_live_members", "pool_version": 2}
    first = store.open("tenant-a", body)
    saved, = ResearchDemandStore(store.path, now=lambda: now).list("tenant-a")
    assert first["case_file"] == saved["case_file"]
    assert not store.open("tenant-a", body)["created"]
    read_at = now + DEMAND_TTL if outcome == "expired" else now
    reader = ResearchDemandStore(store.path, now=lambda: read_at)
    if outcome == "expired":
        saved, = reader.list("tenant-a")
        assert saved["status"] == "expired"
    if outcome == "lost_id":
        saved["retrieval_influence"]["metadata"]["cited_item_ids"].remove("evidence:search_excerpt:ko-news")
    cited = deepcopy(saved)
    if outcome == "lost_row":
        cited["retrieval_influence"]["metadata"]["cited_item_ids"].remove("evidence:search_excerpt:ko-news")
    if outcome == "foreign":
        saved["tenant_id"] = "tenant-b"
    if outcome == "foreign_meta":
        saved["retrieval_influence"]["metadata"]["tenant_id"] = "tenant-b"
    if outcome == "wrong_refs":
        saved["retrieval_influence"]["metadata"]["cited_item_ids"] = ["private-other"]
    if outcome == "tampered":
        saved["case_file"]["groups"]["evidence"]["reason"] = "private-reason"
    monkeypatch.setattr(client, "resolve_orchestrator_base_url", lambda: "http://research.invalid")
    monkeypatch.setattr(owner_reads, "read_records", lambda *args: [cited])
    paths = []

    def read_cited(role, tenant):
        # Use the router's source filter and the registered Research reader.
        token = cited_evidence.cited_source.set("research_demands")
        try:
            return ManagementService().get_cited_evidence(
                identity=OperatorIdentity(operator_id="reader", roles=[role]),
                tenant_id=tenant, is_operator=role == "operator", page_size=100)
        finally:
            cited_evidence.cited_source.reset(token)

    def pool_owner(owner, path, tenant):
        if owner != "RESEARCH":
            raise RuntimeError("owner_unconfigured")
        assert path == "/api/research/persona-demands?persona_id=private-persona&status=open"
        assert tenant == "tenant-a"
        if outcome == "expired":
            return {"demands": reader.list(tenant, "private-persona", status="open")}
        return {"demands": [saved]}

    port = PersonaPoolViewsPort(read_store=None, authorization=None)
    monkeypatch.setattr(port, "_get", pool_owner)

    def fetch(path):
        paths.append(path)
        if path == demand_probe.PATH:
            return read_cited("viewer", "tenant-a")
        assert path == "/bff/personas/private-persona"
        if outcome == "unavailable":
            raise RuntimeError("private-error")
        pool, surfaces = port.read("private-persona", "tenant-a", snapshot_at=read_at.isoformat())
        if outcome == "foreign":
            assert surfaces["open_demands"]["reason"] == "demand_scope_or_status_mismatch"
            assert pool["openDemands"] is None
        else:
            assert surfaces["open_demands"]["status"] == "ok"
            if outcome == "expired":
                assert pool["openDemands"] == []
        return {"data": {"id": "private-persona", "tenantId": "tenant-a", "strategyPool": pool},
                "meta": {"surfaces": surfaces}}

    report = demand_probe.run(fetch, demand_probe._instant(demand_probe.FIXED_AFTER))
    assert report["counts_complete"] and report["research_demands_citing_after_release"] == 1
    assert not report["skipped"]
    assert "private" not in str(report) and saved["demand_id"] not in str(report)
    if outcome == "hits":
        assert report["passed"] is True
        assert paths == [demand_probe.PATH]
        assert report["citation_counts"]["redacted"] == 1 and report["citation_counts"]["visible"] == 0
        assert report["research_demands_citing_non_test_excerpt"] == 0
        assert report["research_demands_with_verified_excerpt_count"] == 1
        assert report["verified_search_excerpt_count"] == 1
        # Compare the same saved hit under both tenant and disclosure boundaries.
        allowed = {demand_probe.PATH: read_cited("operator", "tenant-a")}
        visible = demand_probe.run(allowed.__getitem__, demand_probe._instant(demand_probe.FIXED_AFTER))
        assert visible["passed"] and visible["counts_complete"]
        assert visible["citation_counts"] == dict(non_search=2, test=0, redacted=0, unresolved=0, visible=1)
        assert visible["cited"] == [{"demand_id": saved["demand_id"], "excerpt_count": 1,
                                     "excerpt_ref_ids": ["evidence:search_excerpt:ko-news"]}]
        foreign = read_cited("operator", "tenant-b")
        assert foreign["data"]["items"] == []
        assert foreign["data"]["sources"]["research_demands"]["withheld_count"] == 1
        return
    assert not report["passed"]
    assert len(paths) == 2
    assert report["citation_counts"] == dict(non_search=2, test=0, redacted=0, unresolved=0, visible=0)
    assert report["non_search_kinds"] == {"strategy_pool": 1, "removed_member": 1}
    assert report["reason"] == "only_non_search_citations"
    assert report["sample_snapshot_reason"] == expected
    assert json.loads(stage._clip(json.dumps(report, sort_keys=True))) == report


def _split(probe, cases, cut="2026-12-20T00:00:00Z", meeting=None):
    return read_after(probe, cases, probe._parse_instant(cut), meeting)


def read_after(probe, cases, after, meeting=None):
    # Reuse read()'s fixtures by wrapping probe.run to inject the cut.
    original = probe.run
    try:
        probe.run = lambda f: original(f, after)
        return read(probe, cases, meeting)
    finally:
        probe.run = original


def unavailable_5xx(cid, composed_at):
    return dict(case(cid, [], status="unavailable", reason="search_gateway:http_503",
                     unavailable=[{"owner": "search_gateway", "reason": "http_503"}]),
                composed_at=composed_at)


def test_time_split_groups_old_failure_new_pass_and_keeps_cumulative_verdict(probe):
    cases = [dict(unavailable_5xx("old-fail", "2026-12-19T23:59:59Z")),
             dict(case("new-pass"), composed_at="2026-12-20T00:00:01Z"),
             dict(case("new-fail", GOOD[:1]), composed_at="2026-12-21T00:00:00Z")]
    split = _split(probe, cases)["diagnostics"]["time_split"]
    assert split["after"]["case_files"] == 2 and split["after"]["relevant"] == 1
    assert split["after"]["not_relevant"] == 1 and split["after"]["search_http_5xx"] == 0
    assert split["at_or_before"]["case_files"] == 1 and split["at_or_before"]["search_http_5xx"] == 1
    assert split["unknown"]["case_files"] == 0 and split["after_utc"] == "2026-12-20T00:00:00Z"
    # Only the pre-cut failure plus a passing cut-later case: judged population passes while history stays visible.
    report = _split(probe, cases[:2])
    assert report["passed"] and report["not_relevant"] == 0 and report["relevant"] == 1
    assert report["diagnostics"]["time_split"]["after"]["not_relevant"] == 0
    assert report["diagnostics"]["time_split"]["at_or_before"]["not_relevant"] == 1
    assert report["diagnostics"]["time_split"]["at_or_before"]["search_http_5xx"] == 1
    assert report["diagnostics"]["time_split"]["at_or_before"]["reasons"] == {"search_http_5xx": 1}


def test_time_split_boundary_timezone_and_unknown(probe):
    cases = [dict(case("at-cut"), composed_at="2026-12-20T08:00:00+08:00"),
             dict(case("tz-after"), composed_at="2026-12-20T08:00:01+08:00"),
             dict(case("naive"), composed_at="2026-12-25T00:00:00"),
             dict(case("date-only"), composed_at="2026-12-25"),
             dict(case("garbage"), composed_at="soon"),
             dict(case("number"), composed_at=1766188800)]
    split = _split(probe, cases)["diagnostics"]["time_split"]
    assert (split["at_or_before"]["case_files"], split["after"]["case_files"],
            split["unknown"]["case_files"]) == (1, 1, 4)
    assert split["unknown"]["relevant"] == 4
    # A meeting read without composed_at stays unknown, never inferred from the meeting.
    meeting = {"status": "ok", "items": GOOD, "truncated": False, "question": case("x")["groups"]["evidence"]["question"]}
    report = _split(probe, [case("p1"), case("p2")], meeting=meeting)
    assert report["diagnostics"]["time_split"]["unknown"]["case_files"] == 3
    assert report["diagnostics"]["time_split"]["after"]["case_files"] == 0
    with_time = dict(meeting, composed_at="2026-12-21T00:00:00Z")
    assert _split(probe, [case("p1"), case("p2")], meeting=with_time)[
        "diagnostics"]["time_split"]["after"]["case_files"] == 1


def test_run_without_cut_adds_nothing_and_invalid_override_returns_one(probe, monkeypatch, capsys):
    cases = [case("a"), case("b")]
    assert "time_split" not in read(probe, cases)["diagnostics"]
    monkeypatch.setattr(probe, "_request", lambda request: {"access_token": "t"})
    for key in probe.REQUIRED:
        monkeypatch.setenv(key, "https://private.invalid")
    for bad in ("yesterday", "2026-12-20T00:00:00", "2026-12-20"):
        monkeypatch.setenv("ACCEPTANCE_CASE_FILE_AFTER", bad)
        assert probe.main() == 1
        assert "invalid_ACCEPTANCE_CASE_FILE_AFTER" in capsys.readouterr().out


@pytest.mark.parametrize("override,cut", [
    (None, "2026-12-30T21:11:02Z"),
    ("  ", "2026-12-30T21:11:02Z"),
    ("2026-12-23T08:00:00+08:00", "2026-12-23T00:00:00Z"),
])
def test_main_splits_at_the_proven_deploy_unless_overridden(probe, monkeypatch, capsys, override, cut):
    rows = [dict(case("at"), composed_at=cut),
            dict(case("later"), composed_at=cut.replace("Z", ".000001Z"))]
    responses = {"/bff/auth/dev-login": {"access_token": "t"},
                 "/bff/meetings?page_size=50": {"items": []},
                 "/bff/ooda/packets?page_size=100": {"items": [{"packet_id": "p"}]},
                 "/bff/ooda/packets/p": {"data": {"case_file_view": {"case_files": rows}}}}
    for key in probe.REQUIRED:
        monkeypatch.setenv(key, "https://private.invalid")
    monkeypatch.delenv("ACCEPTANCE_CASE_FILE_AFTER", raising=False)
    if override is not None:
        monkeypatch.setenv("ACCEPTANCE_CASE_FILE_AFTER", override)
    monkeypatch.setattr(probe, "_request",
                        lambda request: responses[request.full_url.removeprefix("https://private.invalid")])
    assert probe.main() == 0
    split = json.loads(capsys.readouterr().out)["diagnostics"]["time_split"]
    assert split["after_utc"] == cut
    assert (split["at_or_before"]["case_files"], split["after"]["case_files"]) == (1, 1)


def test_time_split_survives_stage_tail_and_exit_stays_cumulative(probe, monkeypatch, capsys):
    cases = [dict(case(f"private-{i}", GOOD if i < 10 else GOOD[:1]), composed_at="2026-12-21T00:00:00Z")
             for i in range(22)]
    report = _split(probe, cases)
    with monkeypatch.context() as patch:
        patch.setattr(probe, "run", lambda fetch, after=None: report)
        patch.setattr(probe, "_request", lambda request: {"access_token": "t"})
        for key in probe.REQUIRED:
            patch.setenv(key, "https://private.invalid")
        patch.setenv("ACCEPTANCE_CASE_FILE_AFTER", "2026-12-20T00:00:00Z")
        assert probe.main() == 1
    output = capsys.readouterr().out.strip()
    assert len(output) > stage.DETAIL_LIMIT
    expected = json.dumps(report["diagnostics"]["time_split"], sort_keys=True, separators=(",", ":"))
    assert '"time_split":' + expected in stage._clip(output)


def _hosted_case_files():
    """Hosted shape read 2026-12-24 (25 pre-cut: 6 rel, 15 5xx, 4 timeout) + 8 relevant moved past the current cut."""
    old_5xx = [unavailable_5xx(f"old-5xx-{i}", f"2026-12-22T04:{30 + i:02d}:00Z") for i in range(15)]
    old_to = [dict(case(f"old-to-{i}", [], status="unavailable",
                        unavailable=[{"owner": "search_gateway", "reason": "owner_timeout:8s"}]),
                   composed_at=f"2026-12-22T10:0{2 + i}:00Z") for i in range(4)]
    old_rel = [dict(case(f"old-rel-{i}"), composed_at=f"2026-12-21T1{i}:00:00Z") for i in range(6)]
    new_rel = [dict(case(f"new-rel-{i}"), composed_at=f"2026-12-31T0{i}:00:00Z") for i in range(6)]
    meetings = [dict(case(f"mtg-rel-{i}"), composed_at=f"2026-12-31T1{i}:00:00Z")["groups"]["evidence"]
                for i in range(2)]
    return old_5xx + old_to + old_rel + new_rel, meetings


def test_hosted_case_file_shape_passes_and_keeps_full_history_in_tail(probe):
    packets, meetings = _hosted_case_files()
    cut = probe._parse_instant(probe.POST_9552_AFTER)
    responses = {
        "/bff/meetings?page_size=50": {"items": [{"meeting_id": f"m-{i}"} for i in range(2)]},
        "/bff/ooda/packets?page_size=100": {"items": [{"packet_id": f"p-{i}"} for i in range(len(packets))]},
    }
    for i, ev in enumerate(meetings):
        responses[f"/bff/meetings/m-{i}"] = {"data": {
            "meeting_id": f"m-{i}",
            "evidence_search": {**ev, "composed_at": f"2026-12-31T1{i}:00:00Z"},
        }}
    for i, cf in enumerate(packets):
        responses[f"/bff/ooda/packets/p-{i}"] = {"data": {"case_file_view": {"case_files": [cf]}}}
    report = probe.run(responses.__getitem__, cut)
    assert report["passed"] and not report["skipped"]
    assert report["case_files_from_new_composer"] == 33 and report["case_files_judged"] == 8
    assert report["relevant"] == 8 and report["not_relevant"] == 0 and report["failed"] == 0
    before = report["diagnostics"]["time_split"]["at_or_before"]
    assert before["case_files"] == 25 and before["relevant"] == 6
    assert before["not_relevant"] == 15 and before["failed"] == 4
    assert before["search_http_5xx"] == 15
    assert before["reasons"] == {"search_http_5xx": 15, "search_timeout": 4}
    tail = stage._clip(probe._output(report))
    assert '"search_http_5xx":15' in tail and '"search_timeout":4' in tail


@pytest.mark.parametrize("bad_case,reason", [
    (dict(case("post-to", [], status="unavailable",
               unavailable=[{"owner": "search_gateway", "reason": "owner_timeout:8s"}]),
          composed_at="2026-12-31T09:00:00Z"), "search_timeout"),
    (unavailable_5xx("post-5xx", "2026-12-31T09:00:00Z"), "search_http_5xx"),
    (dict(case("post-short", GOOD[:1]), composed_at="2026-12-31T09:00:00Z"), "insufficient_excerpts"),
    (dict(case("missing-time", [], status="unavailable",
               unavailable=[{"owner": "search_gateway", "reason": "owner_timeout:8s"}])), "search_timeout"),
    (dict(case("bad-time", GOOD[:1]), composed_at="not-a-time"), "insufficient_excerpts"),
])
def test_post_cut_or_unknown_failure_keeps_probe_red(probe, bad_case, reason):
    packets, _ = _hosted_case_files()
    report = read_after(probe, [*packets, bad_case], probe._parse_instant(probe.POST_9552_AFTER))
    assert not report["passed"] and not report["skipped"]
    assert report["diagnostics"]["primary_reasons"][reason] == 1


def test_only_pre_cut_case_files_skips_and_only_no_question_after_cut_fails(probe, monkeypatch, capsys):
    old_only = [unavailable_5xx("old", "2026-12-22T04:51:00Z"),
                dict(case("old-rel"), composed_at=probe.POST_9552_AFTER)]
    responses = {"/bff/auth/dev-login": {"access_token": "t"},
                 "/bff/meetings?page_size=50": {"items": []},
                 "/bff/ooda/packets?page_size=100": {"items": [{"packet_id": "p"}]},
                 "/bff/ooda/packets/p": {"data": {"case_file_view": {"case_files": old_only}}}}
    for key in probe.REQUIRED:
        monkeypatch.setenv(key, "https://private.invalid")
    monkeypatch.delenv("ACCEPTANCE_CASE_FILE_AFTER", raising=False)
    monkeypatch.setattr(probe, "_request",
                        lambda request: responses[request.full_url.removeprefix("https://private.invalid")])
    assert probe.main() == 77
    skipped = json.loads(capsys.readouterr().out)
    assert skipped["skipped"] and not skipped["passed"]
    assert skipped["reason"] == probe.NO_CASE_FILE_AFTER_CUT
    assert skipped["diagnostics"]["time_split"]["at_or_before"]["search_http_5xx"] == 1
    no_q = read_after(probe, [dict(case("nq", [], status="empty", reason="no_question"),
                                   composed_at="2026-12-31T00:00:00Z")],
                      probe._parse_instant(probe.POST_9552_AFTER))
    assert not no_q["passed"] and not no_q["skipped"] and no_q["reason"] == "no_relevant_case"


@pytest.mark.parametrize("passing,post_timeout,code", [
    (0, None, 77), (1, None, 0), (100, None, 0), (0, "2026-12-30T21:11:03Z", 1),
    (100, "2026-12-30T21:32:00Z", 1), (100, "2026-12-30T21:34:31Z", 1),
])
def test_pre_9552_meeting_timeout_is_history_and_any_later_timeout_fails(probe, monkeypatch, capsys,
                                                                        passing, post_timeout, code):
    """main() with the default cut: the one pre-#9552 meeting timeout stays visible but no longer decides."""
    def timed_out(composed_at):
        group = case("t", [], status="unavailable",
                     unavailable=[{"owner": "search_gateway", "reason": "owner_timeout:8s"}])["groups"]["evidence"]
        return {**group, "composed_at": composed_at}

    meetings = {"old": timed_out("2026-12-30T16:00:00Z")}
    if post_timeout:
        meetings["new"] = timed_out(post_timeout)
    rows = [dict(case(f"ok-{i}"), composed_at="2026-12-30T22:00:00Z") for i in range(passing)]
    responses = {"/bff/auth/dev-login": {"access_token": "t"},
                 "/bff/meetings?page_size=50": {"items": [{"meeting_id": m} for m in meetings]},
                 "/bff/ooda/packets?page_size=100": {"items": [{"packet_id": "p"}]},
                 "/bff/ooda/packets/p": {"data": {"case_file_view": {"case_files": rows}}},
                 **{f"/bff/meetings/{m}": {"data": {"meeting_id": m, "evidence_search": group}}
                    for m, group in meetings.items()}}
    for key in probe.REQUIRED:
        monkeypatch.setenv(key, "https://private.invalid")
    monkeypatch.delenv("ACCEPTANCE_CASE_FILE_AFTER", raising=False)
    monkeypatch.setattr(probe, "_request",
                        lambda request: responses[request.full_url.removeprefix("https://private.invalid")])
    assert probe.main() == code
    tail = stage._clip(capsys.readouterr().out.strip())
    expected = {"case_files": 1, "failed": 1, "reasons": {"search_timeout": 1}}
    report = probe.run(lambda path: responses[path], probe._parse_instant(probe.POST_9552_AFTER))
    history = report["diagnostics"]["time_split"]["at_or_before"]
    assert {key: history[key] for key in expected} == expected
    assert '"time_split":' + json.dumps(report["diagnostics"]["time_split"], sort_keys=True,
                                        separators=(",", ":")) in tail
    assert report["failed"] == int(post_timeout is not None) and report["relevant"] == passing


def _hosted_demand_page(demand_id="rd-49da96dd116b34d280f6", when="2026-12-24T10:10:32Z",
                        *, verified_counts=None, truncated=False, include_fields=True):
    items = []
    for i in range(8):
        ref = f"evidence:search_excerpt:ko-hosted-{i}"
        items.append({"id": ref, "ref_id": ref, "ref_kind": "knowledge_object", "source_owner": "search",
                      "cited_as": [ref], "redacted": True, "required_capability": "artifact.read",
                      "cited_by": [{"entity_type": "research_demand", "entity_ref": demand_id,
                                    "source": "research_demands", "time": when}]})
    for i in range(11):
        ref = f"facts:strategy_pool:persona-x@{i}"
        items.append({"id": ref, "ref_id": ref, "ref_kind": "strategy_pool", "source_owner": "persona",
                      "cited_as": [ref], "redacted": False,
                      "cited_by": [{"entity_type": "research_demand", "entity_ref": demand_id,
                                    "source": "research_demands", "time": when}]})
    src = {"status": "ok", "truncated": False}
    if include_fields:
        src["verified_search_excerpts_by_demand"] = {} if verified_counts is None else verified_counts
        src["verified_search_excerpts_truncated"] = truncated
    return {"data": {"items": items, "summary": {"complete": True, "references_truncated": False},
                     "sources": {"research_demands": src}},
            "page_info": {"total": len(items), "next_page_token": None}}


def test_hosted_demand_shape_redacted_count_cases(demand_probe):
    after = demand_probe._instant(demand_probe.FIXED_AFTER)
    did = "rd-49da96dd116b34d280f6"
    # 8 redacted search excerpt rows + 11 non-search rows with verified count 8 -> passes.
    ok_page = _hosted_demand_page(did, verified_counts={did: 8})
    passed = demand_probe.run(lambda _: ok_page, after)
    assert passed["passed"] and not passed["skipped"] and passed["counts_complete"]
    assert passed["citation_counts"] == dict(redacted=8, non_search=11, visible=0, test=0, unresolved=0)
    assert passed["research_demands_citing_non_test_excerpt"] == 0
    assert passed["research_demands_with_verified_excerpt_count"] == 1
    assert passed["verified_search_excerpt_count"] == 8
    assert passed["cited"] == [] and did not in str(passed)
    # Same rows with count 0 -> fails.
    zero_page = _hosted_demand_page(did, verified_counts={did: 0})
    zero = demand_probe.run(lambda _: zero_page, after)
    assert not zero["passed"] and not zero["skipped"] and zero["reason"] == "no_verified_search_excerpt"
    # Missing count field (older backend) -> fails with its own reason.
    old_page = _hosted_demand_page(did, include_fields=False)
    old = demand_probe.run(lambda _: old_page, after)
    assert not old["passed"] and old["reason"] == "missing_verified_search_excerpt_counts"
    assert not old["verified_search_excerpt_counts_present"]
    # Malformed count field -> same distinct reason.
    bad_page = _hosted_demand_page(did, verified_counts={did: "8"})
    bad = demand_probe.run(lambda _: bad_page, after)
    assert not bad["passed"] and bad["reason"] == "missing_verified_search_excerpt_counts"
    # Pre-cutoff demand count cannot satisfy a post-cutoff demand with count 0.
    pre_page = _hosted_demand_page(did, verified_counts={"rd-old": 8, did: 0})
    assert not demand_probe.run(lambda _: pre_page, after)["passed"]
    # Truncated count list omitting the post-cutoff demand -> fails incomplete.
    trunc_page = _hosted_demand_page(did, verified_counts={"rd-newer": 0}, truncated=True)
    trunc = demand_probe.run(lambda _: trunc_page, after)
    assert not trunc["passed"] and not trunc["counts_complete"]
    assert trunc["reason"] == "verified_search_excerpt_counts_truncated"
