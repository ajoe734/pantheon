"""Doc 07 §4 closure: atomic CAS, If-Match on accept, request-hash idempotency, retries."""
from __future__ import annotations

import copy
import threading
from typing import Any, Dict

import pytest

from .library_test_support import NONE_ETAG, Clock, h, idem, make_app, make_workspace
from .store import TradingRoomStore

WS = "/bff/agora/trading-room/workspaces"


@pytest.fixture()
def env():
    store = TradingRoomStore()
    client = make_app(store, Clock())
    ws = make_workspace(client)
    return client, store, ws


def layout_op(ws: Dict[str, Any], x: int = 1) -> Dict[str, Any]:
    widget = ws["views"][0]["widgets"][0]
    return {"operations": [{"op": "move_widget", "widgetId": widget["id"],
                            "placement": {**widget["placement"], "x": x}}]}


def patch_layout(client, ws, etag, key=None, body=None, user="u1"):
    return client.patch(f"{WS}/{ws['id']}/layout", headers=h(user, **{"Idempotency-Key": key or idem(), "If-Match": etag}),
                        json=body if body is not None else layout_op(ws))


def versions(store, ws_id):
    return store.list_workspace_version_records(ws_id, tenant_id="t1", user_id="u1")


# ------------------------------------------------------------------ If-Match on accept

def new_proposal(client, strategy="strat-wb", user="u1"):
    r = client.post(f"/bff/agora/strategies/{strategy}/trading-room/proposals",
                    headers=h(user, **{"Idempotency-Key": idem()}), json={"strategyVersion": "V5"})
    assert r.status_code == 201, r.text
    return r.json()


def test_preview_captures_acceptance_mode_and_base(env):
    client, store, ws = env
    body = new_proposal(client)
    meta = body["meta"]
    gen = store.get_workspace_proposal_generation_meta(body["data"]["proposalId"])
    assert gen["acceptanceMode"] == "replace" and gen["baseWorkspaceId"] == ws["workspace"]["id"]
    assert gen["baseWorkspaceEtag"] == ws["etag"] and gen["baseDashboardVersion"] == 1
    fresh = make_app(TradingRoomStore())
    b2 = new_proposal(fresh, strategy="s-new")
    assert fresh is not None and b2["data"]["proposalId"]


def test_accept_requires_if_match_and_rejects_wildcard_and_stale(env):
    client, store, ws = env
    pid = new_proposal(client)["data"]["proposalId"]
    url = f"/bff/agora/strategies/strat-wb/trading-room/proposals/{pid}/accept"
    missing = client.post(url, headers=h(**{"Idempotency-Key": idem()}), json={})
    assert missing.status_code == 428 and missing.json()["detail"]["reason"] == "missing_if_match"
    assert missing.json()["detail"]["details_extra"]["expected_mode"] == "replace"
    star = client.post(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": "*"}), json={})
    assert star.status_code == 412 and star.json()["detail"]["reason"] == "wildcard_if_match_not_allowed"
    wrong = client.post(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": NONE_ETAG}), json={})
    assert wrong.status_code == 412 and wrong.json()["detail"]["reason"] == "workspace_etag_mismatch"
    ok = client.post(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}), json={})
    assert ok.status_code == 200 and ok.json()["data"]["workspace"]["dashboardVersion"] == 2
    st = store.get_workspace_proposal_record(pid)["proposal"]["status"]
    assert st == "accepted"
    assert [d["proposalId"] for d in store.list_workspace_revision_decisions(ws["workspace"]["id"], tenant_id="t1", user_id="u1")
            ][-1] == pid


def test_stale_replace_accept_after_concurrent_edit_is_412_and_atomic(env):
    client, store, ws = env
    pid = new_proposal(client)["data"]["proposalId"]
    edit = patch_layout(client, ws["workspace"], ws["etag"])
    assert edit.status_code == 200
    url = f"/bff/agora/strategies/strat-wb/trading-room/proposals/{pid}/accept"
    stale = client.post(url, headers=h(**{"Idempotency-Key": idem(), "If-Match": ws["etag"]}), json={})
    assert stale.status_code == 412
    assert store.get_workspace_proposal_record(pid)["proposal"]["status"] == "preview"
    assert len(versions(store, ws["workspace"]["id"])) == 2


# ------------------------------------------------------------------ concurrency

def race(store, call_a, call_b):
    """Run two request callables so both pass pre-reads before either commits."""
    barrier = threading.Barrier(2, timeout=10)
    original = store.commit_workspace_mutation

    def gated(**kw):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return original(**kw)

    store.commit_workspace_mutation = gated
    out = [None, None]
    threads = [threading.Thread(target=lambda i=i, f=f: out.__setitem__(i, f())) for i, f in enumerate((call_a, call_b))]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
    finally:
        del store.commit_workspace_mutation
    return out


def test_two_concurrent_edits_with_same_if_match_exactly_one_wins(env):
    client, store, ws = env
    w = ws["workspace"]
    a, b = race(store, lambda: patch_layout(client, w, ws["etag"], body=layout_op(w, 1)),
                lambda: patch_layout(client, w, ws["etag"], body=layout_op(w, 2)))
    assert sorted([a.status_code, b.status_code]) == [200, 412]
    loser = a if a.status_code == 412 else b
    assert loser.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert loser.json()["detail"]["details_extra"]["current_version"] == 2
    assert len(versions(store, w["id"])) == 2  # v1 + exactly one winner
    stored = store.get_workspace_record(w["id"])["workspace"]
    assert stored["dashboardVersion"] == 2


def test_two_concurrent_initial_create_accepts_one_workspace(env):
    client, store, _ws = env
    first = new_proposal(client, strategy="strat-race")["data"]["proposalId"]
    url1 = f"/bff/agora/strategies/strat-race/trading-room/proposals/{first}/accept"
    # a second, independent preview for the same strategy created before either accept
    second_client = make_app(store)
    second = store.get_workspace_proposal_record(first)
    p2 = copy.deepcopy(second["proposal"])
    p2["proposalId"] = "trp_second_preview"
    store.upsert_workspace_proposal(p2, tenant_id="t1", user_id="u1", generation_meta=second["generation_meta"])
    store._workspace_proposals[first]["proposal"]["status"] = "preview"  # both previews are live (cross-device race)
    url2 = f"/bff/agora/strategies/strat-race/trading-room/proposals/trp_second_preview/accept"
    a, b = race(store,
                lambda: client.post(url1, headers=h(**{"Idempotency-Key": idem(), "If-Match": NONE_ETAG}), json={}),
                lambda: second_client.post(url2, headers=h(**{"Idempotency-Key": idem(), "If-Match": NONE_ETAG}), json={}))
    assert sorted([a.status_code, b.status_code]) == [200, 412], (a.text, b.text)
    loser = a if a.status_code == 412 else b
    assert loser.json()["detail"]["reason"] == "workspace_already_exists"
    assert loser.json()["detail"]["details_extra"]["current_workspace_id"]
    mine = [w for w in store.list_workspaces(tenant_id="t1", user_id="u1") if w["strategyId"] == "strat-race"]
    assert len(mine) == 1 and mine[0]["dashboardVersion"] == 1


# ------------------------------------------------------------------ idempotency

