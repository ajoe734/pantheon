"""Offline regressions for the owner-receipt boundary of retrieval evaluation."""
import json
from unittest.mock import MagicMock

import psycopg
import pytest

from services.search.evaluation import run_retrieval_eval as runner
from services.search.tests.test_retrieval_eval_minimum_cohort import (
    _install_meetings, _meeting_request, _row, _signed_case_file,
)

ARGS = ["--dsn", "unused", "--persona", "owner"]
HELPED_PACKET = "ooda-persona-" + "b" * 64


def _database(monkeypatch, rows, manual_labels):
    """Exercise the real RLS loader, including any attempt to read manual annotations."""
    connect = MagicMock()
    cur = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    statements = []

    def execute(sql, params=()):
        statements.append(sql)
        if "FROM retrieval_query_labels" in sql:
            cur.fetchall.return_value = manual_labels
        elif "GROUP BY source_event_id" in sql:
            cur.fetchall.return_value = []
        elif "FROM retrieval_query_log" in sql:
            cur.fetchall.return_value = rows

    cur.execute.side_effect = execute
    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(runner.OwnerEvidenceConfig, "from_env", lambda **kw: runner.OwnerEvidenceConfig())
    return statements


def _no_replay(*args, **kwargs):
    pytest.fail("unexpected replay")