def test_replay_returns_exact_status_etag_body_with_zero_new_rows(env):
    client, store, ws = env
    w = ws["workspace"]
    key = idem()
    first = patch_layout(client, w, ws["etag"], key=key)
    assert first.status_code == 200 and "Idempotency-Replayed" not in first.headers
    n = len(versions(store, w["id"]))
    again = patch_layout(client, w, ws["etag"], key=key)
    assert again.status_code == 200 and again.headers["Idempotency-Replayed"] == "true"
    assert again.headers["etag"] == first.headers["etag"]
    assert again.json()["data"]["dashboardVersion"] == first.json()["data"]["dashboardVersion"] == 2
    assert len(versions(store, w["id"])) == n
    assert len(store._idempotency_receipts) >= 1


def test_same_key_different_payload_or_if_match_conflicts(env):
    client, store, ws = env
    w = ws["workspace"]
    key = idem()
    assert patch_layout(client, w, ws["etag"], key=key).status_code == 200
    diff = patch_layout(client, w, ws["etag"], key=key, body=layout_op(w, 9))
    assert diff.status_code == 409 and diff.json()["detail"]["reason"] == "idempotency_payload_mismatch"
    other_if_match = patch_layout(client, w, '"tr-workspace:other"', key=key)
    assert other_if_match.status_code == 409


def test_validation_and_cas_failures_do_not_poison_the_key(env):
    client, store, ws = env
    w = ws["workspace"]
    key = idem()
    baseline = dict(store._idempotency_receipts)
    bad = patch_layout(client, w, ws["etag"], key=key, body={"operations": []})
    assert bad.status_code == 400
    stale = patch_layout(client, w, '"tr-workspace:stale"', key=key)
    assert stale.status_code == 412
    assert store._idempotency_receipts == baseline
    ok = patch_layout(client, w, ws["etag"], key=key)
    assert ok.status_code == 200 and "Idempotency-Replayed" not in ok.headers


def test_crash_before_commit_rolls_back_every_write(env, monkeypatch):
    client, store, ws = env
    w = ws["workspace"]
    pid = new_proposal(client)["data"]["proposalId"]
    before = copy.deepcopy((store._workspaces, store._workspace_versions, store._workspace_proposals,
                            store._workspace_revision_decisions, store._idempotency_receipts))
    original = store.record_workspace_revision_decision

    def boom(*a, **k):
        raise RuntimeError("db went away")

    store.record_workspace_revision_decision = boom  # last write of the accept commit
    key = idem()
    url = f"/bff/agora/strategies/strat-wb/trading-room/proposals/{pid}/accept"
    with pytest.raises(RuntimeError):
        client.post(url, headers=h(**{"Idempotency-Key": key, "If-Match": ws["etag"]}), json={})
    del store.record_workspace_revision_decision
    after = (store._workspaces, store._workspace_versions, store._workspace_proposals,
             store._workspace_revision_decisions, store._idempotency_receipts)
    assert after == before  # workspace, version, proposal, decision and receipt all rolled back
    retry = client.post(url, headers=h(**{"Idempotency-Key": key, "If-Match": ws["etag"]}), json={})
    assert retry.status_code == 200 and "Idempotency-Replayed" not in retry.headers
    assert retry.json()["data"]["workspace"]["dashboardVersion"] == 2


def test_crash_after_commit_before_response_replays_exact_result(env):
    client, store, ws = env
    pid = new_proposal(client)["data"]["proposalId"]
    key = idem()
    url = f"/bff/agora/strategies/strat-wb/trading-room/proposals/{pid}/accept"
    headers = h(**{"Idempotency-Key": key, "If-Match": ws["etag"]})
    first = client.post(url, headers=headers, json={"expectedStatus": "preview"})
    assert first.status_code == 200  # the client never saw this response; it retries
    n_versions, n_decisions = len(versions(store, ws["workspace"]["id"])), len(
        store.list_workspace_revision_decisions(ws["workspace"]["id"], tenant_id="t1", user_id="u1"))
    retry = client.post(url, headers=headers, json={"expectedStatus": "preview"})
    assert retry.status_code == 200 and retry.headers["Idempotency-Replayed"] == "true"
    assert retry.headers["etag"] == first.headers["etag"]
    assert retry.json()["data"]["version"]["id"] == first.json()["data"]["version"]["id"]
    assert len(versions(store, ws["workspace"]["id"])) == n_versions
    assert len(store.list_workspace_revision_decisions(ws["workspace"]["id"], tenant_id="t1", user_id="u1")) == n_decisions


def test_concurrent_identical_retries_execute_once(env):
    client, store, ws = env
    w = ws["workspace"]
    key = idem()
    a, b = race(store, lambda: patch_layout(client, w, ws["etag"], key=key), lambda: patch_layout(client, w, ws["etag"], key=key))
    assert sorted([a.status_code, b.status_code]) == [200, 200]
    assert sorted(["Idempotency-Replayed" in a.headers, "Idempotency-Replayed" in b.headers]) == [False, True]
    assert len(versions(store, w["id"])) == 2


def test_idempotency_key_format_and_receipt_scope(env):
    client, store, ws = env
    w = ws["workspace"]
    bad = patch_layout(client, w, ws["etag"], key="x" * 129)
    assert bad.status_code == 400
    key = idem()
    baseline = len(store._idempotency_receipts)
    assert patch_layout(client, w, ws["etag"], key=key).status_code == 200
    # another user's identical key is a different receipt scope and cannot read this workspace
    other = patch_layout(client, w, ws["etag"], key=key, user="u2")
    assert other.status_code == 403
    assert len(store._idempotency_receipts) == baseline + 1


def test_widget_revision_and_rollback_use_atomic_commit_and_replay(env):
    client, store, ws = env
    w = ws["workspace"]
    ed = patch_layout(client, w, ws["etag"])
    v2 = ed.json()["data"]
    key = idem()
    rb = client.post(f"{WS}/{w['id']}/versions/trdv_{w['id']}_v1/rollback",
                     headers=h(**{"Idempotency-Key": key, "If-Match": ed.headers["etag"]}), json={"reason": "undo"})
    assert rb.status_code == 200, rb.text
    again = client.post(f"{WS}/{w['id']}/versions/trdv_{w['id']}_v1/rollback",
                        headers=h(**{"Idempotency-Key": key, "If-Match": ed.headers["etag"]}), json={"reason": "undo"})
    assert again.status_code == 200 and again.headers["Idempotency-Replayed"] == "true"
    assert again.json()["data"]["rollbackOfVersion"]["id"] == f"trdv_{w['id']}_v1"
    assert len(versions(store, w["id"])) == 3 and v2["dashboardVersion"] == 2


def test_no_duplicate_mutation_wrapper_remains():
    import inspect
    from . import service
    src = inspect.getsource(service)
    # the only multi-call persistence wrapper was replaced by one atomic store commit
    assert "self.store.upsert_workspace(" not in src
    assert "def record_workspace_version(" not in src  # non-atomic wrapper retired
    assert src.count("commit_workspace_mutation(") == 1


# ------------------------------------------------------------------ memory double parity (UoW rollback)

def test_memory_pre_receipt_fault_rolls_back_and_retry_creates_exactly_one_proposal():
    store = TradingRoomStore()
    client = make_app(store, Clock())
    key = idem()
    real = store.record_idempotency_receipt

    def boom(*_a, **_k):
        raise RuntimeError("injected fault before receipt")

    store.record_idempotency_receipt = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        client.post("/bff/agora/strategies/s-x/trading-room/proposals", headers=h(**{"Idempotency-Key": key}),
                    json={"strategyVersion": "V4"})
    store.record_idempotency_receipt = real  # type: ignore[method-assign]
    assert store._workspace_proposals == {} and store.idempotency_receipt_count("t1", "u1") == 0
    first = client.post("/bff/agora/strategies/s-x/trading-room/proposals", headers=h(**{"Idempotency-Key": key}),
                        json={"strategyVersion": "V4"})
    replay = client.post("/bff/agora/strategies/s-x/trading-room/proposals", headers=h(**{"Idempotency-Key": key}),
                         json={"strategyVersion": "V4"})
    assert first.status_code == replay.status_code == 201 and replay.json() == first.json()
    assert len(store._workspace_proposals) == 1


def test_memory_large_receipt_is_exact_not_truncated_and_oversize_fails_pre_commit(monkeypatch):
    from . import library_budgets as B
    store = TradingRoomStore()
    client = make_app(store, Clock())
    key = idem()
    first = client.post("/bff/agora/strategies/s-big/trading-room/proposals", headers=h(**{"Idempotency-Key": key}),
                        json={"strategyVersion": "V4"})
    assert first.status_code == 201
    stored = next(iter(store._idempotency_receipts.values()))["response_body"]
    assert "_truncated" not in stored and "proposal" in stored
    monkeypatch.setattr(B, "IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES", 64)
    over = client.post("/bff/agora/strategies/s-big2/trading-room/proposals", headers=h(**{"Idempotency-Key": idem()}),
                       json={"strategyVersion": "V4"})
    assert over.status_code == 413  # LibraryError translated to HTTP (PR #8646 residual b)
    assert "s-big2" not in json_dump(store._workspace_proposals)


def json_dump(value: Any) -> str:
    import json
    return json.dumps(value, default=str)


def test_memory_clock_advance_workspace_proposals_and_mutations_preserve_meta_headers_and_snapshots():
    """Clock-advance replay on workspace proposals, widget revisions, triggers, and rollback preserves meta + headers."""
    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)

    k_prop = idem()
    prop1 = client.post("/bff/agora/strategies/strat-mem/trading-room/proposals",
                        headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})
    assert prop1.status_code == 201 and "Idempotency-Replayed" not in prop1.headers
    pid = prop1.json()["data"]["proposalId"]

    k_acc = idem()
    acc1 = client.post(f"/bff/agora/strategies/strat-mem/trading-room/proposals/{pid}/accept",
                       headers=h(**{"Idempotency-Key": k_acc, "If-Match": NONE_ETAG}),
                       json={"expectedStatus": "preview"})
    assert acc1.status_code == 200 and "Idempotency-Replayed" not in acc1.headers
    ws = acc1.json()["data"]["workspace"]
    wid = ws["id"]

    # Reject a second proposal
    prop2 = client.post("/bff/agora/strategies/strat-mem/trading-room/proposals",
                        headers=h(**{"Idempotency-Key": idem()}), json={"strategyVersion": "V5"})
    pid2 = prop2.json()["data"]["proposalId"]
    k_rej = idem()
    rej1 = client.post(f"/bff/agora/strategies/strat-mem/trading-room/proposals/{pid2}/reject",
                       headers=h(**{"Idempotency-Key": k_rej}), json={"reason": "skip"})
    assert rej1.status_code == 200 and "Idempotency-Replayed" not in rej1.headers

    # Widget revision create + accept + rollback
    target_w = ws["views"][0]["widgets"][0]
    k_wrev = idem()
    wrev_body = {
        "instruction": "rename",
        "proposedSpec": {**target_w, "title": "mem-revised"},
        "rationale": "clearer widget title",
        "warnings": [],
        "dataAvailability": "full",
    }
    wrev1 = client.post(f"{WS}/{wid}/widgets/{target_w['id']}/revision-proposals",
                        headers=h(**{"Idempotency-Key": k_wrev}), json=wrev_body)
    assert wrev1.status_code == 201, wrev1.text
    wrp_id = wrev1.json()["data"]["id"]

    k_wacc = idem()
    wacc1 = client.post(f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/accept",
                        headers=h(**{"Idempotency-Key": k_wacc, "If-Match": acc1.headers["etag"]}),
                        json={"acceptanceAction": "apply"})
    assert wacc1.status_code == 200

    k_rb = idem()
    rb1 = client.post(f"{WS}/{wid}/versions/trdv_{wid}_v1/rollback",
                      headers=h(**{"Idempotency-Key": k_rb, "If-Match": wacc1.headers["etag"]}),
                      json={"reason": "undo"})
    assert rb1.status_code == 200

    k_trig = idem()
    trig_body = {"trigger": "strategy_version_selected", "strategyVersion": "V6"}
    trig1 = client.post(f"{WS}/{wid}/revision-proposals/triggers",
                        headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert trig1.status_code == 200 and "Idempotency-Replayed" not in trig1.headers, trig1.text

    # Mutate stored proposal & version status afterwards, then advance clock
    store._workspace_versions[wid][0]["status"] = "mutated_after_rollback"
    store._widget_revision_proposals[wrp_id]["proposal"]["status"] = "mutated_after_accept"
    clock.iso = "2026-06-22T17:45:00Z"

    pairs = [
        (prop1, client.post("/bff/agora/strategies/strat-mem/trading-room/proposals",
                            headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})),
        (acc1, client.post(f"/bff/agora/strategies/strat-mem/trading-room/proposals/{pid}/accept",
                           headers=h(**{"Idempotency-Key": k_acc, "If-Match": NONE_ETAG}),
                           json={"expectedStatus": "preview"})),
        (rej1, client.post(f"/bff/agora/strategies/strat-mem/trading-room/proposals/{pid2}/reject",
                           headers=h(**{"Idempotency-Key": k_rej}), json={"reason": "skip"})),
        (wrev1, client.post(f"{WS}/{wid}/widgets/{target_w['id']}/revision-proposals",
                            headers=h(**{"Idempotency-Key": k_wrev}), json=wrev_body)),
        (wacc1, client.post(f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/accept",
                            headers=h(**{"Idempotency-Key": k_wacc, "If-Match": acc1.headers["etag"]}),
                            json={"acceptanceAction": "apply"})),
        (rb1, client.post(f"{WS}/{wid}/versions/trdv_{wid}_v1/rollback",
                          headers=h(**{"Idempotency-Key": k_rb, "If-Match": wacc1.headers["etag"]}),
                          json={"reason": "undo"})),
        (trig1, client.post(f"{WS}/{wid}/revision-proposals/triggers",
                            headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)),
    ]
    for orig, rep in pairs:
        assert rep.status_code == orig.status_code
        assert rep.headers.get("Idempotency-Replayed") == "true"
        assert rep.headers.get("etag") == orig.headers.get("etag")
        assert rep.json() == orig.json()
        assert rep.json()["meta"]["snapshot_at"] == "2026-06-22T10:00:00Z"

    # Follow-up non-idempotent proposal create does NOT inherit stale replay state
    fresh_no_key = client.post("/bff/agora/strategies/strat-nokey/trading-room/proposals",
                               headers=h(), json={"strategyVersion": "V4"})
    assert fresh_no_key.status_code == 201
    assert "Idempotency-Replayed" not in fresh_no_key.headers
    assert fresh_no_key.json()["meta"]["snapshot_at"] == "2026-06-22T17:45:00Z"

    # Legacy _truncated stub fails closed with 409 library_replay_snapshot_missing
    from .library_models import IdempotencyContext, request_sha256
    k_trunc = idem()
    rsha = request_sha256(method="POST", path="/bff/agora/strategies/strat-tr/trading-room/proposals",
                          if_match=None, body={"strategyVersion": "V4"})
    store.record_idempotency_receipt(
        "t1", "u1", IdempotencyContext("trading_room.workspace_proposal.create", "strat-tr", k_trunc, rsha),
        status=201, etag='"tr-proposal:old"', body={"_truncated": True, "_ref": {"proposalId": "old"}},
        ref={"proposalId": "old"}, now=clock.iso,
    )
    bad = client.post("/bff/agora/strategies/strat-tr/trading-room/proposals",
                      headers=h(**{"Idempotency-Key": k_trunc}), json={"strategyVersion": "V4"})
    assert bad.status_code == 409 and bad.json()["detail"]["reason"] == "library_replay_snapshot_missing"