@pytest.mark.parametrize("annotated", [False, True])
def test_unattributed_manual_labels_never_qualify(monkeypatch, capsys, annotated):
    rows = [_row(i) for i in range(150)]
    manual = [{"query_log_id": r["query_log_id"], "source_event_id": "evi-long"} for r in rows]
    statements = _database(monkeypatch, rows, manual if annotated else [])
    monkeypatch.setattr(runner, "replay_batch", _no_replay)
    assert runner.main([*ARGS, "--inventory-only"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["queries_scanned"] == 150
    assert runner.main(ARGS) == 2
    formal = json.loads(capsys.readouterr().out)
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == 0
    assert formal["label_recovery"]["by_caller_path"]["unattributed"]["excluded_by_reason"] == {
        "missing_attribution": 150
    }
    assert runner.load_recorded("unused", "default", ["owner"])[1] == {}
    assert "SET TRANSACTION READ ONLY" in statements
    assert "SET LOCAL ROLE pantheon_retrieval" in statements
    assert not any("retrieval_query_labels" in sql for sql in statements)


@pytest.mark.parametrize("valid", [149, 150])
def test_manual_label_cannot_supply_last_receipt(monkeypatch, capsys, valid):
    rows = [_row(i, **_meeting_request(i), returned_ids=["ko-long", "ko-other"],
                 returned_source_event_ids=["evi-long", "manual"]) for i in range(150)]
    manual = [{"query_log_id": r["query_log_id"], "source_event_id": "manual"} for r in rows]
    statements = _database(monkeypatch, rows, manual)
    _install_meetings(monkeypatch, {i: {"ko-long"} for i in range(valid)})
    expected = {f"q{i}": {"evi-long"} for i in range(valid)}
    assert runner.load_recorded("unused", "default", ["owner"])[1] == expected
    assert runner.main([*ARGS, "--inventory-only"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["reasons"] == (["batch_below_threshold"] if valid == 149 else [])
    replayed = []

    def replay(rows, labels, **kwargs):
        replayed.append(labels)
        return [], []

    monkeypatch.setattr(runner, "replay_batch", replay)
    monkeypatch.setattr(runner, "_evaluate", lambda samples: {})
    assert runner.main(ARGS) == 2  # No rankings supplied by the replay spy.
    formal = json.loads(capsys.readouterr().out)
    assert inventory["qualified_queries"] == formal["comparison"]["batch_queries"] == valid
    assert formal["label_recovery"]["totals"]["labelled_from_owner_citation"] == valid
    assert replayed == ([expected] if valid == 150 else [])
    assert not any("retrieval_query_labels" in sql for sql in statements)


def test_wrong_scope_event_request_or_source_cannot_qualify(monkeypatch):
    rows = [_row(i, **_meeting_request(i)) for i in range(12)]
    meetings = _install_meetings(monkeypatch, {i: {"ko-long"} for i in range(12)})
    meetings["mtg-0"]["tenant_id"] = "other"
    meetings["mtg-1"]["case_file"]["subject"]["persona_id"] = "other"
    meetings["mtg-2"]["meeting_id"] = "mtg-wrong"
    meetings["mtg-3"]["case_file"]["groups"]["evidence"]["search_request_id"] = "wrong"
    rows[4]["request_id"] = "wrong"
    rows[5]["returned_ids"] = ["never-cited"]
    rows[6]["returned_source_event_ids"] = []
    rows[7]["caller_decision_type"] = "weight_change"
    rows[8].update(_meeting_request(9))
    rows[10].update(persona_id=None, persona_private=False)
    meetings["mtg-11"]["case_file"]["subject"]["decision_type"] = "weight_change"
    labels, recovery = runner.recover_owner_labels(rows, tenant_id="default", personas=["owner"])
    assert labels == {}
    assert recovery["totals"]["excluded"] == len(rows)
    assert recovery["by_caller_path"]["meeting"]["excluded_by_reason"] == {
        "unverified_scope": 3,
        "decision_type_mismatch": 1,
        "unverified_request_binding": 3,
        "cited_item_not_in_returned_results": 1,
        "no_returned_results": 1,
        "duplicate_requests_for_event": 2,
    }


@pytest.mark.parametrize(("ids", "sources", "expected"), [
    (["ko-long", ""], ["", "unrelated"], {}),
    (["ko-long"], [None, "unrelated"], {}),
    (["ko-long", "other"], ["evi-long", "ko-long"], {}),
    (["", "ko-long"], ["unrelated", "evi-long"], {"q0": {"evi-long"}}),
    (["ko-long"], ["ko-long"], {"q0": {"ko-long"}}),
])
def test_citation_requires_unambiguous_returned_source(monkeypatch, ids, sources, expected):
    row = _row(0, **_meeting_request(0), returned_ids=ids, returned_source_event_ids=sources)
    _install_meetings(monkeypatch, {0: {"ko-long"}})
    labels, report = runner.recover_owner_labels([row], tenant_id="default", personas=["owner"])
    assert labels == expected
    assert report["totals"]["labelled"] == len(expected)


@pytest.mark.parametrize("projected", [False, True])
def test_conflicting_case_file_request_rejects_even_a_cited_returned_item(monkeypatch, projected):
    packet_id = "ooda-persona-" + "a" * 64
    row = _row(0, caller_decision_type="weight_change", source_event_id=packet_id,
               request_id=f"case-file-{packet_id}")
    case = _signed_case_file(tenant_id="default", persona_id="owner", decision_type="weight_change",
                             evidence_ids=["ko-long"], search_request_id="case-file-other")
    decision = {
        "case_file_id": case["case_file_id"],
        "case_file_digest": case["digest"],
        "cited_case_file_item_ids": ["evidence:search_excerpt:ko-long"],
    }
    cycle = {"phase": "terminal", "decisions": [decision]}
    packet = {
        "packet_id": packet_id, "tenant_id": "default", "persona_ids": ["owner"],
        "status": "closed", "persona_cycle": cycle,
    }
    if projected:
        view = {**case, **case["subject"]}
        del view["subject"]
        packet["case_file_view"] = {"status": "ok", "case_files": [view]}
    else:
        cycle["case_files"] = {case["case_file_id"]: case}
    monkeypatch.setattr(runner.OwnerReceiptReader, "get_ooda_packet", lambda self, key: (packet, None))
    labels, report = runner.recover_owner_labels(
        [row], tenant_id="default", personas=["owner"], owner_config=runner.OwnerEvidenceConfig()
    )
    assert labels == {}
    assert report["by_caller_path"]["persona_cycle"]["excluded_by_reason"] == {"case_file_binding_invalid": 1}


def _recover_helped_mark(monkeypatch, *, decision_key=None, **overrides):
    packet = HELPED_PACKET
    decision = decision_key or runner._case_decision_id("default", "owner", packet, 0)
    row = _row(0, caller_decision_type="weight_change", source_event_id=packet,
               request_id=f"case-file-{packet}")
    mark = {
        "decision_id": decision,
        "case_file_id": "casefile-memory",
        "cited_item_ids": ["lessons:memory_institutional:ko-long"],
        "outcome": "helped",
        "evidence_refs": [packet],
        "reason": "frozen_pool_net_of_costs_daily_return_sum",
        "window_end": "2026-12-03",
        **overrides,
    }
    if mark["decision_id"] is None:
        del mark["decision_id"]
    entry = {"tenant_id": "default", "entry_id": "ko-long", "usefulness_marks": {decision: mark}}
    monkeypatch.setattr(runner.OwnerReceiptReader, "list_memory_entries", lambda self: ([entry], None))
    return runner.recover_owner_labels(
        [row], tenant_id="default", personas=["owner"], owner_config=runner.OwnerEvidenceConfig()
    )


@pytest.mark.parametrize("first_ref", ["", " ", None, "other-packet"])
def test_helped_snapshot_cannot_replace_deciding_packet(monkeypatch, first_ref):
    labels, report = _recover_helped_mark(monkeypatch, evidence_refs=[first_ref, HELPED_PACKET])
    assert labels == {}
    assert report["totals"]["labelled_from_memory_helped"] == 0


@pytest.mark.parametrize("decision_id", [None, "", "other-decision"])
def test_helped_mark_must_identify_its_own_decision(monkeypatch, decision_id):
    labels, report = _recover_helped_mark(monkeypatch, decision_id=decision_id)
    assert labels == {}
    assert report["by_caller_path"]["persona_cycle"]["excluded_by_reason"] == {"case_file_binding_invalid": 1}


def test_helped_mark_matches_decision_and_returned_hit(monkeypatch):
    labels, report = _recover_helped_mark(monkeypatch)
    assert labels == {"q0": {"evi-long"}}
    assert report["totals"]["labelled_from_memory_helped"] == 1


def test_persona_decision_key_must_match_citation_receipt(monkeypatch):
    packet = "ooda-persona-" + "c" * 64
    decision = runner._case_decision_id("default", "owner", packet, 0)
    row = _row(0, caller_decision_type="weight_change", source_event_id=packet,
               request_id=f"case-file-{packet}")
    receipt = {
        "decision_id": runner._case_decision_id("default", "owner", packet, 1),
        "tenant_id": "default", "persona_id": "owner", "packet_id": packet,
        "case_file_id": "casefile-outcome",
        "cited_item_ids": ["evidence:search_excerpt:ko-long"],
    }
    persona = {
        "tenant_id": "default", "persona_id": "owner",
        "metadata": {"case_file_outcomes": {"decisions": {decision: receipt}}},
    }
    monkeypatch.setattr(runner.OwnerReceiptReader, "get_persona", lambda self, key: (persona, None))
    labels, report = runner.recover_owner_labels(
        [row], tenant_id="default", personas=["owner"], owner_config=runner.OwnerEvidenceConfig()
    )
    assert labels == {}
    assert report["by_caller_path"]["persona_cycle"]["excluded_by_reason"] == {"case_file_binding_invalid": 1}


@pytest.mark.parametrize(("tenant", "persona_id", "packet", "expected"), [
    ("other", "owner", HELPED_PACKET, {}),
    ("default", "other", HELPED_PACKET, {}),
    ("default", "owner", "ooda-persona-" + "c" * 64, {}),
    ("default", "owner", HELPED_PACKET, {"q0": {"evi-long"}}),
])
def test_persona_decision_id_binds_tenant_persona_and_packet(
    monkeypatch, tenant, persona_id, packet, expected,
):
    # The key and receipt agree, but the ID may belong to a different decision.
    decision = runner._case_decision_id(tenant, persona_id, packet, 19)
    receipt = {
        "decision_id": decision, "tenant_id": "default", "persona_id": "owner",
        "packet_id": HELPED_PACKET, "case_file_id": "casefile-memory",
        "cited_item_ids": ["evidence:search_excerpt:ko-long"],
    }
    persona = {
        "tenant_id": "default", "persona_id": "owner",
        "metadata": {"case_file_outcomes": {"decisions": {decision: receipt}}},
    }
    monkeypatch.setattr(runner.OwnerReceiptReader, "get_persona", lambda self, key: (persona, None))
    labels, report = _recover_helped_mark(monkeypatch, decision_key=decision)
    assert labels == expected
    assert report["totals"]["labelled_from_owner_citation"] == len(expected)
    assert report["totals"]["labelled_from_memory_helped"] == len(expected)