def test_memory_ticking_clock_nested_trigger_and_workspace_replay_preserve_exact_snapshot_at():
    """Ticking clock (+1s per read): nested keyless create_workspace_proposal must not clobber outer _MUTATION."""
    from .library_test_support import TickingClock

    store = TradingRoomStore()
    clock = TickingClock("2026-06-22T10:00:00Z", step_seconds=1)
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-tick")
    wid = ws["workspace"]["id"]

    # Trigger strategy_version_selected V6 invokes nested keyless create_workspace_proposal inside @idempotent_receipt_call.
    k_trig = idem()
    trig_body = {"trigger": "strategy_version_selected", "strategyVersion": "V6"}
    trig1 = client.post(f"{WS}/{wid}/revision-proposals/triggers",
                        headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert trig1.status_code == 200 and "Idempotency-Replayed" not in trig1.headers, trig1.text
    receipt_key = next(k for k in store._idempotency_receipts if k.endswith(f"|{k_trig}"))
    stored_created_at = store._idempotency_receipts[receipt_key]["created_at"]
    assert trig1.json()["meta"]["snapshot_at"] == stored_created_at

    trig_rep = client.post(f"{WS}/{wid}/revision-proposals/triggers",
                           headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert trig_rep.status_code == 200 and trig_rep.headers["Idempotency-Replayed"] == "true"
    assert trig_rep.json() == trig1.json()
    assert trig_rep.json()["meta"]["snapshot_at"] == stored_created_at

    # Also verify PATCH /layout under the same ticking clock matches receipt created_at on first and replay.
    k_lay = idem()
    w0 = ws["workspace"]["views"][0]["widgets"][0]
    lay_body = {"operations": [{"op": "move_widget", "widgetId": w0["id"], "placement": {**w0["placement"], "x": 2}}]}
    lay1 = client.patch(f"{WS}/{wid}/layout",
                        headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay1.status_code == 200 and "Idempotency-Replayed" not in lay1.headers, lay1.text
    lay_rk = next(k for k in store._idempotency_receipts if k.endswith(f"|{k_lay}"))
    lay_created_at = store._idempotency_receipts[lay_rk]["created_at"]
    assert lay1.json()["meta"]["snapshot_at"] == lay_created_at
    lay_rep = client.patch(f"{WS}/{wid}/layout",
                           headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_rep.status_code == 200 and lay_rep.headers["Idempotency-Replayed"] == "true"
    assert lay_rep.json() == lay1.json()
    assert lay_rep.json()["meta"]["snapshot_at"] == lay_created_at


def test_memory_workspace_receipt_quota_admission_cas_and_zero_replay_charge(monkeypatch):
    """Memory parity: Workspace receipts enforce SD §1.6 byte/daily budgets, preserve CAS, and charge 0 on replay."""
    from . import library_budgets as B

    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-qbase")
    wid = ws["workspace"]["id"]

    def _usage(s):
        return {k: s[k] for k in ("dailyMutations", "dailyPayloadWrites", "retainedPayloadBytes", "tenantRetainedBytes")}

    # 1) POST /strategies/{sid}/trading-room/proposals V4 (@idempotent_receipt_call path)
    snap_before = store.library_quota_snapshot("t1", "u1", clock.iso)
    proposals_before = len(store._workspace_proposals)
    receipts_before = store.idempotency_receipt_count("t1", "u1")
    k_prop = idem()

    # Daily payload writes exhausted -> 429 & full rollback
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", snap_before["dailyPayloadWrites"])
    r_day = client.post("/bff/agora/strategies/strat-q1/trading-room/proposals",
                        headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})
    assert r_day.status_code == 429 and r_day.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert len(store._workspace_proposals) == proposals_before
    assert store.idempotency_receipt_count("t1", "u1") == receipts_before
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_before)
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)

    # 1 B remaining user byte cap -> 429 & full rollback
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", snap_before["retainedPayloadBytes"] + 1)
    r_bytes = client.post("/bff/agora/strategies/strat-q1/trading-room/proposals",
                          headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})
    assert r_bytes.status_code == 429 and r_bytes.json()["detail"]["reason"] == "library_quota_reached"
    assert len(store._workspace_proposals) == proposals_before
    assert store.idempotency_receipt_count("t1", "u1") == receipts_before
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_before)

    # Tenant aggregate cap -> 429 & full rollback
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", snap_before["tenantRetainedBytes"] + 10)
    r_ten = client.post("/bff/agora/strategies/strat-q1/trading-room/proposals",
                        headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})
    assert r_ten.status_code == 429 and "tenant aggregate" in r_ten.json()["detail"]["message"]
    assert len(store._workspace_proposals) == proposals_before
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_before)
    monkeypatch.setattr(B, "LIBRARY_TENANT_AGGREGATE_CAP_BYTES", 64 * 1024 ** 3)

    # Same key succeeds once caps allow -> +1 dailyMutations, +1 dailyPayloadWrites; replay at 0 quota -> 201 & 0 charge
    p_ok = client.post("/bff/agora/strategies/strat-q1/trading-room/proposals",
                       headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})
    assert p_ok.status_code == 201 and "Idempotency-Replayed" not in p_ok.headers
    snap_after_p = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert snap_after_p["dailyMutations"] == snap_before["dailyMutations"] + 1
    assert snap_after_p["dailyPayloadWrites"] == snap_before["dailyPayloadWrites"] + 1
    assert snap_after_p["retainedPayloadBytes"] > snap_before["retainedPayloadBytes"]
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", snap_after_p["dailyPayloadWrites"])
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", snap_after_p["retainedPayloadBytes"])
    p_rep = client.post("/bff/agora/strategies/strat-q1/trading-room/proposals",
                        headers=h(**{"Idempotency-Key": k_prop}), json={"strategyVersion": "V4"})
    assert p_rep.status_code == 201 and p_rep.headers["Idempotency-Replayed"] == "true"
    assert p_rep.json() == p_ok.json()
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_after_p)

    # 2) PATCH /workspaces/{wid}/layout (commit_workspace_mutation path): CAS 412 preserved before quota refusal
    w0 = ws["workspace"]["views"][0]["widgets"][0]
    lay_body = {"operations": [{"op": "move_widget", "widgetId": w0["id"], "placement": {**w0["placement"], "x": 1}}]}
    k_lay = idem()
    stale = client.patch(f"{WS}/{wid}/layout",
                         headers=h(**{"Idempotency-Key": k_lay, "If-Match": '"tr-workspace:stale"'}), json=lay_body)
    assert stale.status_code == 412 and stale.json()["detail"]["reason"] == "workspace_etag_mismatch"
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_after_p)

    # Valid If-Match at exhausted daily payload writes -> 429 & workspace version unchanged
    ver_before = store.get_workspace_record(wid)["workspace"]["dashboardVersion"]
    lay_day = client.patch(f"{WS}/{wid}/layout",
                           headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_day.status_code == 429 and lay_day.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert store.get_workspace_record(wid)["workspace"]["dashboardVersion"] == ver_before
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_after_p)

    # Restore limits -> same key commits cleanly; replay at exhausted limits charges 0
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)
    monkeypatch.setattr(B, "LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER", 32 * 1024 * 1024)
    lay_ok = client.patch(f"{WS}/{wid}/layout",
                          headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_ok.status_code == 200 and "Idempotency-Replayed" not in lay_ok.headers
    snap_after_lay = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert snap_after_lay["dailyMutations"] == snap_after_p["dailyMutations"] + 1
    assert snap_after_lay["dailyPayloadWrites"] == snap_after_p["dailyPayloadWrites"] + 1
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", snap_after_lay["dailyPayloadWrites"])
    lay_rep = client.patch(f"{WS}/{wid}/layout",
                           headers=h(**{"Idempotency-Key": k_lay, "If-Match": ws["etag"]}), json=lay_body)
    assert lay_rep.status_code == 200 and lay_rep.headers["Idempotency-Replayed"] == "true"
    assert lay_rep.json() == lay_ok.json()
    assert _usage(store.library_quota_snapshot("t1", "u1", clock.iso)) == _usage(snap_after_lay)


def test_memory_reject_replay_reauthorizes_workspace_and_scope():
    """Memory parity: widget revision reject replay enforces 403/404 when workspace scope changes or disappears."""
    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-mem-wrej")
    wid = ws["workspace"]["id"]
    w0 = ws["workspace"]["views"][0]["widgets"][0]

    wrp = client.post(
        f"{WS}/{wid}/widgets/{w0['id']}/revision-proposals",
        headers=h(**{"Idempotency-Key": idem()}),
        json={
            "instruction": "update title",
            "proposedSpec": {**w0, "title": "mem-revised"},
            "rationale": "clearer",
            "warnings": [],
            "dataAvailability": "full",
        },
    )
    assert wrp.status_code == 201, wrp.text
    wrp_id = wrp.json()["data"]["id"]

    k_rej = idem()
    rej_body = {"reason": "skip"}
    rej_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp_id}/reject"
    rej = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert rej.status_code == 200 and "Idempotency-Replayed" not in rej.headers

    receipts_before = store.idempotency_receipt_count("t1", "u1")
    decisions_before = len(store.list_workspace_revision_decisions(wid, tenant_id="t1", user_id="u1"))

    store._workspaces[wid]["user_id"] = "u2"
    r_403 = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert r_403.status_code == 403 and r_403.json()["detail"]["reason"] == "cross_user_workspace_access_forbidden"
    assert "Idempotency-Replayed" not in r_403.headers
    assert store.idempotency_receipt_count("t1", "u1") == receipts_before
    assert len(store.list_workspace_revision_decisions(wid, tenant_id="t1", user_id="u1")) == decisions_before

    store._workspaces.pop(wid, None)
    assert client.get(f"{WS}/{wid}", headers=h()).status_code == 404
    r_404 = client.post(rej_url, headers=h(**{"Idempotency-Key": k_rej}), json=rej_body)
    assert r_404.status_code == 404 and r_404.json()["detail"]["reason"] == "workspace_not_found"
    assert "Idempotency-Replayed" not in r_404.headers
    assert store.idempotency_receipt_count("t1", "u1") == receipts_before


def test_memory_daily_mutations_cap_inline_and_dedup_receipts(monkeypatch):
    """Memory parity: dailyMutations caps inline and deduplicated receipts with rollback and 0 replay charge."""
    from . import library_budgets as B

    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-mem-mut")
    wid = ws["workspace"]["id"]
    trig_url = f"{WS}/{wid}/revision-proposals/triggers"
    inline_body = {"trigger": "repeated_trader_edits"}

    q0 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q0["dailyMutations"] == 2
    rc0 = store.idempotency_receipt_count("t1", "u1")

    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 2)
    k1 = idem()
    refused = client.post(trig_url, headers=h(**{"Idempotency-Key": k1}), json=inline_body)
    assert refused.status_code == 429 and refused.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert store.idempotency_receipt_count("t1", "u1") == rc0

    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 3)
    ok1 = client.post(trig_url, headers=h(**{"Idempotency-Key": k1}), json=inline_body)
    assert ok1.status_code == 200
    assert store.library_quota_snapshot("t1", "u1", clock.iso)["dailyMutations"] == 3
    assert store.idempotency_receipt_count("t1", "u1") == rc0 + 1

    refused2 = client.post(trig_url, headers=h(**{"Idempotency-Key": idem()}), json=inline_body)
    assert refused2.status_code == 429 and refused2.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert store.idempotency_receipt_count("t1", "u1") == rc0 + 1

    rep1 = client.post(trig_url, headers=h(**{"Idempotency-Key": k1}), json=inline_body)
    assert rep1.status_code == 200 and rep1.headers["Idempotency-Replayed"] == "true"
    assert store.library_quota_snapshot("t1", "u1", clock.iso)["dailyMutations"] == 3

    # Deduplicated >3500 B trigger response also charges dailyMutations once
    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", 200)
    assert client.post(trig_url, headers=h(**{"Idempotency-Key": idem()}),
                       json={"trigger": "strategy_version_selected", "strategyVersion": "V5"}).status_code == 200
    q_pre = store.library_quota_snapshot("t1", "u1", clock.iso)
    d1 = client.post(trig_url, headers=h(**{"Idempotency-Key": idem()}), json=inline_body)
    assert d1.status_code == 200
    q_d1 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q_d1["dailyMutations"] == q_pre["dailyMutations"] + 1
    assert q_d1["dailyPayloadWrites"] == q_pre["dailyPayloadWrites"] + 1

    k_d2 = idem()
    d2 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_d2}), json=inline_body)
    assert d2.status_code == 200
    q_d2 = store.library_quota_snapshot("t1", "u1", clock.iso)
    assert q_d2["dailyMutations"] == q_d1["dailyMutations"] + 1
    assert q_d2["dailyPayloadWrites"] == q_d1["dailyPayloadWrites"]

    monkeypatch.setattr(B, "LIBRARY_DAILY_MUTATIONS_PER_USER", q_d2["dailyMutations"])
    rc_d2 = store.idempotency_receipt_count("t1", "u1")
    d3 = client.post(trig_url, headers=h(**{"Idempotency-Key": idem()}), json=inline_body)
    assert d3.status_code == 429 and d3.json()["detail"]["reason"] == "library_daily_quota_exceeded"
    assert store.idempotency_receipt_count("t1", "u1") == rc_d2


def test_memory_legacy_cas_without_snapshot_and_missing_refs_fail_closed():
    """Memory parity: legacy CAS receipt without workspaceSnapshot and missing refs fail closed with 409."""
    from .library_models import IdempotencyContext, request_sha256

    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-mem-leg")
    wid = ws["workspace"]["id"]

    k_v2 = idem()
    lay_v2_body = layout_op(ws["workspace"], x=1)
    r_v2 = patch_layout(client, ws["workspace"], ws["etag"], key=k_v2, body=lay_v2_body)
    assert r_v2.status_code == 200
    v2_ws = r_v2.json()["data"]
    v2_etag = r_v2.headers["etag"]

    r_v3 = patch_layout(client, v2_ws, v2_etag, body=layout_op(v2_ws, x=2))
    assert r_v3.status_code == 200 and r_v3.json()["data"]["dashboardVersion"] == 3

    rsha_v2 = request_sha256(method="PATCH", path=f"{WS}/{wid}/layout", if_match=ws["etag"], body=lay_v2_body)
    store.record_idempotency_receipt(
        "t1", "u1", IdempotencyContext("update_workspace_layout", wid, k_v2, rsha_v2),
        status=200, etag=v2_etag,
        body={"workspaceId": wid, "versionId": f"trdv_{wid}_v2", "dashboardVersion": 2, "etag": v2_etag},
        ref={"workspaceId": wid}, now=clock.iso,
    )
    retry_v2 = patch_layout(client, ws["workspace"], ws["etag"], key=k_v2, body=lay_v2_body)
    assert retry_v2.status_code == 409
    assert retry_v2.json()["detail"]["reason"] == "library_replay_snapshot_missing"
    assert "Idempotency-Replayed" not in retry_v2.headers
    assert store.get_workspace_record(wid)["workspace"]["dashboardVersion"] == 3

    # Missing version ref
    k_miss_ver = idem()
    store.record_idempotency_receipt(
        "t1", "u1", IdempotencyContext("update_workspace_layout", wid, k_miss_ver, rsha_v2),
        status=200, etag=v2_etag,
        body={"workspaceId": wid, "versionId": f"trdv_{wid}_missing", "dashboardVersion": 2,
              "etag": v2_etag, "workspaceSnapshot": v2_ws},
        ref={"workspaceId": wid}, now=clock.iso,
    )
    miss_ver = patch_layout(client, ws["workspace"], ws["etag"], key=k_miss_ver, body=lay_v2_body)
    assert miss_ver.status_code == 409 and miss_ver.json()["detail"]["reason"] == "library_replay_snapshot_missing"


def test_memory_sse_revision_proposed_deferred_until_commit(monkeypatch):
    """Memory parity: trading_room.workspace.revision_proposed deferred until TX commit; 0 on 429/fault/replay."""
    from . import library_budgets as B
    from .service import _tr_buffer, _tr_scope_key

    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)
    ws = make_workspace(client, strategy="strat-mem-sse")
    wid = ws["workspace"]["id"]
    scope_key = _tr_scope_key({"tenant_id": "t1", "user_id": "u1"})
    trig_url = f"{WS}/{wid}/revision-proposals/triggers"
    trig_body = {"trigger": "strategy_version_selected", "strategyVersion": "V6"}
    k_trig = idem()

    def _new_events(seen_ids):
        return [ev for eid, ev in _tr_buffer(scope_key) if eid not in seen_ids]

    q_now = store.library_quota_snapshot("t1", "u1", clock.iso)
    seen_ref = {eid for eid, _ in _tr_buffer(scope_key)}
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", q_now["dailyPayloadWrites"])
    r_429 = client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert r_429.status_code == 429
    assert _new_events(seen_ref) == []
    monkeypatch.setattr(B, "LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER", 20)

    seen_fault = {eid for eid, _ in _tr_buffer(scope_key)}
    real_rec = store.record_idempotency_receipt

    def boom(*_a, **_k):
        raise RuntimeError("injected_mem_sse_fault")

    monkeypatch.setattr(store, "record_idempotency_receipt", boom)
    with pytest.raises(RuntimeError, match="injected_mem_sse_fault"):
        client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    monkeypatch.setattr(store, "record_idempotency_receipt", real_rec)
    assert _new_events(seen_fault) == []

    seen_ok = {eid for eid, _ in _tr_buffer(scope_key)}
    r_ok = client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert r_ok.status_code == 200
    ev_ok = _new_events(seen_ok)
    assert len(ev_ok) == 1 and ev_ok[0]["type"] == "trading_room.workspace.revision_proposed"

    seen_rep = {eid for eid, _ in _tr_buffer(scope_key)}
    r_rep = client.post(trig_url, headers=h(**{"Idempotency-Key": k_trig}), json=trig_body)
    assert r_rep.status_code == 200 and r_rep.headers["Idempotency-Replayed"] == "true"
    assert _new_events(seen_rep) == []


def test_memory_large_widget_rollback_and_widget_revision_accept_dedup_replay_and_genuine_oversize():
    """Memory parity: 60 KiB widget rollback & widget revision accept stay <= 256 KiB; genuine oversize -> 413."""
    from . import library_budgets as B
    from .library_models import json_bytes
    from .library_test_support import sample_widget

    assert B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES == 262_144
    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)
    A = "/bff/agora/library"

    def _quota():
        s = store.library_quota_snapshot("t1", "u1", clock.iso)
        return {k: s[k] for k in ("dailyMutations", "dailyPayloadWrites", "retainedPayloadBytes")}

    ws1 = make_workspace(client, strategy="strat-mem-big-rb")
    wid1 = ws1["workspace"]["id"]
    big_widget = sample_widget(ws1["workspace"])
    big_widget["purpose"] = "q" * 60_000
    a_r = client.post(
        f"{A}/assets",
        headers=h(**{"Idempotency-Key": idem()}),
        json={"assetKind": "widget", "title": "big-60k", "payload": big_widget},
    )
    assert a_r.status_code == 201, a_r.text
    pre = client.post(
        f"{A}/assets/{a_r.json()['data']['asset']['assetId']}/publish-preview",
        headers=h(),
        json={"targetVisibility": "tenant_published"},
    ).json()["data"]
    rel = client.post(
        f"{A}/assets/{a_r.json()['data']['asset']['assetId']}/releases",
        headers=h(**{"Idempotency-Key": idem(), "If-Match": a_r.headers["etag"]}),
        json={"targetVisibility": "tenant_published", "confirmationToken": pre["confirmationToken"],
              "previewDigest": pre["previewDigest"]},
    ).json()["data"]["release"]

    pv1 = client.post(
        f"{A}/installations/preview",
        headers=h(**{"Idempotency-Key": idem()}),
        json={"releaseId": rel["releaseId"], "workspaceId": wid1},
    ).json()["data"]
    ins1 = client.post(
        f"{A}/installations/apply",
        headers=h(**{"Idempotency-Key": idem(), "If-Match": ws1["etag"]}),
        json={"previewId": pv1["previewId"]},
    )
    assert ins1.status_code == 200, ins1.text
    v2_ws = ins1.json()["data"]["workspace"]
    v3 = patch_layout(client, v2_ws, ins1.headers["etag"])
    assert v3.status_code == 200 and v3.json()["data"]["dashboardVersion"] == 3
    v3_etag = v3.headers["etag"]

    q_pre_rb = _quota()
    k_rb = idem()
    rb_url = f"{WS}/{wid1}/versions/trdv_{wid1}_v2/rollback"
    rb1 = client.post(rb_url, headers=h(**{"Idempotency-Key": k_rb, "If-Match": v3_etag}), json={"reason": "undo"})
    assert rb1.status_code == 200, rb1.text
    assert _quota()["dailyMutations"] == q_pre_rb["dailyMutations"] + 1
    assert _quota()["dailyPayloadWrites"] == q_pre_rb["dailyPayloadWrites"] + 1
    q_post_rb = _quota()

    store._workspace_versions[wid1][1]["status"] = "mutated_post_rb"
    clock.iso = "2026-06-22T15:00:00Z"
    rb_rep = client.post(rb_url, headers=h(**{"Idempotency-Key": k_rb, "If-Match": v3_etag}), json={"reason": "undo"})
    assert rb_rep.status_code == 200 and rb_rep.headers.get("Idempotency-Replayed") == "true"
    assert rb_rep.json()["data"] == rb1.json()["data"]
    assert rb_rep.headers["etag"] == rb1.headers["etag"]
    assert _quota() == q_post_rb

    # Widget revision accept (apply & keep_original_add_modified_copy)
    ws2 = make_workspace(client, strategy="strat-mem-big-wrp")
    wid2 = ws2["workspace"]["id"]
    pv2 = client.post(
        f"{A}/installations/preview",
        headers=h(**{"Idempotency-Key": idem()}),
        json={"releaseId": rel["releaseId"], "workspaceId": wid2},
    ).json()["data"]
    ins2 = client.post(
        f"{A}/installations/apply",
        headers=h(**{"Idempotency-Key": idem(), "If-Match": ws2["etag"]}),
        json={"previewId": pv2["previewId"]},
    )
    assert ins2.status_code == 200, ins2.text
    inst_id = ins2.json()["data"]["installation"]["installedWidgetIds"][0]
    inst_w = next(w for v in ins2.json()["data"]["workspace"]["views"] for w in v["widgets"] if w["id"] == inst_id)

    wrp1 = client.post(
        f"{WS}/{wid2}/widgets/{inst_id}/revision-proposals",
        headers=h(**{"Idempotency-Key": idem()}),
        json={"instruction": "rename", "proposedSpec": {**inst_w, "title": "mem-big-title"},
              "rationale": "clarity", "warnings": [], "dataAvailability": "full"},
    )
    assert wrp1.status_code == 201
    wrp1_id = wrp1.json()["data"]["id"]
    q_pre_acc = _quota()
    k_acc1 = idem()
    acc1_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp1_id}/accept"
    acc1 = client.post(acc1_url, headers=h(**{"Idempotency-Key": k_acc1, "If-Match": ins2.headers["etag"]}),
                       json={"acceptanceAction": "apply"})
    assert acc1.status_code == 200, acc1.text
    assert _quota()["dailyMutations"] == q_pre_acc["dailyMutations"] + 1
    assert _quota()["dailyPayloadWrites"] == q_pre_acc["dailyPayloadWrites"] + 1
    q_post_acc = _quota()

    store._widget_revision_proposals[wrp1_id]["proposal"]["status"] = "mutated_after_accept"
    clock.iso = "2026-06-22T20:00:00Z"
    acc1_rep = client.post(acc1_url, headers=h(**{"Idempotency-Key": k_acc1, "If-Match": ins2.headers["etag"]}),
                           json={"acceptanceAction": "apply"})
    assert acc1_rep.status_code == 200 and acc1_rep.headers.get("Idempotency-Replayed") == "true"
    assert acc1_rep.json()["data"] == acc1.json()["data"]
    assert acc1_rep.headers["etag"] == acc1.headers["etag"]
    assert _quota() == q_post_acc

    cur_w = next(w for v in acc1.json()["data"]["workspace"]["views"] for w in v["widgets"] if w["id"] == inst_id)
    wrp2 = client.post(
        f"{WS}/{wid2}/widgets/{inst_id}/revision-proposals",
        headers=h(**{"Idempotency-Key": idem()}),
        json={"instruction": "copy", "proposedSpec": {**cur_w, "title": "mem-big-copy"},
              "rationale": "copy", "warnings": [], "dataAvailability": "full"},
    )
    assert wrp2.status_code == 201
    wrp2_id = wrp2.json()["data"]["id"]
    k_acc2 = idem()
    acc2_url = f"/bff/agora/trading-room/widget-revision-proposals/{wrp2_id}/accept"
    acc2_body = {"acceptanceAction": "keep_original_add_modified_copy", "copyWidgetId": "mem_big_copy"}
    acc2 = client.post(acc2_url, headers=h(**{"Idempotency-Key": k_acc2, "If-Match": acc1.headers["etag"]}),
                       json=acc2_body)
    assert acc2.status_code == 200, acc2.text
    acc2_rep = client.post(acc2_url, headers=h(**{"Idempotency-Key": k_acc2, "If-Match": acc1.headers["etag"]}),
                           json=acc2_body)
    assert acc2_rep.status_code == 200 and acc2_rep.headers.get("Idempotency-Replayed") == "true"
    assert acc2_rep.json()["data"] == acc2.json()["data"]

    # Genuine oversize rollback (> 262,144 B even after deduplication) -> 413 and state unchanged
    ws3 = make_workspace(client, strategy="strat-mem-413")
    wid3 = ws3["workspace"]["id"]
    cur_ws3 = ws3["workspace"]
    cur_etag3 = ws3["etag"]
    view3_id = cur_ws3["views"][0]["id"]
    tmpl = sample_widget(cur_ws3)
    for idx in range(5):
        w_spec = {**copy.deepcopy(tmpl), "id": f"mem_oversize_{idx}", "purpose": "x" * 55_000}
        add_r = client.post(f"{WS}/{wid3}/widgets", headers=h(**{"If-Match": cur_etag3}),
                            json={"viewId": view3_id, "widgetSpec": w_spec})
        assert add_r.status_code == 201, add_r.text
        cur_ws3 = add_r.json()["data"]
        cur_etag3 = add_r.headers["etag"]
    assert json_bytes(cur_ws3) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES
    prev_ver_id = f"trdv_{wid3}_v{cur_ws3['dashboardVersion']}"
    bump = client.patch(f"{WS}/{wid3}/layout", headers=h(**{"If-Match": cur_etag3}),
                        json=layout_op(cur_ws3, x=2))
    assert bump.status_code == 200
    before = copy.deepcopy((store._workspaces, store._workspace_versions, store._idempotency_receipts))
    over_rb = client.post(f"{WS}/{wid3}/versions/{prev_ver_id}/rollback",
                          headers=h(**{"Idempotency-Key": idem(), "If-Match": bump.headers["etag"]}),
                          json={"reason": "oversize"})
    assert over_rb.status_code == 413 and over_rb.json()["detail"]["reason"] == "idempotency_response_too_large"
    assert (store._workspaces, store._workspace_versions, store._idempotency_receipts) == before


def test_memory_legacy_rollback_recovers_provable_status_or_fails_closed():
    """Memory parity: legacy rollbackOfVersion recovers active/superseded provably or fails closed 409."""
    from .library_models import IdempotencyContext, request_sha256

    store = TradingRoomStore()
    clock = Clock("2026-06-22T10:00:00Z")
    client = make_app(store, clock)

    # 1) Legacy rollback to current v1 -> recovers "active"
    ws1 = make_workspace(client, strategy="strat-mem-leg-rb1")
    wid1 = ws1["workspace"]["id"]
    k_rb1 = idem()
    rb1_url = f"{WS}/{wid1}/versions/trdv_{wid1}_v1/rollback"
    rb1_body = {"reason": "undo v1"}
    rb1 = client.post(rb1_url, headers=h(**{"Idempotency-Key": k_rb1, "If-Match": ws1["etag"]}), json=rb1_body)
    assert rb1.status_code == 200 and rb1.json()["data"]["rollbackOfVersion"]["status"] == "active"
    rb1_data = rb1.json()["data"]
    rsha_rb1 = request_sha256(method="POST", path=rb1_url, if_match=ws1["etag"], body=rb1_body)
    store.record_idempotency_receipt(
        "t1", "u1", IdempotencyContext("rollback_workspace_version", wid1, k_rb1, rsha_rb1),
        status=200, etag=rb1.headers["etag"],
        body={"workspaceId": wid1, "versionId": rb1_data["version"]["id"], "dashboardVersion": 2,
              "etag": rb1.headers["etag"], "workspaceSnapshot": rb1_data["workspace"],
              "versionSnapshot": rb1_data["version"], "rollbackOfVersionId": f"trdv_{wid1}_v1"},
        ref={"workspaceId": wid1}, now=clock.iso,
    )
    clock.iso = "2026-06-22T15:00:00Z"
    rep1 = client.post(rb1_url, headers=h(**{"Idempotency-Key": k_rb1, "If-Match": ws1["etag"]}), json=rb1_body)
    assert rep1.status_code == 200 and rep1.headers.get("Idempotency-Replayed") == "true"
    assert rep1.json()["data"]["rollbackOfVersion"]["status"] == "active"
    assert rep1.json()["data"] == rb1_data

    # 2) Legacy rollback to older superseded v1 (v1 -> v2 -> rollback to v1) -> recovers "superseded"
    ws2 = make_workspace(client, strategy="strat-mem-leg-rb2")
    wid2 = ws2["workspace"]["id"]
    v2 = patch_layout(client, ws2["workspace"], ws2["etag"])
    assert v2.status_code == 200
    k_rb2 = idem()
    rb2_url = f"{WS}/{wid2}/versions/trdv_{wid2}_v1/rollback"
    rb2_body = {"reason": "undo to v1"}
    rb2 = client.post(rb2_url, headers=h(**{"Idempotency-Key": k_rb2, "If-Match": v2.headers["etag"]}), json=rb2_body)
    assert rb2.status_code == 200 and rb2.json()["data"]["rollbackOfVersion"]["status"] == "superseded"
    rb2_data = rb2.json()["data"]
    rsha_rb2 = request_sha256(method="POST", path=rb2_url, if_match=v2.headers["etag"], body=rb2_body)
    store.record_idempotency_receipt(
        "t1", "u1", IdempotencyContext("rollback_workspace_version", wid2, k_rb2, rsha_rb2),
        status=200, etag=rb2.headers["etag"],
        body={"workspaceId": wid2, "versionId": rb2_data["version"]["id"], "dashboardVersion": 3,
              "etag": rb2.headers["etag"], "workspaceSnapshot": rb2_data["workspace"],
              "versionSnapshot": rb2_data["version"], "rollbackOfVersionId": f"trdv_{wid2}_v1"},
        ref={"workspaceId": wid2}, now=clock.iso,
    )
    rep2 = client.post(rb2_url, headers=h(**{"Idempotency-Key": k_rb2, "If-Match": v2.headers["etag"]}), json=rb2_body)
    assert rep2.status_code == 200 and rep2.headers.get("Idempotency-Replayed") == "true"
    assert rep2.json()["data"]["rollbackOfVersion"]["status"] == "superseded"
    assert rep2.json()["data"] == rb2_data

    # 3) Legacy missing versionSnapshot after v3 -> recovers "active" for v2
    ws3 = make_workspace(client, strategy="strat-mem-leg-ver")
    wid3 = ws3["workspace"]["id"]
    k3_v2 = idem()
    lay3_v2 = layout_op(ws3["workspace"], x=1)
    r3_v2 = patch_layout(client, ws3["workspace"], ws3["etag"], key=k3_v2, body=lay3_v2)
    assert r3_v2.status_code == 200
    r3_v3 = patch_layout(client, r3_v2.json()["data"], r3_v2.headers["etag"], body=layout_op(r3_v2.json()["data"], x=2))
    assert r3_v3.status_code == 200
    assert store.get_workspace_version_record(wid3, f"trdv_{wid3}_v2", tenant_id="t1", user_id="u1")["status"] == "superseded"
    rsha3_v2 = request_sha256(method="PATCH", path=f"{WS}/{wid3}/layout", if_match=ws3["etag"], body=lay3_v2)
    store.record_idempotency_receipt(
        "t1", "u1", IdempotencyContext("update_workspace_layout", wid3, k3_v2, rsha3_v2),
        status=200, etag=r3_v2.headers["etag"],
        body={"workspaceId": wid3, "versionId": f"trdv_{wid3}_v2", "dashboardVersion": 2,
              "etag": r3_v2.headers["etag"], "workspaceSnapshot": r3_v2.json()["data"]},
        ref={"workspaceId": wid3}, now=clock.iso,
    )
    rep3_v2 = patch_layout(client, ws3["workspace"], ws3["etag"], key=k3_v2, body=lay3_v2)
    assert rep3_v2.status_code == 200 and rep3_v2.headers.get("Idempotency-Replayed") == "true"

    # 4) Tampered/unrecoverable legacy rollback -> 409 library_replay_snapshot_missing
    store._workspace_versions[wid1][0]["status"] = "corrupted"
    snap_before = copy.deepcopy(store._workspaces[wid1])
    bad_rb = client.post(rb1_url, headers=h(**{"Idempotency-Key": k_rb1, "If-Match": ws1["etag"]}), json=rb1_body)
    assert bad_rb.status_code == 409 and bad_rb.json()["detail"]["reason"] == "library_replay_snapshot_missing"
    assert store._workspaces[wid1] == snap_before
