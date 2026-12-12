"""Each meeting trigger firing and not firing (MEETING-TRIGGERS-R2-20261116). The consultation route and the
attribution owner are doubled at their function edge; the controller entry point is covered in
test_persona_cycle_controller.py and the quarter-end path in test_persona_evaluator_agent.py."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.persona import meeting_triggers as mt
from services.persona.meeting_triggers import (
    AttributionPort, MeetingTriggerConfig, MeetingTriggers, convene_quarterly_review, evolution_weekday,
)

PERSONA = {"persona_id": "persona-b", "tenant_id": "t1", "lifecycle_state": "paper_owner"}
OTHER = {"persona_id": "persona-a", "tenant_id": "t1", "lifecycle_state": "paper_owner"}


def at_weekday(weekday, base=datetime(2026, 11, 16, 3, tzinfo=timezone.utc)):  # 2026-11-16 is a Monday
    return base + timedelta(days=weekday)


class Opener:
    def __init__(self, refuse=None):
        self.calls, self.refuse = [], refuse

    def __call__(self, **kw):
        self.calls.append(kw)
        if self.refuse:
            err = RuntimeError("refused")
            err.payload = {"reason": self.refuse}
            raise err
        return {"meeting_id": f"m-{len(self.calls)}", "status": "convened"}


class Attribution(AttributionPort):
    def __init__(self, records=(), run_error=False):
        self.records, self.runs, self.run_error = list(records), [], run_error

    def request_weekly_run(self, window_end):
        self.runs.append(window_end)
        if self.run_error:
            raise RuntimeError("attribution_run_refused:503")
        return {"run_id": "run-1", "status": "queued"}

    def new_records(self, since, limit=50):
        return self.records


def triggers(opener, *, day, attribution=None, **cfg):
    return MeetingTriggers(config=MeetingTriggerConfig(**cfg), opener=opener, attribution=attribution, now=lambda: day)


def run(t, persona=PERSONA, observe=None, packet=None, snapshots=None, enrolled=("persona-a", "persona-b")):
    packet = packet or {"packet_id": "p1", "persona_cycle": {}}
    return t.run(persona, observe or {}, packet, snapshots or {}, list(enrolled))


def types(record):
    return [c["meeting_type"] for c in record["convened"]]


def test_mt1_fires_only_on_the_weekly_evolution_day():
    wd = evolution_weekday(PERSONA)
    op = Opener()
    assert "MT-1" in types(run(triggers(op, day=at_weekday(wd))))
    op2 = Opener()
    rec = run(triggers(op2, day=at_weekday((wd + 1) % 7 if wd < 6 else 0)))
    assert "MT-1" not in types(rec)
    assert {"meeting_type": "MT-1", "reason": "not_weekly_evolution_day"} in rec["not_fired"]


def test_mt1_weekday_is_configurable_per_persona():
    p = {**PERSONA, "metadata": {"meeting_evolution_weekday": 2}}
    assert evolution_weekday(p) == 2
    assert "MT-1" in types(run(triggers(Opener(), day=at_weekday(2)), persona=p))
    assert "MT-1" not in types(run(triggers(Opener(), day=at_weekday(3)), persona=p))


@pytest.mark.parametrize("observe,persona_extra,fires", [
    ({"pending_lesson_candidates": 3}, {}, False),
    ({"pending_lesson_candidates": 4}, {}, False),
    ({"pending_lesson_candidates": 5}, {}, False),
    ({"pending_lesson_candidates": 2}, {}, False),
    ({}, {"metadata": {"persona_harness": {"patches": {"x": {"status": "previewed"}}}}}, True),
    ({}, {"metadata": {"persona_harness": {"patches": {"x": {"status": "adopted"}}}}}, False),
    ({"counterfactual_window": {"window_id": "w1", "trading_days": 20}}, {}, True),
    ({"counterfactual_window": {"window_id": "w1", "trading_days": 19}}, {}, False),
])
def test_mt2_conditions(observe, persona_extra, fires):
    rec = run(triggers(Opener(), day=at_weekday(6)), persona={**PERSONA, **persona_extra}, observe=observe)
    assert ("MT-2" in types(rec)) is fires
    if not fires:
        assert any(n.get("meeting_type") == "MT-2" for n in rec["not_fired"])


def _lesson_packet(*ids, reason="human_endorsement_required", extra_results=()):
    results = [{"lesson_candidate_id": i, "status": "skipped", "reason": reason} for i in ids]
    results.extend(extra_results)
    return {"packet_id": "p1", "persona_cycle": {"lesson_governance": {"status": "completed", "results": results}}}


@pytest.mark.parametrize("ids", [
    ("lc-qh-1", "lc-qh-2", "lc-qh-3", "lc-qh-4"),
    ("lc-cc-1", "lc-cc-2", "lc-cc-3", "lc-cc-4", "lc-cc-5"),
])
def test_mt2_original_four_and_five_human_only_lesson_shapes_never_auto_open(ids):
    op1, op2 = Opener(), Opener()
    first = run(triggers(op1, day=at_weekday(6)),
                observe={"pending_lesson_candidates": len(ids)}, packet=_lesson_packet(*ids))
    second = run(triggers(op2, day=at_weekday(6) + timedelta(days=7)),
                 observe={"pending_lesson_candidates": len(ids)}, packet=_lesson_packet(*ids))
    assert not op1.calls and not op2.calls
    assert "MT-2" not in types(first) and "MT-2" not in types(second)
    expected = {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt",
                "pending_lesson_candidates": len(ids)}
    assert expected in first["not_fired"] and expected in second["not_fired"]


def test_mt2_count_only_week_rollover_and_mixed_human_plus_researchable_never_auto_open():
    # Count-only (no candidate IDs) across week rollover never auto-opens.
    op_w1, op_w2 = Opener(), Opener()
    r1 = run(triggers(op_w1, day=at_weekday(6)), observe={"pending_lesson_candidates": 4})
    r2 = run(triggers(op_w2, day=at_weekday(6) + timedelta(days=7)), observe={"pending_lesson_candidates": 4})
    assert not op_w1.calls and not op_w2.calls
    assert {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt", "pending_lesson_candidates": 4} in r1["not_fired"]
    assert {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt", "pending_lesson_candidates": 4} in r2["not_fired"]

    # Mixed backlog (3 human-only + 1 researchable) also waits for the Persona's ordinary turn, never auto-opens.
    op_mix = Opener()
    mixed_pkt = _lesson_packet(
        "lc-h1", "lc-h2", "lc-h3",
        extra_results=[{"lesson_candidate_id": "lc-r1", "status": "deferred", "reason": "insufficient_supporting_episodes"}],
    )
    r_mix = run(triggers(op_mix, day=at_weekday(6)), observe={"pending_lesson_candidates": 4}, packet=mixed_pkt)
    assert not op_mix.calls and "MT-2" not in types(r_mix)
    assert {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt", "pending_lesson_candidates": 4} in r_mix["not_fired"]


def test_mt2_retired_lesson_count_identity_helpers_removed_and_threshold_never_auto_opens():
    for retired in ("_candidate_identity", "_pending_candidates", "_legacy_lesson_keys", "MAX_LESSON_REFS"):
        assert not hasattr(mt, retired), retired
    assert not hasattr(MeetingTriggerConfig(), "lesson_candidate_threshold")
    with pytest.raises(TypeError):
        MeetingTriggerConfig(lesson_candidate_threshold=1)
    cfg = MeetingTriggerConfig.from_env({"PANTHEON_MEETING_LESSON_CANDIDATE_THRESHOLD": "1"})
    assert not hasattr(cfg, "lesson_candidate_threshold")
    op = Opener()
    rec = run(MeetingTriggers(config=cfg, opener=op, now=lambda: at_weekday(6)),
              observe={"pending_lesson_candidates": 5})
    assert not op.calls and "MT-2" not in types(rec)
    assert {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt",
            "pending_lesson_candidates": 5} in rec["not_fired"]


def test_mt2_mixed_lessons_and_independent_patch_or_window_open_only_once():
    # Lessons >= 3 plus an open harness patch: opens ONCE for the patch only; changing lesson count does not reopen.
    persona_with_patch = {**PERSONA, "metadata": {"persona_harness": {"patches": {"p-open": {"status": "previewed"}}}}}
    op = Opener()
    t = triggers(op, day=at_weekday(6))
    first = run(t, persona=persona_with_patch, observe={"pending_lesson_candidates": 4},
                packet=_lesson_packet("lc-a", "lc-b", "lc-c", "lc-d"))
    assert len(op.calls) == 1 and op.calls[0]["meeting_type"] == "MT-2"
    assert op.calls[0]["evidence_refs"] == ["harness-patch:p-open"]
    assert "lessons:" not in first["convened"][0]["trigger"]
    snaps = {"p1": {"packet_id": "p1", "tenant_id": "t1", "persona_ids": ["persona-b"],
                    "persona_cycle": {"meetings": first}}}
    op2 = Opener()
    second = run(triggers(op2, day=at_weekday(6)), persona=persona_with_patch,
                 observe={"pending_lesson_candidates": 5}, snapshots=snaps)
    assert not op2.calls and any(n.get("reason") == "already_convened" for n in second["not_fired"])

    # Lessons >= 3 plus a completed counterfactual window: opens ONCE keyed by window_id, even across weeks.
    op_w = Opener()
    win_obs = {"pending_lesson_candidates": 4, "counterfactual_window": {"window_id": "w-20", "trading_days": 20}}
    w1 = run(triggers(op_w, day=at_weekday(6)), observe=win_obs)
    assert len(op_w.calls) == 1 and w1["convened"][0]["trigger"] == "counterfactual_window:w-20"
    w_snaps = {"pw": {"packet_id": "pw", "tenant_id": "t1", "persona_ids": ["persona-b"],
                      "persona_cycle": {"meetings": w1}}}
    op_w2 = Opener()
    w2 = run(triggers(op_w2, day=at_weekday(6) + timedelta(days=7)),
             observe={**win_obs, "pending_lesson_candidates": 6}, snapshots=w_snaps)
    assert not op_w2.calls and any(n.get("reason") == "already_convened" for n in w2["not_fired"])


def test_mt3_and_weekly_outlier_run_only_for_the_first_enrolled_persona_once_per_week():
    att, op = Attribution(), Opener()
    first = run(triggers(op, day=at_weekday(1), attribution=att), persona=OTHER)
    assert "MT-3" in types(first) and first["weekly_outlier_run"]["status"] == "requested"
    assert att.runs == ["2026-11-15"]  # the Sunday closing the previous week
    second = run(triggers(Opener(), day=at_weekday(1), attribution=att), persona=PERSONA)  # not first
    assert "MT-3" not in types(second) and second["weekly_outlier_run"] is None
    # next daily cycle of the same persona in the same ISO week: nothing is opened or requested again
    packet = {"packet_id": "p0", "tenant_id": "t1", "persona_ids": ["persona-a"], "persona_cycle": {"meetings": first}}
    again = run(triggers(Opener(), day=at_weekday(2), attribution=att), persona=OTHER, snapshots={"p0": packet})
    assert "MT-3" not in types(again) and again["weekly_outlier_run"]["status"] == "already_requested"
    assert att.runs == ["2026-11-15"]
    nextweek = run(triggers(Opener(), day=at_weekday(8), attribution=att), persona=OTHER, snapshots={"p0": packet})
    assert "MT-3" in types(nextweek) and len(att.runs) == 2


def test_weekly_outlier_run_failure_and_missing_owner_are_recorded():
    rec = run(triggers(Opener(), day=at_weekday(1), attribution=Attribution(run_error=True)), persona=OTHER)
    assert rec["weekly_outlier_run"]["status"] == "not_requested" and "503" in rec["weekly_outlier_run"]["reason"]
    rec = run(triggers(Opener(), day=at_weekday(1)), persona=OTHER)
    assert rec["weekly_outlier_run"]["reason"] == "attribution_owner_unconfigured"
    rec = run(triggers(Opener(), day=at_weekday(1), attribution=Attribution(), request_weekly_outlier_run=False), persona=OTHER)
    assert rec["weekly_outlier_run"] is None


RECORDS = [
    {"record_id": "r1", "subject_kind": "persona", "subject_id": "persona-b", "direction": "underperform"},
    {"record_id": "r2", "subject_kind": "pool_member", "subject_id": "persona-b", "direction": "underperform",
     "raised_by": "member_removed_at_drawdown_limit"},
    {"record_id": "r3", "subject_kind": "trader", "subject_id": "trader-9", "direction": "outstanding"},
    {"record_id": "r4", "subject_kind": "persona", "subject_id": "persona-b", "direction": "disagreement",
     "meeting_id": "already"},
]


def test_mt4_opens_one_meeting_per_new_record_for_the_closest_persona():
    op_b = Opener()
    rec_b = run(triggers(op_b, day=at_weekday(6), attribution=Attribution(RECORDS)), persona=PERSONA)
    mt4 = [c for c in op_b.calls if c["meeting_type"] == "MT-4"]
    assert [c["attribution_record_id"] for c in mt4] == ["r1", "r2"]  # r4 already has a meeting; r3 is a trader
    op_a = Opener()
    run(triggers(op_a, day=at_weekday(6), attribution=Attribution(RECORDS)), persona=OTHER)
    assert [c["attribution_record_id"] for c in op_a.calls if c["meeting_type"] == "MT-4"] == ["r3"]
    assert types(rec_b).count("MT-4") == 2


def test_mt4_not_fired_without_records_or_owner():
    rec = run(triggers(Opener(), day=at_weekday(6), attribution=Attribution([])))
    assert {"meeting_type": "MT-4", "reason": "no_new_attribution_record"} in rec["not_fired"]
    rec = run(triggers(Opener(), day=at_weekday(6)))
    assert {"meeting_type": "MT-4", "reason": "attribution_owner_unconfigured"} in rec["not_fired"]


def test_mt4_repeat_cycle_does_not_reconvene_the_same_record():
    first = run(triggers(Opener(), day=at_weekday(6), attribution=Attribution(RECORDS[:1])))
    packet = {"packet_id": "p0", "tenant_id": "t1", "persona_ids": ["persona-b"], "persona_cycle": {"meetings": first}}
    op = Opener()
    run(triggers(op, day=at_weekday(6), attribution=Attribution(RECORDS[:1])), snapshots={"p0": packet})
    assert not [c for c in op.calls if c["meeting_type"] == "MT-4"]


def proposal_packet(params, kind="consult_request"):
    return {"packet_id": "p1", "persona_cycle": {
        "output": {"proposals": [{"kind": kind, "reason": "I want a review", "parameters": params}]},
        "decisions": [{"kind": kind, "status": "requires_owner_gate"}]}}


def test_consult_request_for_a_deliberative_type_opens_it_within_budget():
    op, packet = Opener(), proposal_packet({"meeting_type": "optimisation_review", "topic": "why do exits lag"})
    rec = run(triggers(op, day=at_weekday(6)), packet=packet)
    assert op.calls[0]["meeting_type"] == "MT-2" and op.calls[0]["topic"] == "why do exits lag"
    assert rec["requests"][0]["status"] == "meeting_opened"
    assert packet["persona_cycle"]["decisions"][0]["status"] == "meeting_opened"


def test_consult_request_forwards_question_and_only_permitted_public_refs():
    pub = {"item_id": "facts:strategy_pool:p@6"}
    priv = {"item_id": "lessons:own:1", "memory_layer": "persona_private"}
    packet = proposal_packet({"meeting_type": "optimisation_review", "question": "  Should exits\n change? ",
                              "topic": "ignored"})
    cyc = packet["persona_cycle"]
    cyc["case_files"] = {"c1": {"groups": {"facts": {"items": [pub, {"item_id": "facts:registry_entry:a"}]},
                                           "lessons": {"items": [priv]}}}}
    cyc["output"]["proposals"][0].update(
        case_file_item_ids=["facts:strategy_pool:p@6", "lessons:own:1", "facts:stranger"],
        evidence_refs=["facts:registry_entry:a", "facts:strategy_pool:p@6"])
    op = Opener()
    run(triggers(op, day=at_weekday(6)), packet=packet)
    call = op.calls[0]
    assert call["topic"] == "Should exits change?"
    assert call["evidence_refs"] == ["facts:strategy_pool:p@6", "facts:registry_entry:a"]


def test_consult_request_without_refs_sends_no_evidence_key():
    op = Opener()
    run(triggers(op, day=at_weekday(6)), packet=proposal_packet({"meeting_type": "optimisation_review"}))
    assert "evidence_refs" not in op.calls[0]


def test_consult_request_refusal_reason_is_recorded_in_the_packet():
    packet = proposal_packet({"meeting_type": "MT-5"})
    rec = run(triggers(Opener(refuse="meeting_budget_exhausted"), day=at_weekday(6)), packet=packet)
    assert rec["requests"][0] == {"proposal_index": 0, "meeting_type": "MT-5", "status": "meeting_refused",
                                  "reason": "meeting_budget_exhausted"}
    assert packet["persona_cycle"]["decisions"][0]["reason"] == "meeting_budget_exhausted"


def test_consult_request_over_the_weekly_budget_is_refused_without_calling_the_route():
    prior = {"packet_id": "p0", "tenant_id": "t1", "persona_ids": ["persona-b"], "persona_cycle": {"meetings": {
        "convened": [{"iso_week": "2026-W47", "idempotency_key": f"k{i}"} for i in range(3)]}}}
    op, packet = Opener(), proposal_packet({"meeting_type": "MT-1"})
    rec = run(triggers(op, day=at_weekday(6)), packet=packet, snapshots={"p0": prior})
    assert op.calls == []
    assert rec["requests"][0]["reason"] == "weekly_meeting_budget_spent"


def test_gate_panel_consult_request_and_other_kinds_are_left_alone():
    packet = proposal_packet({"patch_id": "p-1"})
    rec = run(triggers(Opener(), day=at_weekday(6)), packet=packet)
    assert rec["requests"] == [] and packet["persona_cycle"]["decisions"][0]["status"] == "requires_owner_gate"
    assert "unknown_type" not in str(run(triggers(Opener(), day=at_weekday(6)),
                                         packet=proposal_packet({"meeting_type": "unknown_type"}))["requests"])


def test_cycle_and_day_budgets_cap_meetings_and_record_why():
    wd = evolution_weekday(PERSONA)
    rec = run(triggers(Opener(), day=at_weekday(wd), max_meetings_per_cycle=1,
                       attribution=Attribution(RECORDS[:1])),
              observe={"counterfactual_window": {"window_id": "w-cap", "trading_days": 20}})
    assert len(rec["convened"]) == 1
    assert {r["reason"] for r in rec["refused"]} == {"cycle_meeting_budget_spent"}
    rec = run(triggers(Opener(), day=at_weekday(wd), max_meetings_per_day=0))
    assert rec["convened"] == [] and rec["refused"] and {r["reason"] for r in rec["refused"]} == {"daily_meeting_budget_spent"}


def test_disabled_triggers_open_nothing_and_never_raise():
    op = Opener()
    rec = run(triggers(op, day=at_weekday(6), enabled=False))
    assert op.calls == [] and rec["not_fired"] == [{"reason": "meeting_triggers_disabled"}]
    assert "error" in run(MeetingTriggers(now=lambda: 1), packet={"packet_id": "x"})  # broken clock: recorded, not raised


def test_config_from_env_overrides_design_defaults():
    cfg = MeetingTriggerConfig.from_env({
        "PANTHEON_MEETING_LESSON_CANDIDATE_THRESHOLD": "1",
        "PANTHEON_MEETING_COUNTERFACTUAL_WINDOW_DAYS": "15",
        "PANTHEON_MEETING_MAX_MEETINGS_PER_PERSONA_PER_WEEK": "5",
        "PANTHEON_MEETING_ENABLED": "false",
        "PANTHEON_MEETING_QUARTER_END_DAYS": "x",
    })
    assert not hasattr(cfg, "lesson_candidate_threshold")
    assert cfg.counterfactual_window_days == 15
    assert cfg.max_meetings_per_persona_per_week == 5
    assert cfg.enabled is False and cfg.quarter_end_days == 3
    assert MeetingTriggerConfig().counterfactual_window_days == 20


def test_mt6_quarterly_review_states():
    def reader(state, synthesis=None):
        return lambda mid: {"status": state, "synthesis": synthesis}
    kw = dict(tenant="t1", quarter="2026-Q3", chair_persona_id="persona-a")
    ready = convene_quarterly_review(opener=Opener(), reader=reader("closed", {"outcome": "ok"}), **kw)
    assert ready["status"] == "ready" and ready["evidence_ref"] == "consultation://meetings/m-1"
    assert convene_quarterly_review(opener=Opener(), reader=reader("convened"), **kw)["status"] == "pending"
    refused = convene_quarterly_review(opener=Opener(refuse="meeting_budget_exhausted"), reader=reader("x"), **kw)
    assert refused == {"status": "refused", "quarter": "2026-Q3", "reason": "meeting_budget_exhausted"}
    op = Opener()
    convene_quarterly_review(opener=op, reader=reader("convened"), **kw)
    assert op.calls[0]["meeting_type"] == "MT-6" and op.calls[0]["idempotency_key"]


def test_quarter_review_due_window():
    cfg = MeetingTriggerConfig()
    from datetime import date
    assert mt.quarter_review_due(date(2026, 9, 29), cfg) and mt.quarter_review_due(date(2026, 10, 2), cfg)
    assert not mt.quarter_review_due(date(2026, 11, 16), cfg)


def test_integration_against_the_merged_consultation_meeting_routes(tmp_path, monkeypatch):
    """Real provider (services.consultation.main app + real client class); only the HTTP wire is a TestClient."""
    from fastapi.testclient import TestClient
    from services.consultation import main as cm
    from services.consultation.client import ConsultationClientError, ConsultationServiceClient
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore
    for k, v in {"CONSULTATION_AUTH_REQUIRED": "true", "CONSULTATION_SERVICE_TOKEN": "tok", "PANTHEON_TENANT_ID": "t1",
                 "PANTHEON_MEMORY_STORE": str(tmp_path / "i.json"), "PANTHEON_PERSONA_MEMORY_STORE": str(tmp_path / "p.json"),
                 "PANTHEON_MEMORY_DATA_DIR": str(tmp_path / "m")}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cm, "store", ConsultationStore(str(tmp_path / "d")))
    monkeypatch.setattr(cm, "workflow_state", WorkflowStateStore(tmp_path / "wf.sqlite3"))
    monkeypatch.setattr(cm, "meeting_provider", None)
    monkeypatch.setattr(cm, "auto_run_meetings", False)
    web = TestClient(cm.app)

    def wire(self, method, path, payload=None, *, tenant_id=None, service_actor=None, extra_headers=None, **_):
        headers = {"Authorization": "Bearer tok", "X-Pantheon-Tenant-Id": tenant_id or "t1",
                   "X-Pantheon-Service-Actor": service_actor or "x", **(extra_headers or {})}
        r = web.request(method, path, json=payload, headers=headers)
        if r.status_code >= 400:
            raise ConsultationClientError(r.json().get("detail", "err"), status_code=r.status_code, payload=r.json())
        return r.json()
    monkeypatch.setattr(ConsultationServiceClient, "_request_json", wire)

    wd = evolution_weekday(PERSONA)
    rec = run(MeetingTriggers(opener=mt.default_opener(PERSONA), now=lambda: at_weekday(wd)))
    assert rec["convened"], rec  # MT-1 convened through the real route
    first = rec["convened"][0]
    assert first["meeting_type"] == "MT-1" and str(first["meeting_id"]).startswith("mtg-")
    # a replayed cycle (no local snapshot) sends the same key and payload: the provider answers with the same meeting
    replay = run(MeetingTriggers(opener=mt.default_opener(PERSONA), now=lambda: at_weekday(wd)))
    assert replay["convened"][0]["meeting_id"] == first["meeting_id"]


def _regime_obs(
    session: str,
    *,
    macro: str = "expansion",
    vol_state: str = "low",
    trend_state: str = "up",
    state: str = "active",
    model_status: str = "approved",
):
    vol_cls = "low_volatility" if vol_state == "low" else "high_volatility"
    trend_cls = "trending_up" if trend_state == "up" else "trending_down"
    ms = {
        "market_state_id": f"TW:{session}:set-1:r1",
        "market": "TW",
        "session": session,
        "model_set_version": "set-1",
        "model_status": model_status,
        "revision": 1,
        "state": "proposed" if state == "proposed" else "current",
        "axes": {
            "volatility": {"short": {"available": True, "state": vol_state, "horizon": "short"}},
            "trend": {"medium": {"available": True, "state": trend_state, "horizon": "medium"}},
            "macro": {"available": True, "state": macro, "horizon": "monthly", "as_of_session": session[:7]},
        },
    }
    records = {
        "momentum": {
            "regime_id": f"regime:TW:momentum:{session}:set1:r1",
            "strategy_id": "momentum",
            "state": state,
            "model_status": model_status,
            "regime_class": vol_cls,
            "confidence": 0.85,
            "feature_snapshot": {
                "profile": {"primary_axis": "volatility", "horizon": "short"},
                "axes": {
                    "volatility": {"available": True, "state": vol_state, "horizon": "short"},
                    "macro": {"available": True, "state": macro, "as_of_session": session[:7]},
                },
                "macro_environment": macro,
            },
        },
        "carry": {
            "regime_id": f"regime:TW:carry:{session}:set1:r1",
            "strategy_id": "carry",
            "state": state,
            "model_status": model_status,
            "regime_class": trend_cls,
            "confidence": 0.82,
            "feature_snapshot": {
                "profile": {"primary_axis": "trend", "horizon": "medium"},
                "axes": {
                    "trend": {"available": True, "state": trend_state, "horizon": "medium"},
                    "macro": {"available": True, "state": macro, "as_of_session": session[:7]},
                },
                "macro_environment": macro,
            },
        },
    }
    return {
        "regime": {
            "status": "observed",
            "reason": None,
            "session": session,
            "regime_state_ref": f"regime-state://{records['momentum']['regime_id']}",
            "regime_tag": vol_cls,
            "records": records,
            "macro": {"state": macro, "session": session, "as_of": session[:7]},
            "market_state": ms,
        },
        "pool_exposures": {
            "persona-a": {
                "persona_id": "persona-a",
                "pool_version": 2,
                "strategy_families": ["momentum"],
                "underlyings": ["2330"],
                "members": [{"artifact_ref": "art-mom-1", "stage": "active", "risk_weight": 0.6}],
                "gross_exposure": 0.6,
                "net_exposure": 0.6,
            },
            "persona-b": {
                "persona_id": "persona-b",
                "pool_version": 3,
                "strategy_families": ["carry"],
                "underlyings": ["2882"],
                "members": [{"artifact_ref": "art-carry-1", "stage": "active", "risk_weight": 0.45}],
                "gross_exposure": 0.45,
                "net_exposure": 0.45,
            },
        },
    }


def _snapshot(packet_id: str, persona_id: str, obs: dict, meetings: dict | None = None):
    return {
        "packet_id": packet_id,
        "tenant_id": "t1",
        "persona_ids": [persona_id],
        "persona_cycle": {
            "regime": obs.get("regime"),
            "observe_bundle": obs,
            "meetings": meetings or {"convened": [], "refused": [], "not_fired": [], "requests": []},
        },
    }


def test_mt5_convenes_once_on_macro_or_enrolled_pool_primary_axis_transition_and_repeats_do_not_reconvene():
    op = Opener()
    trig = triggers(op, day=at_weekday(6))
    obs_s1 = _regime_obs("2026-11-12", macro="expansion", vol_state="low", trend_state="up")
    # First session: no prior session -> no transition
    rec_s1 = run(trig, observe=obs_s1)
    assert "MT-5" not in types(rec_s1)
    assert {"meeting_type": "MT-5", "reason": "no_regime_transition"} in rec_s1["not_fired"]

    # Second session: macro transitions expansion -> slowdown
    obs_s2 = _regime_obs("2026-11-13", macro="slowdown", vol_state="low", trend_state="up")
    snaps = {"p1": _snapshot("p1", "persona-b", obs_s1, rec_s1)}
    rec_s2 = run(trig, observe=obs_s2, snapshots=snaps)
    assert "MT-5" in types(rec_s2)
    mt5_call_1 = next(c for c in op.calls if c["meeting_type"] == "MT-5")
    assert "macro:expansion->slowdown" in mt5_call_1["topic"] or mt5_call_1["metadata"]["regime_transitions"][0]["axis"] == "macro"
    assert mt5_call_1["metadata"]["chair_persona_id"] == "persona-a"

    # Repeated read of the same transition on the same trigger instance -> already_convened
    rec_repeat_instance = run(trig, observe=obs_s2, snapshots=snaps)
    assert "MT-5" not in types(rec_repeat_instance)
    assert any(n.get("meeting_type") == "MT-5" and n.get("reason") == "already_convened" for n in rec_repeat_instance["not_fired"])
    assert len([c for c in op.calls if c["meeting_type"] == "MT-5"]) == 1

    # Repeated read by the second enrolled persona in the same session with snapshot recorded -> already_convened
    snaps["p2"] = _snapshot("p2", "persona-b", obs_s2, rec_s2)
    op_other = Opener()
    rec_other = run(triggers(op_other, day=at_weekday(6)), persona=OTHER, observe=obs_s2, snapshots=snaps)
    assert "MT-5" not in types(rec_other)
    assert any(n.get("meeting_type") == "MT-5" and n.get("reason") == "already_convened" for n in rec_other["not_fired"])
    assert not [c for c in op_other.calls if c["meeting_type"] == "MT-5"]

    # Third session with unchanged macro=slowdown -> no_regime_transition
    obs_s3 = _regime_obs("2026-11-16", macro="slowdown", vol_state="low", trend_state="up")
    rec_s3 = run(triggers(op_other, day=at_weekday(6)), observe=obs_s3, snapshots=snaps)
    assert "MT-5" not in types(rec_s3)
    assert {"meeting_type": "MT-5", "reason": "no_regime_transition"} in rec_s3["not_fired"]
    snaps["p3"] = _snapshot("p3", "persona-b", obs_s3, rec_s3)

    # Fourth session: enrolled pool primary axis transitions (carry trend: up -> down)
    obs_s4 = _regime_obs("2026-11-17", macro="slowdown", vol_state="low", trend_state="down")
    op_s4 = Opener()
    rec_s4 = run(triggers(op_s4, day=at_weekday(6)), observe=obs_s4, snapshots=snaps)
    assert "MT-5" in types(rec_s4)
    mt5_call_2 = next(c for c in op_s4.calls if c["meeting_type"] == "MT-5")
    trans = mt5_call_2["metadata"]["regime_transitions"]
    assert len(trans) == 1 and trans[0]["axis"] == "trend" and trans[0]["strategy_id"] == "carry"
    assert trans[0]["from_state"] == "up" and trans[0]["to_state"] == "down"
    # Chair rotates to the next enrolled trading persona on the second MT-5
    assert mt5_call_2["metadata"]["chair_persona_id"] == "persona-b"


def test_mt5_never_convenes_from_missing_or_proposed_regime_record():
    op = Opener()
    # 1. Missing regime observation
    rec_missing = run(triggers(op, day=at_weekday(6)), observe={})
    assert "MT-5" not in types(rec_missing)
    assert {"meeting_type": "MT-5", "reason": "no_governed_regime_record"} in rec_missing["not_fired"]

    # 2. Unavailable regime (no active record) even when macro state changed from an earlier governed session
    obs_s1 = _regime_obs("2026-11-12", macro="expansion", vol_state="low")
    snaps = {"p1": _snapshot("p1", "persona-b", obs_s1)}
    obs_no_rec = {
        "regime": {
            "status": "unavailable",
            "reason": "no_active_record_for_pool_strategies",
            "session": "2026-11-13",
            "records": {},
            "macro": {"state": "slowdown", "session": "2026-11-13"},
        }
    }
    rec_no_rec = run(triggers(op, day=at_weekday(6)), observe=obs_no_rec, snapshots=snaps)
    assert "MT-5" not in types(rec_no_rec)
    assert {"meeting_type": "MT-5", "reason": "no_governed_regime_record"} in rec_no_rec["not_fired"]

    # 3. Proposed record only (candidate model) even when primary axis and macro changed
    obs_proposed = _regime_obs("2026-11-13", macro="slowdown", vol_state="high", state="proposed", model_status="candidate")
    rec_prop = run(triggers(op, day=at_weekday(6)), observe=obs_proposed, snapshots=snaps)
    assert "MT-5" not in types(rec_prop)
    assert {"meeting_type": "MT-5", "reason": "proposed_regime_record_only"} in rec_prop["not_fired"]

    # 4. Prior record was proposed and current record is active with a different state -> never transitions from proposed
    snaps_prop = {"p0": _snapshot("p0", "persona-b", obs_proposed)}
    obs_active = _regime_obs("2026-11-14", macro="expansion", vol_state="low", state="active")
    rec_from_prop = run(triggers(op, day=at_weekday(6)), observe=obs_active, snapshots=snaps_prop)
    assert "MT-5" not in types(rec_from_prop)
    assert {"meeting_type": "MT-5", "reason": "no_regime_transition"} in rec_from_prop["not_fired"]
    assert not [c for c in op.calls if c["meeting_type"] == "MT-5"]


def test_mt5_case_file_and_consultation_execution_writes_participant_interpretations_and_preserves_minority_view(
    tmp_path, monkeypatch
):
    """End-to-end MT-5: case file carries regime records, market-state measurement, and each pool's exposure;
    each participant's interpretation is written to its own memory and the minority view is kept in the minutes."""
    import json
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from services.consultation import main as cm
    from services.consultation.client import ConsultationClientError, ConsultationServiceClient
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    inst_path = tmp_path / "inst_memory.json"
    persona_path = tmp_path / "persona_memory.json"
    for k, v in {
        "CONSULTATION_AUTH_REQUIRED": "true",
        "CONSULTATION_SERVICE_TOKEN": "tok",
        "PANTHEON_TENANT_ID": "t1",
        "PANTHEON_MEMORY_STORE": str(inst_path),
        "PANTHEON_PERSONA_MEMORY_STORE": str(persona_path),
        "PANTHEON_MEMORY_DATA_DIR": str(tmp_path / "m"),
    }.items():
        monkeypatch.setenv(k, v)

    c_store = ConsultationStore(str(tmp_path / "d"))
    monkeypatch.setattr(cm, "store", c_store)
    monkeypatch.setattr(cm, "workflow_state", WorkflowStateStore(tmp_path / "wf.sqlite3"))

    class _RegimeMeetingProvider:
        def ensure_agents(self, *, tenant_id, persona_ids):
            return None

        def obtain(self, *, tenant_id, request, participant_scope):
            cf_items = [i["item_id"] for i in request["case_file"]["groups"]["facts"]["items"]]
            pid = request["participant"]["persona_id"]
            round_id = request["meeting"]["round"]
            if round_id == "synthesis":
                return SimpleNamespace(
                    summary="Chair synthesis: adopt defensive volatility posture while preserving carry minority view.",
                    recommendation="approve_with_conditions",
                    confidence=0.81,
                    evidence=[{"id": cf_items[0], "evidence_type": "regime_record"}],
                    event_content={
                        "synthesis": {
                            "summary": "Adopt defensive volatility posture; carry pool dissent recorded.",
                            "outcome": "completed_no_proposal",
                            "proposals": [],
                        }
                    },
                )
            stances = {
                "persona-a": "INTERP-PERSONA-A: volatility transition to high requires trimming momentum beta.",
                "persona-b": "INTERP-PERSONA-B: carry spread remains resilient; spike is short-lived.",
                "persona-risk-officer": "INTERP-RISK-OFFICER: macro slowdown plus high volatility warrants tight gross limit.",
            }
            disputed = (
                ["MINORITY-VIEW-PERSONA-B: objects to broad de-risking because carry drawdown is contained."]
                if round_id == 2 and pid == "persona-b"
                else []
            )
            return SimpleNamespace(
                summary=stances[pid],
                recommendation="approve_with_conditions",
                confidence=0.85 if pid != "persona-b" else 0.65,
                evidence=[{"id": cid, "evidence_type": "meeting_fact"} for cid in cf_items],
                event_content={
                    "stance": stances[pid],
                    "confidence": 0.85 if pid != "persona-b" else 0.65,
                    "citations": cf_items,
                    "accepted": ["baseline_case_facts"],
                    "disputed": disputed,
                    "changed": False,
                    "proposals": [],
                },
            )

    monkeypatch.setattr(cm, "meeting_provider", _RegimeMeetingProvider())
    monkeypatch.setattr(cm, "auto_run_meetings", True)
    web = TestClient(cm.app)

    def wire(self, method, path, payload=None, *, tenant_id=None, service_actor=None, extra_headers=None, **_):
        headers = {
            "Authorization": "Bearer tok",
            "X-Pantheon-Tenant-Id": tenant_id or "t1",
            "X-Pantheon-Service-Actor": service_actor or "x",
            **(extra_headers or {}),
        }
        r = web.request(method, path, json=payload, headers=headers)
        if r.status_code >= 400:
            raise ConsultationClientError(r.json().get("detail", "err"), status_code=r.status_code, payload=r.json())
        return r.json()

    monkeypatch.setattr(ConsultationServiceClient, "_request_json", wire)

    obs_s1 = _regime_obs("2026-11-12", macro="expansion", vol_state="low", trend_state="up")
    obs_s2 = _regime_obs("2026-11-13", macro="slowdown", vol_state="high", trend_state="up")
    snaps = {"p1": _snapshot("p1", "persona-b", obs_s1)}

    rec = run(
        MeetingTriggers(opener=mt.default_opener(PERSONA), now=lambda: at_weekday(6)),
        persona=PERSONA,
        observe=obs_s2,
        snapshots=snaps,
        enrolled=("persona-a", "persona-b"),
    )
    mt5_entries = [c for c in rec["convened"] if c["meeting_type"] == "MT-5"]
    assert len(mt5_entries) == 1
    meeting_id = mt5_entries[0]["meeting_id"]
    assert mt5_entries[0]["status"] == "closed"

    detail = c_store.get_meeting(meeting_id)
    assert detail is not None and detail["status"] == "closed"
    fact_items = detail["case_file"]["groups"]["facts"]["items"]
    by_kind: dict[str, list[dict]] = {}
    for item in fact_items:
        by_kind.setdefault(item["kind"], []).append(item)

    # Case file carries the governed regime records, the market-state measurement, and each pool's exposure
    assert {i["subject_fields"]["strategy_id"] for i in by_kind["regime_record"]} == {"momentum", "carry"}
    assert len(by_kind["market_state"]) == 1
    assert by_kind["market_state"][0]["market_state"]["session"] == "2026-11-13"
    assert by_kind["market_state"][0]["market_state"]["axes"]["macro"]["state"] == "slowdown"
    assert {i["subject_fields"]["persona_id"] for i in by_kind["pool_exposure"]} == {"persona-a", "persona-b"}
    exp_by_persona = {i["subject_fields"]["persona_id"]: i["pool_exposure"] for i in by_kind["pool_exposure"]}
    assert exp_by_persona["persona-a"]["gross_exposure"] == 0.6
    assert exp_by_persona["persona-b"]["gross_exposure"] == 0.45

    # Each participant's interpretation goes to its own private memory
    persona_memories = json.loads(persona_path.read_text(encoding="utf-8"))
    by_persona_mem = {m["persona_id"]: m for m in persona_memories}
    assert set(by_persona_mem) == {"persona-a", "persona-b", "persona-risk-officer"}
    assert "INTERP-PERSONA-A" in by_persona_mem["persona-a"]["content"]["summary"]
    assert "INTERP-PERSONA-B" not in by_persona_mem["persona-a"]["content"]["summary"]
    assert "INTERP-PERSONA-B" in by_persona_mem["persona-b"]["content"]["summary"]
    assert "INTERP-PERSONA-A" not in by_persona_mem["persona-b"]["content"]["summary"]
    assert "INTERP-RISK-OFFICER" in by_persona_mem["persona-risk-officer"]["content"]["summary"]
    for m in persona_memories:
        assert m["memory_type"] == "consultation_outcome"

    # Minority view is kept in the minutes (dissent memo + institutional minutes record)
    dissent_id = detail["minutes"]["dissent_memo_id"]
    assert dissent_id
    dissent_memo = c_store.get_memo(dissent_id)
    assert dissent_memo is not None and dissent_memo.memo_type.value == "dissent"
    assert "MINORITY-VIEW-PERSONA-B" in dissent_memo.summary
    inst_memories = json.loads(inst_path.read_text(encoding="utf-8"))
    assert len(inst_memories) == 1
    assert dissent_id in inst_memories[0]["content"]["body"]



def test_mt2_zero_pending_reports_no_condition_and_positive_pending_delegates_to_prompt():
    op = Opener()
    t = triggers(op, day=at_weekday(6))
    first = run(t, observe={"pending_lesson_candidates": 3})
    second = run(t, observe={"pending_lesson_candidates": 0})
    assert not op.calls
    assert {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt", "pending_lesson_candidates": 3} in first["not_fired"]
    assert {"meeting_type": "MT-2", "reason": "no_optimisation_condition", "pending_lesson_candidates": 0} in second["not_fired"]


def test_mt2_names_unavailable_pending_count():
    rec = run(triggers(Opener(), day=at_weekday(6)), observe={"pending_lesson_candidates": None})
    assert {"meeting_type": "MT-2", "reason": "pending_lesson_count_unavailable"} in rec["not_fired"]


# --- CONSULT-DEAD-LETTER-RECOVERY-AFTER-FIX-20261120: a meeting that was never held does not block the next trigger
def _mt2_snapshot(first):
    return {"p0": {"packet_id": "p0", "tenant_id": "t1", "persona_ids": ["persona-b"],
                   "persona_cycle": {"meetings": first}}}


def _reader(states):
    seen = []
    def read(meeting_id):
        seen.append(meeting_id)
        return {"meeting_id": meeting_id, "execution_state": states.get(meeting_id)}
    read.seen = seen
    return read


def _mt2_run(opener, reader, snapshots):
    t = MeetingTriggers(config=MeetingTriggerConfig(), opener=opener, reader=reader, now=lambda: at_weekday(6))
    return run(t, observe={"counterfactual_window": {"window_id": "w-dl", "trading_days": 20}}, snapshots=snapshots)


def test_meeting_dead_lettered_with_exhausted_budget_is_not_already_convened():
    first = _mt2_run(Opener(), _reader({}), {})
    entry = [c for c in first["convened"] if c["meeting_type"] == "MT-2"][0]
    snaps = _mt2_snapshot(first)
    exhausted = {entry["meeting_id"]: {"status": "dead_letter", "recovery_exhausted": True}}
    op = Opener()
    record = _mt2_run(op, _reader(exhausted), snaps)
    mt2 = [c for c in record["convened"] if c["meeting_type"] == "MT-2"]
    assert len(mt2) == 1 and mt2[0]["idempotency_key"] == entry["idempotency_key"] + ":retry-1"
    assert op.calls[0]["idempotency_key"] == mt2[0]["idempotency_key"]
    assert record["not_held"] == [{"meeting_type": "MT-2", "trigger": entry["trigger"],
                                   "idempotency_key": entry["idempotency_key"], "meeting_id": entry["meeting_id"],
                                   "reason": "execution_failed_recovery_exhausted"}]


def test_meeting_still_running_or_dead_lettered_for_other_reasons_stays_convened():
    first = _mt2_run(Opener(), _reader({}), {})
    snaps = _mt2_snapshot(first)
    mid = [c for c in first["convened"] if c["meeting_type"] == "MT-2"][0]["meeting_id"]
    for state in (None, {"status": "pending"}, {"status": "dead_letter", "recovery_exhausted": False},
                  {"status": "completed"}):
        op = Opener()
        record = _mt2_run(op, _reader({mid: state}), snaps)
        assert not [c for c in record["convened"] if c["meeting_type"] == "MT-2"]
        assert {"meeting_type": "MT-2", "reason": "already_convened"}.items() <= [
            n for n in record["not_fired"] if n.get("meeting_type") == "MT-2"][0].items()
        assert "not_held" not in record

    def boom(_):
        raise RuntimeError("consultation down")
    assert not [c for c in _mt2_run(Opener(), boom, snaps)["convened"] if c["meeting_type"] == "MT-2"]


def test_replacement_meetings_are_bounded():
    snaps = {}
    states = {}
    for n in range(mt.MAX_MEETING_REPLACEMENTS + 1):
        record = _mt2_run(Opener(), _reader(states), snaps)
        entry = [c for c in record["convened"] if c["meeting_type"] == "MT-2"][0]
        states[entry["meeting_id"] + ""] = {"status": "dead_letter", "recovery_exhausted": True}
        snaps[f"p{n}"] = {"packet_id": f"p{n}", "tenant_id": "t1", "persona_ids": ["persona-b"],
                          "persona_cycle": {"meetings": record}}
    # the Opener reuses m-1 across instances, so key the states by id above; the chain ends at the cap
    last = _mt2_run(Opener(), _reader({"m-1": {"status": "dead_letter", "recovery_exhausted": True}}), snaps)
    assert not [c for c in last["convened"] if c["meeting_type"] == "MT-2"]
    assert [n for n in last["not_fired"] if n.get("meeting_type") == "MT-2"][0]["reason"] == "replacement_budget_spent"


def test_not_held_meeting_does_not_spend_the_weekly_budget():
    first = _mt2_run(Opener(), _reader({}), {})
    entry = [c for c in first["convened"] if c["meeting_type"] == "MT-2"][0]
    snaps = _mt2_snapshot(first)
    state = {entry["meeting_id"]: {"status": "dead_letter", "recovery_exhausted": True}}
    t = MeetingTriggers(config=MeetingTriggerConfig(max_meetings_per_persona_per_week=len(first["convened"])),
                        opener=Opener(), reader=_reader(state), now=lambda: at_weekday(6))
    record = run(t, observe={"counterfactual_window": {"window_id": "w-dl", "trading_days": 20}}, snapshots=snaps)
    assert [c for c in record["convened"] if c["meeting_type"] == "MT-2"]


def test_default_reader_uses_one_dead_letter_listing_and_the_recovery_rule(monkeypatch):
    from services.consultation import client as cc
    from services.consultation.workflow_state import AUTO_REDRIVE_MAX_PER_ITEM
    calls = []

    def fake(self, method, path, payload=None, *, tenant_id=None):
        calls.append(path)
        return {"items": [
            {"request_id": "m-spent", "status": "dead_letter", "replay_count": AUTO_REDRIVE_MAX_PER_ITEM,
             "last_error": "consultation agent ensure transport failed for p"},
            {"request_id": "m-other", "status": "dead_letter", "replay_count": 9, "last_error": "schema invalid"}]}
    monkeypatch.setattr(cc.ConsultationServiceClient, "_request_json", fake)
    read = mt.default_meeting_reader(PERSONA)
    assert read("m-spent")["execution_state"]["recovery_exhausted"] is True
    assert read("m-other")["execution_state"]["recovery_exhausted"] is True  # non-recoverable is terminal
    assert read("m-live")["execution_state"] is None and len(calls) == 1


def test_mt3_and_mt6_carry_enrolled_trading_roster_with_panel_roles_within_budget():
    op = Opener()
    enrolled = ("persona-a", "persona-b", "persona-c", "persona-d", "persona-e")
    run(triggers(op, day=at_weekday(1)), persona=OTHER, enrolled=enrolled)
    mt3 = next(c for c in op.calls if c["meeting_type"] == "MT-3")
    roster = mt3["participants"]
    assert roster[0] == {"persona_id": "persona-a", "role": "chair"}
    assert [p["persona_id"] for p in roster if p["role"] == "trading_peer"] == ["persona-b", "persona-c", "persona-d"]
    assert roster[-1] == {"persona_id": "persona-red-team", "role": "red_team"}
    assert len(roster) <= 5

    op6 = Opener()
    convene_quarterly_review(opener=op6, reader=lambda m: {"status": "convened"}, tenant="t1", quarter="2026-Q3",
                             chair_persona_id="persona-evaluator-agent", enrolled=["persona-c", "persona-a", "persona-b"])
    r6 = op6.calls[0]["participants"]
    trading = [p for p in r6 if p["role"] in {"chair", "trading_peer"}]
    assert len(trading) >= 2 and r6[0]["persona_id"] == "persona-a"
    assert {p["role"] for p in r6} >= {"risk_reviewer", "red_team"} and len(r6) <= 5


# ---------------------------------------------------------------------------------------------------------------
# PERSONA-CYCLE-MEETING-OPEN-OUTCOME-UNKNOWN-20261201: the cycle's meeting write budget, readback by idempotency
# key after a lost answer, and bounded refusal reasons. A local fake owner over real HTTP; timeouts are shortened
# through the documented env overrides (old read budget 0.3 s, write budget 1.0 s).

import json as _json
import socket as _socket
import threading as _threading
import time as _time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeOwner:
    """POST /api/consult/meetings sleeps ``delay`` then (if ``commit``) holds the keyed meeting; GET lists them."""

    def __init__(self, *, delay=0.0, commit=True, status=None, truncate=False, hold=None):
        self.delay, self.commit, self.status, self.truncate = delay, commit, status, truncate
        self.hold = hold  # an Event the POST handler waits on (instead of a timed delay) until set
        self.meetings, self.posts, self.lists = {}, [], []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                raw = _json.dumps(body).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass  # the client already gave up

            def do_POST(self):
                body = _json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                tenant = self.headers.get("X-Pantheon-Tenant-Id")
                key = self.headers.get("Idempotency-Key")
                owner.posts.append((tenant, key, body))
                if owner.status:
                    return self._send(owner.status, {"detail": "Idempotency-Key was already used"})
                mid = mt.owner_meeting_id(tenant, key)
                if owner.commit and mid not in owner.meetings:
                    owner.meetings[mid] = {"meeting_id": mid, "meeting_type": body["meeting_type"],
                                           "status": "convened", "convened_by": body["convened_by"]}
                if owner.hold is not None:
                    owner.hold.wait(timeout=15)  # hang guard; the test sets it when done
                _time.sleep(owner.delay)
                if owner.truncate:  # 201 promising 1000 bytes, a partial JSON body, then the connection closes
                    self.close_connection = True
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b'{"meeting_id": "mtg-')
                    self.wfile.flush()
                    return
                self._send(201, owner.meetings.get(mid) or {"meeting_id": mid, "status": "convened"})

            def do_GET(self):
                owner.lists.append((self.headers.get("X-Pantheon-Tenant-Id"), self.path))
                self._send(200, {"items": list(owner.meetings.values()), "next_cursor": None})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        _threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def owner_env(monkeypatch):
    owners = []

    def make(**kw):
        owner = FakeOwner(**kw)
        owners.append(owner)
        monkeypatch.setenv("PANTHEON_CONSULTATION_API_URL", owner.url)
        return owner

    monkeypatch.setenv("PANTHEON_CONSULTATION_API_TIMEOUT_SECONDS", "0.3")  # the old (read) budget, shortened
    monkeypatch.setenv(mt.MEETING_OPEN_WRITE_TIMEOUT_ENV, "1.0")           # the write budget, shortened
    yield make
    for owner in owners:
        owner.close()


def mt1_cycle(snapshots=None):
    wd = evolution_weekday(PERSONA)
    t = MeetingTriggers(opener=mt.default_opener(PERSONA), now=lambda: at_weekday(wd))
    return run(t, observe={}, snapshots=snapshots)


def mt1(record):
    return [e for e in record["convened"] + record["refused"] if e.get("meeting_type") == "MT-1"]


def test_write_timeout_is_a_named_constant_of_at_least_30_seconds_with_one_env_override(monkeypatch):
    assert mt.MEETING_OPEN_WRITE_TIMEOUT_SECONDS >= 30
    assert mt.meeting_open_timeout_seconds({}) == mt.MEETING_OPEN_WRITE_TIMEOUT_SECONDS
    assert mt.meeting_open_timeout_seconds({mt.MEETING_OPEN_WRITE_TIMEOUT_ENV: "45"}) == 45.0
    for bad in ("x", "0", "-1", "nan", "inf"):
        assert mt.meeting_open_timeout_seconds({mt.MEETING_OPEN_WRITE_TIMEOUT_ENV: bad}) == 30.0
    seen = {}
    from services.consultation import client as cc

    class Spy(cc.ConsultationServiceClient):
        def __init__(self, **kw):
            seen.update(kw)
            super().__init__(**kw)

        def open_persona_meeting(self, **kw):
            seen["effective"] = self._timeout_seconds
            return {"meeting_id": "m", "status": "convened"}

    monkeypatch.setattr(cc, "ConsultationServiceClient", Spy)
    monkeypatch.delenv(mt.MEETING_OPEN_WRITE_TIMEOUT_ENV, raising=False)
    monkeypatch.setenv("PANTHEON_CONSULTATION_API_TIMEOUT_SECONDS", "10")
    mt.default_opener(PERSONA)(meeting_type="MT-1", topic="t", convened_by={"kind": "persona", "id": "persona-b"})
    assert seen["timeout_seconds"] == seen["effective"] == 30.0


def test_owner_slower_than_old_budget_but_within_write_budget_is_convened(owner_env):
    owner = owner_env(delay=0.6)
    rec = mt1_cycle()
    [entry] = mt1(rec)
    assert entry in rec["convened"] and "outcome_recovered_by_readback" not in entry
    assert entry["meeting_id"] == next(iter(owner.meetings)) and owner.lists == []


def test_owner_past_write_budget_that_created_the_meeting_is_recovered_by_readback(owner_env):
    # The owner commits the meeting, then holds its response until the test releases it, so
    # the only way the cycle can finish is by giving up on the write at its budget and reading
    # the meeting back; a cycle that waited for the response would not report a readback.
    hold = _threading.Event()
    owner = owner_env(hold=hold)
    try:
        rec = mt1_cycle()
        assert not hold.is_set()
    finally:
        hold.set()
    [entry] = mt1(rec)
    [held] = owner.meetings
    assert entry in rec["convened"]
    assert entry["meeting_id"] == held == mt.owner_meeting_id("t1", entry["idempotency_key"])
    assert entry["outcome_recovered_by_readback"] is True and entry["status"] == "convened"
    assert entry["iso_week"] == rec["convened"][0]["iso_week"]
    [(tenant, path)] = owner.lists  # exactly one readback, same tenant, type and persona, no status filter
    assert tenant == "t1" and "type=MT-1" in path and "persona_id=persona-b" in path and "status=" not in path
    assert not [r for r in rec["refused"] if r.get("meeting_type") == "MT-1"]


def test_owner_past_write_budget_without_meeting_is_outcome_unknown_then_next_cycle_convenes_once(owner_env):
    owner = owner_env(delay=1.6, commit=False)
    first = mt1_cycle()
    [refused] = mt1(first)
    assert refused in first["refused"]
    assert refused["reason"] == "owner_write_outcome_unknown" and refused["owner_error"] == "owner_write_timeout"
    assert len(owner.lists) == 1
    owner.delay, owner.commit = 0.0, True
    snapshots = {"p1": {"tenant_id": "t1", "persona_ids": ["persona-b"], "persona_cycle": {"meetings": first}}}
    second = mt1_cycle(snapshots)
    [entry] = mt1(second)
    assert entry in second["convened"] and entry["idempotency_key"] == refused["idempotency_key"]
    third = mt1_cycle({**snapshots, "p2": {"tenant_id": "t1", "persona_ids": ["persona-b"],
                                           "persona_cycle": {"meetings": second}}})
    assert not mt1(third)  # already convened
    assert len(owner.meetings) == 1 and [k for _, k, _ in owner.posts] == [refused["idempotency_key"]] * 2


def test_truncated_response_body_after_send_is_recovered_by_one_readback(owner_env):
    owner = owner_env(truncate=True)
    rec = mt1_cycle()
    [entry] = mt1(rec)
    [held] = owner.meetings
    assert entry in rec["convened"]
    assert entry["meeting_id"] == held == mt.owner_meeting_id("t1", entry["idempotency_key"])
    assert entry["status"] == "convened" and entry["iso_week"] and entry["outcome_recovered_by_readback"] is True
    assert len(owner.lists) == 1 and len(owner.posts) == 1
    assert not [r for r in rec["refused"] if r.get("meeting_type") == "MT-1"]


def test_connection_refused_before_sending_is_owner_unreachable_without_readback(monkeypatch):
    sock = _socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setenv("PANTHEON_CONSULTATION_API_URL", f"http://127.0.0.1:{port}")
    calls = []
    wd = evolution_weekday(PERSONA)
    t = MeetingTriggers(opener=mt.default_opener(PERSONA), readback=lambda **kw: calls.append(kw),
                        now=lambda: at_weekday(wd))
    rec = run(t)
    [refused] = mt1(rec)
    assert refused["reason"] == "owner_unreachable" and calls == []


def test_http_409_keeps_owner_http_409(owner_env):
    owner_env(status=409)
    [refused] = mt1(mt1_cycle())
    assert refused["reason"] == "owner_http_409"


def test_lost_connection_after_send_reads_back_and_reasons_are_never_bare():
    import http.client
    from services.consultation.client import ConsultationClientError

    def lost(cause):
        try:
            try:
                raise cause
            except OSError as exc:
                raise ConsultationClientError(f"consultation API unavailable: {exc}") from exc
        except ConsultationClientError as wrapped:
            return wrapped

    assert mt._classify(lost(TimeoutError("timed out"))) == ("owner_write_timeout", True)
    assert mt._classify(lost(http.client.RemoteDisconnected("closed"))) == ("owner_unreachable", True)
    assert mt._classify(lost(ConnectionResetError())) == ("owner_unreachable", True)
    assert mt._classify(http.client.IncompleteRead(b"{", 999)) == ("owner_unreachable", True)  # escapes unwrapped
    import urllib.error
    assert mt._classify(lost(urllib.error.URLError(ConnectionRefusedError()))) == ("owner_unreachable", False)
    assert mt._reason(ConsultationClientError("consultation service URL is not configured")) == "owner_unconfigured"
    assert mt._reason(ConsultationClientError("x", payload={"reason": "weekly_budget"})) == "weekly_budget"
    for exc in (ConsultationClientError(""), ConsultationClientError("boom")):
        assert mt._reason(exc) and mt._reason(exc) != "ConsultationClientError:"


def test_readback_recovered_meeting_counts_in_budgets_and_unknown_does_not():
    from services.consultation.client import ConsultationClientError

    def timed_out(**kw):
        try:
            raise TimeoutError("timed out")
        except TimeoutError as exc:
            raise ConsultationClientError("consultation API unavailable: timed out") from exc

    wd = evolution_weekday(PERSONA)
    held = MeetingTriggers(opener=timed_out, readback=lambda **kw: {"meeting_id": "mtg-x", "status": "convened"},
                           now=lambda: at_weekday(wd), config=MeetingTriggerConfig(max_meetings_per_day=1))
    rec = run(held)
    assert [e["meeting_id"] for e in rec["convened"]] == ["mtg-x"] and held._day_counts[at_weekday(wd).date().isoformat()] == 1
    snapshots = {"p1": {"tenant_id": "t1", "persona_ids": ["persona-b"], "persona_cycle": {"meetings": rec}}}
    assert MeetingTriggers()._opened_this_week(snapshots, PERSONA, rec["convened"][0]["iso_week"]) == 1
    unknown = MeetingTriggers(opener=timed_out, readback=lambda **kw: None, now=lambda: at_weekday(wd))
    rec2 = run(unknown)
    assert rec2["convened"] == [] and unknown._day_counts == {}
    assert {r["reason"] for r in rec2["refused"]} == {"owner_write_outcome_unknown"}


def _historical_mt2_snapshot(trigger_str, *, week="2026-W47", meeting_id="mtg-old", key=None):
    key = key or mt._key("MT-2", "t1", "persona-b", sorted(trigger_str.split(";")), week)
    return {"old": {
        "packet_id": "old", "tenant_id": "t1", "persona_ids": ["persona-b"],
        "persona_cycle": {"meetings": {"convened": [{
            "meeting_type": "MT-2", "trigger": trigger_str, "meeting_id": meeting_id,
            "iso_week": week, "idempotency_key": key,
        }]}},
    }}


def test_historical_lessons_only_dead_letter_is_not_auto_redriven():
    op = Opener()
    t = triggers(op, day=at_weekday(6), max_meetings_per_persona_per_week=3)
    t._reader = lambda mid: {"execution_state": {"status": "dead_letter", "recovery_exhausted": True}}
    rec = run(t, observe={"pending_lesson_candidates": 4},
              packet=_lesson_packet("lc-a", "lc-b", "lc-c", "lc-d"),
              snapshots=_historical_mt2_snapshot("lessons:4", meeting_id="mtg-4aa14e1dff8715bf"))
    assert not op.calls and "MT-2" not in types(rec)
    assert "not_held" not in rec


def test_historical_mixed_patch_or_window_failed_open_still_redrives_and_held_is_not_reopened():
    # Historical mixed lessons:4;counterfactual_window:w1 that succeeded is aliased -> not reopened.
    win_obs = {"pending_lesson_candidates": 4, "counterfactual_window": {"window_id": "w1", "trading_days": 20}}
    snaps = _historical_mt2_snapshot(
        "lessons:4;counterfactual_window:w1",
        key=mt._key("MT-2", "t1", "persona-b", ["counterfactual_window:w1", "lessons:4"], "w1"),
    )
    op_ok = Opener()
    t_ok = triggers(op_ok, day=at_weekday(6))
    t_ok._reader = lambda mid: {"execution_state": {"status": "completed"}}
    rec_ok = run(t_ok, observe=win_obs, snapshots=snaps)
    assert not op_ok.calls and any(n.get("reason") == "already_convened" for n in rec_ok["not_fired"])

    # Historical mixed lessons:4;counterfactual_window:w1 that dead-lettered (recovery_exhausted) -> redrives cleanly.
    op_dl = Opener()
    t_dl = triggers(op_dl, day=at_weekday(6), max_meetings_per_persona_per_week=1)
    t_dl._reader = lambda mid: {"execution_state": {"status": "dead_letter", "recovery_exhausted": True}}
    rec_dl = run(t_dl, observe=win_obs, snapshots=snaps)
    assert len(op_dl.calls) == 1 and op_dl.calls[0]["meeting_type"] == "MT-2"
    assert rec_dl["not_held"][0]["meeting_id"] == "mtg-old"
    assert rec_dl["convened"][0]["idempotency_key"].endswith(":retry-1")


# --- PERSONA-MEETING-LESSON-AGENDA-20261203: discretionary consult_request, daily precedence,
#     and deterministic owner binding for intentional prior-work continuations.

def _work_case_file(entries):
    items = []
    for e in entries:
        kind = e.get("kind", "meeting_action_result")
        tid = e["ticket_id"]
        sf = {
            "ticket_id": tid,
            "revision": e.get("revision", 1),
            "state": e.get("state", "submitted"),
            "accepted": e.get("accepted", False),
            "meeting_id": e.get("meeting_id", "mtg-origin"),
            "meeting_type": e.get("meeting_type"),
            "subject_ref": e.get("subject_ref"),
        }
        if e.get("tenant_id"):
            sf["tenant_id"] = e["tenant_id"]
        items.append({
            "item_id": f"facts:{kind}:{tid}",
            "group": "facts",
            "kind": kind,
            "source_owner": "research-svc",
            "source_id": tid,
            "retrieval_mode": "owner_link",
            "subject_fields": sf,
        })
    return {"cf-1": {"case_file_id": "cf-1", "groups": {"facts": {"items": items}}}}


def test_discretionary_consult_request_with_and_without_backlog_and_no_action_and_precedence():
    # 1. Genuine consult_request below threshold (1 lesson) opens 1 MT-2 with permitted lesson status ref.
    lesson_item = {"item_id": "facts:lesson_candidate_status:lc-1", "group": "facts",
                   "kind": "lesson_candidate_status", "source_owner": "memory", "source_id": "lc-1"}
    pkt_below = proposal_packet({"meeting_type": "MT-2", "question": "Does the 20-day exit rule drift in chop?"})
    pkt_below["persona_cycle"]["case_files"] = {"c1": {"groups": {"facts": {"items": [lesson_item]}}}}
    pkt_below["persona_cycle"]["output"]["proposals"][0]["case_file_item_ids"] = [lesson_item["item_id"]]
    op1 = Opener()
    rec1 = run(triggers(op1, day=at_weekday(6)), observe={"pending_lesson_candidates": 1}, packet=pkt_below)
    assert len(op1.calls) == 1 and op1.calls[0]["meeting_type"] == "MT-2"
    assert op1.calls[0]["evidence_refs"] == ["facts:lesson_candidate_status:lc-1"]
    assert rec1["requests"][0]["status"] == "meeting_opened"

    # 2. Genuine consult_request WITH >=3 backlog opens ONLY that 1 request (no second auto MT-2).
    op2 = Opener()
    rec2 = run(triggers(op2, day=at_weekday(6)), observe={"pending_lesson_candidates": 5}, packet=pkt_below)
    assert len(op2.calls) == 1 and len(rec2["convened"]) == 1
    assert {"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt", "pending_lesson_candidates": 5} in rec2["not_fired"]

    # 3. no_action with 5 pending lessons opens 0 meetings.
    op3 = Opener()
    pkt_no = proposal_packet({}, kind="no_action")
    rec3 = run(triggers(op3, day=at_weekday(6)), observe={"pending_lesson_candidates": 5}, packet=pkt_no)
    assert not op3.calls and rec3["convened"] == [] and rec3["requests"] == []

    # 4. Daily precedence: consult_request outranks MT-1 / MT-2 patch / MT-4 under max_meetings_per_cycle=1.
    wd = evolution_weekday(PERSONA)
    op4 = Opener()
    persona_patch = {**PERSONA, "metadata": {"persona_harness": {"patches": {"p-1": {"status": "previewed"}}}}}
    rec4 = run(
        triggers(op4, day=at_weekday(wd), max_meetings_per_cycle=1, attribution=Attribution(RECORDS[:1])),
        persona=persona_patch,
        observe={"pending_lesson_candidates": 4},
        packet=pkt_below,
    )
    assert len(rec4["convened"]) == 1 and rec4["convened"][0]["trigger"] == "persona_consult_request"
    assert {r["meeting_type"] for r in rec4["refused"]} >= {"MT-1", "MT-2", "MT-4"}


def test_mixed_consult_request_covering_patch_does_not_double_open_while_unrelated_preserves_distinct():
    persona_patch = {**PERSONA, "metadata": {"persona_harness": {"patches": {"p-1": {"status": "previewed"}}}}}
    # Request explicitly covering harness-patch:p-1 suppresses duplicate automatic MT-2 for p-1.
    pkt_cov = proposal_packet({"meeting_type": "MT-2", "question": "Review harness patch p-1 shadow diffs",
                               "subject_ref": "harness-patch:p-1"})
    op_cov = Opener()
    rec_cov = run(triggers(op_cov, day=at_weekday(6)), persona=persona_patch, packet=pkt_cov)
    assert len(op_cov.calls) == 1
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_cov["not_fired"]

    # Unrelated consult_request preserves independent harness_patch trigger.
    pkt_other = proposal_packet({"meeting_type": "MT-2", "question": "Should exit stops change for low vol?"})
    op_other = Opener()
    rec_other = run(triggers(op_other, day=at_weekday(6)), persona=persona_patch, packet=pkt_other)
    assert len(op_other.calls) == 2
    assert {c["trigger"] for c in rec_other["convened"]} == {"persona_consult_request", "harness_patch:p-1"}

    # Duplicate identical consult_request in the same packet opens only once.
    pkt_dup = {
        "packet_id": "p-dup",
        "persona_cycle": {
            "output": {"proposals": [
                {"kind": "consult_request", "reason": "r", "parameters": {"meeting_type": "MT-2", "question": "Same Q?"}},
                {"kind": "consult_request", "reason": "r", "parameters": {"meeting_type": "MT-2", "question": "Same Q?"}},
            ]},
            "decisions": [{"kind": "consult_request", "status": "requires_owner_gate"},
                          {"kind": "consult_request", "status": "requires_owner_gate"}],
        },
    }
    op_dup = Opener()
    rec_dup = run(triggers(op_dup, day=at_weekday(6)), packet=pkt_dup)
    assert len(op_dup.calls) == 1
    assert [r["status"] for r in rec_dup["requests"]] == ["meeting_opened", "meeting_refused"]
    assert rec_dup["requests"][1]["reason"] == "duplicate_consult_request"


def test_consult_request_patch_and_window_coverage_persists_across_days_restarts_and_retries():
    base_persona = {**PERSONA, "metadata": {"meeting_evolution_weekday": 0}}  # Monday, so Tue/Wed isolate MT-2
    persona_patch = {
        **PERSONA,
        "metadata": {"meeting_evolution_weekday": 0, "persona_harness": {"patches": {"p-1": {"status": "previewed"}}}},
    }
    tue = at_weekday(1)  # Tuesday of 2026-W47
    wed = at_weekday(2)  # Wednesday of 2026-W47
    next_week = tue + timedelta(days=7)

    # 1. Tuesday consult_request covering harness-patch:p-1, persisted in snapshots ->
    #    Wednesday no_action after restart (fresh MeetingTriggers) does NOT open a second MT-2.
    tue_pkt = proposal_packet(
        {"meeting_type": "MT-2", "question": "Review harness patch p-1 shadow diffs", "subject_ref": "harness-patch:p-1"}
    )
    tue_pkt["packet_id"] = "pkt-tue-patch"
    op_tue = Opener()
    t_tue = triggers(op_tue, day=tue)
    rec_tue = run(t_tue, persona=persona_patch, packet=tue_pkt)
    assert len(op_tue.calls) == 1
    assert rec_tue["convened"][0]["covered_targets"] == ["harness-patch:p-1"]
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_tue["not_fired"]

    snaps_patch = {
        "pkt-tue-patch": {
            "packet_id": "pkt-tue-patch",
            "tenant_id": "t1",
            "persona_ids": ["persona-b"],
            "persona_cycle": {"meetings": rec_tue},
        }
    }
    no_act = proposal_packet({}, kind="no_action")
    no_act["packet_id"] = "pkt-wed-no-action"
    op_wed = Opener()
    rec_wed = run(triggers(op_wed, day=wed), persona=persona_patch, packet=no_act, snapshots=snaps_patch)
    assert not op_wed.calls and rec_wed["convened"] == []
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_wed["not_fired"]

    # Unrelated new patch p-2 on Wednesday is NOT suppressed while p-1 stays covered.
    persona_two = {
        **PERSONA,
        "metadata": {
            "meeting_evolution_weekday": 0,
            "persona_harness": {"patches": {"p-1": {"status": "previewed"}, "p-2": {"status": "previewed"}}},
        },
    }
    op_p2 = Opener()
    rec_p2 = run(triggers(op_p2, day=wed), persona=persona_two, packet=no_act, snapshots=snaps_patch)
    assert len(op_p2.calls) == 1 and rec_p2["convened"][0]["trigger"] == "harness_patch:p-2"

    # Another persona with the same patch ID is NOT suppressed by persona-b's request.
    other_patch = {
        **OTHER,
        "metadata": {"meeting_evolution_weekday": 0, "persona_harness": {"patches": {"p-1": {"status": "previewed"}}}},
    }
    op_other_p = Opener()
    rec_other_p = run(triggers(op_other_p, day=wed), persona=other_patch, packet=no_act, snapshots=snaps_patch)
    assert any(c["trigger"] == "harness_patch:p-1" for c in rec_other_p["convened"])

    # Dead-lettered (recovery_exhausted) Tuesday consult_request was never held -> Wednesday MT-2 DOES open.
    op_dl = Opener()
    t_dl = triggers(op_dl, day=wed)
    t_dl._reader = lambda mid: {"execution_state": {"status": "dead_letter", "recovery_exhausted": True}}
    rec_dl = run(t_dl, persona=persona_patch, packet=no_act, snapshots=snaps_patch)
    assert len(op_dl.calls) == 1 and rec_dl["convened"][0]["trigger"] == "harness_patch:p-1"

    # Legacy snapshot without covered_targets on convened reconstructs coverage from requests + output.proposals.
    legacy_convened = [{k: v for k, v in rec_tue["convened"][0].items() if k != "covered_targets"}]
    legacy_snaps = {
        "pkt-tue-legacy": {
            "packet_id": "pkt-tue-patch",
            "tenant_id": "t1",
            "persona_ids": ["persona-b"],
            "persona_cycle": {
                "output": tue_pkt["persona_cycle"]["output"],
                "meetings": {**rec_tue, "convened": legacy_convened},
            },
        }
    }
    op_leg = Opener()
    rec_leg = run(triggers(op_leg, day=wed), persona=persona_patch, packet=no_act, snapshots=legacy_snaps)
    assert not op_leg.calls
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_leg["not_fired"]

    # 2. Replaying the exact same Tuesday consult_request hits already_convened (both same-instance and
    #    after restart with snapshots) and MUST NOT lose coverage and open an automatic MT-2.
    rec_replay_same = run(t_tue, persona=persona_patch, packet=tue_pkt)
    assert len(op_tue.calls) == 1 and rec_replay_same["convened"] == []
    assert rec_replay_same["requests"][0]["reason"] == "already_convened"
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_replay_same["not_fired"]

    op_replay_restart = Opener()
    rec_replay_restart = run(
        triggers(op_replay_restart, day=tue), persona=persona_patch, packet=tue_pkt, snapshots=snaps_patch
    )
    assert not op_replay_restart.calls and rec_replay_restart["convened"] == []
    assert rec_replay_restart["requests"][0]["reason"] == "already_convened"
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_replay_restart["not_fired"]

    # 3. Completed counterfactual window w-20: consult_request covers w-20 across days AND across week rollover,
    #    including replay (already_convened), without suppressing a new window w-21.
    win_obs = {"counterfactual_window": {"window_id": "w-20", "trading_days": 20}}
    win_pkt = proposal_packet(
        {"meeting_type": "MT-2", "question": "Review counterfactual window w-20", "subject_ref": "counterfactual-window:w-20"}
    )
    win_pkt["packet_id"] = "pkt-tue-win"
    op_w1 = Opener()
    t_w1 = triggers(op_w1, day=tue)
    rec_w1 = run(t_w1, persona=base_persona, observe=win_obs, packet=win_pkt)
    assert len(op_w1.calls) == 1
    assert rec_w1["convened"][0]["covered_targets"] == ["counterfactual-window:w-20"]

    snaps_win = {
        "pkt-tue-win": {
            "packet_id": "pkt-tue-win",
            "tenant_id": "t1",
            "persona_ids": ["persona-b"],
            "persona_cycle": {"meetings": rec_w1},
        }
    }
    for check_day in (wed, next_week):
        op_wn = Opener()
        rec_wn = run(triggers(op_wn, day=check_day), persona=base_persona, observe=win_obs, packet=no_act, snapshots=snaps_win)
        assert not op_wn.calls and rec_wn["convened"] == []
        assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_wn["not_fired"]

    # Replaying window consult_request (same-instance already_convened) also keeps w-20 covered.
    rec_w_replay = run(t_w1, persona=base_persona, observe=win_obs, packet=win_pkt)
    assert len(op_w1.calls) == 1 and rec_w_replay["requests"][0]["reason"] == "already_convened"
    assert {"meeting_type": "MT-2", "reason": "covered_by_consult_request"} in rec_w_replay["not_fired"]

    # New unrelated completed window w-21 is NOT suppressed.
    op_w21 = Opener()
    rec_w21 = run(
        triggers(op_w21, day=wed),
        persona=base_persona,
        observe={"counterfactual_window": {"window_id": "w-21", "trading_days": 20}},
        packet=no_act,
        snapshots=snaps_win,
    )
    assert len(op_w21.calls) == 1 and rec_w21["convened"][0]["trigger"] == "counterfactual_window:w-21"

    # 4. A refused consult_request (never opened) must NOT suppress automatic MT-2.
    op_ref = Opener(refuse="meeting_budget_exhausted")
    rec_ref = run(triggers(op_ref, day=tue), persona=persona_patch, packet=tue_pkt)
    assert len(op_ref.calls) == 2  # consult_request refused, so MT-2 still attempted harness_patch:p-1
    assert any(r["trigger"] == "harness_patch:p-1" for r in rec_ref["refused"])


def test_held_scheduled_and_mixed_mt2_coverage_prevents_duplicate_on_partial_consult_request():
    tue = at_weekday(1)  # Tuesday of 2026-W47
    wed = at_weekday(2)  # Wednesday of 2026-W47
    completed = lambda mid: {"meeting_id": mid, "execution_state": {"status": "completed"}}
    persona_p1 = {
        **PERSONA,
        "metadata": {"meeting_evolution_weekday": 0, "persona_harness": {"patches": {"p-1": {"status": "previewed"}}}},
    }
    obs_w20 = {"counterfactual_window": {"window_id": "w-20", "trading_days": 20}}

    def _snap(pkt_id, rec, persona_id="persona-b"):
        return {
            pkt_id: {
                "packet_id": pkt_id,
                "tenant_id": "t1",
                "persona_ids": [persona_id],
                "persona_cycle": {"meetings": rec},
            }
        }

    def _req_pkt(pkt_id, subject_ref, question="Review target?"):
        pkt = proposal_packet({"meeting_type": "MT-2", "question": question, "subject_ref": subject_ref})
        pkt["packet_id"] = pkt_id
        return pkt

    # 1. Exact R4 reproducer (restart with retained snapshot + same-instance next-cycle):
    #    Tuesday held scheduled MT-2 covers harness_patch:p-1;counterfactual_window:w-20.
    #    Wednesday consult_request covering harness-patch:p-1 opens ONLY the request (1 call, no duplicate w-20).
    op_tue = Opener()
    clock = [tue]
    t_same = MeetingTriggers(config=MeetingTriggerConfig(), opener=op_tue, reader=completed, now=lambda: clock[0])
    rec_tue = run(t_same, persona=persona_p1, observe=obs_w20, packet={"packet_id": "pkt-tue", "persona_cycle": {}})
    assert len(op_tue.calls) == 1
    assert rec_tue["convened"][0]["trigger"] == "harness_patch:p-1;counterfactual_window:w-20"
    snaps_tue = _snap("pkt-tue", rec_tue)

    # Restart (fresh MeetingTriggers + retained snapshot)
    op_wed_restart = Opener()
    t_wed_restart = MeetingTriggers(config=MeetingTriggerConfig(), opener=op_wed_restart, reader=completed, now=lambda: wed)
    rec_wed_restart = run(
        t_wed_restart,
        persona=persona_p1,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-p1", "harness-patch:p-1"),
        snapshots=snaps_tue,
    )
    assert len(op_wed_restart.calls) == 1
    assert [c["trigger"] for c in rec_wed_restart["convened"]] == ["persona_consult_request"]
    assert {"meeting_type": "MT-2", "reason": "already_convened"} in rec_wed_restart["not_fired"]

    # Same-instance next-cycle (no snapshots passed)
    clock[0] = wed
    rec_wed_same = run(
        t_same,
        persona=persona_p1,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-p1-same", "harness-patch:p-1"),
        snapshots={},
    )
    assert len(op_tue.calls) == 2  # 1 Tue scheduled + 1 Wed consult_request; no duplicate w-20
    assert [c["trigger"] for c in rec_wed_same["convened"]] == ["persona_consult_request"]
    assert {"meeting_type": "MT-2", "reason": "already_convened"} in rec_wed_same["not_fired"]

    # 2. Symmetric partial window coverage: consult_request covers counterfactual-window:w-20,
    #    held Tuesday scheduled MT-2 already covered p-1 -> opens ONLY the request (restart + same-instance).
    op_wed_win = Opener()
    t_wed_win = MeetingTriggers(config=MeetingTriggerConfig(), opener=op_wed_win, reader=completed, now=lambda: wed)
    rec_wed_win = run(
        t_wed_win,
        persona=persona_p1,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-w20", "counterfactual-window:w-20"),
        snapshots=snaps_tue,
    )
    assert len(op_wed_win.calls) == 1
    assert [c["trigger"] for c in rec_wed_win["convened"]] == ["persona_consult_request"]
    assert {"meeting_type": "MT-2", "reason": "already_convened"} in rec_wed_win["not_fired"]

    op_same_win = Opener()
    clock_win = [tue]
    t_same_win = MeetingTriggers(config=MeetingTriggerConfig(), opener=op_same_win, reader=completed, now=lambda: clock_win[0])
    rec_tue_win = run(t_same_win, persona=persona_p1, observe=obs_w20, packet={"packet_id": "pkt-tue-win", "persona_cycle": {}})
    assert len(op_same_win.calls) == 1 and rec_tue_win["convened"][0]["trigger"] == "harness_patch:p-1;counterfactual_window:w-20"
    clock_win[0] = wed
    rec_wed_win_same = run(
        t_same_win,
        persona=persona_p1,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-w20-same", "counterfactual-window:w-20"),
        snapshots={},
    )
    assert len(op_same_win.calls) == 2  # 1 Tue scheduled + 1 Wed consult_request; no duplicate p-1
    assert [c["trigger"] for c in rec_wed_win_same["convened"]] == ["persona_consult_request"]
    assert {"meeting_type": "MT-2", "reason": "already_convened"} in rec_wed_win_same["not_fired"]

    # 3. Symmetric multi-patch partial coverage: Tuesday held harness_patch:p-1,p-2;counterfactual_window:w-20.
    #    Wednesday consult_request for p-1 does not duplicate p-2 or w-20.
    persona_p12 = {
        **PERSONA,
        "metadata": {
            "meeting_evolution_weekday": 0,
            "persona_harness": {"patches": {"p-1": {"status": "previewed"}, "p-2": {"status": "previewed"}}},
        },
    }
    op_m1 = Opener()
    rec_m1 = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_m1, reader=completed, now=lambda: tue),
        persona=persona_p12,
        observe=obs_w20,
        packet={"packet_id": "pkt-tue-p12", "persona_cycle": {}},
    )
    assert rec_m1["convened"][0]["trigger"] == "harness_patch:p-1,p-2;counterfactual_window:w-20"
    op_m2 = Opener()
    rec_m2 = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_m2, reader=completed, now=lambda: wed),
        persona=persona_p12,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-p12", "harness-patch:p-1"),
        snapshots=_snap("pkt-tue-p12", rec_m1),
    )
    assert len(op_m2.calls) == 1
    assert [c["trigger"] for c in rec_m2["convened"]] == ["persona_consult_request"]
    assert {"meeting_type": "MT-2", "reason": "already_convened"} in rec_m2["not_fired"]

    # 4. Held historical mixed lessons:4;harness_patch:p-1;counterfactual_window:w-20 also prevents duplicates.
    hist_snaps = _historical_mt2_snapshot(
        "lessons:4;harness_patch:p-1;counterfactual_window:w-20",
        week="2026-W47",
        meeting_id="mtg-hist-mix",
        key=mt._key("MT-2", "t1", "persona-b", ["counterfactual_window:w-20", "harness_patch:p-1", "lessons:4"], "w-20"),
    )
    for idx, sref in enumerate(("harness-patch:p-1", "counterfactual-window:w-20")):
        op_h = Opener()
        rec_h = run(
            MeetingTriggers(config=MeetingTriggerConfig(), opener=op_h, reader=completed, now=lambda: wed),
            persona=persona_p1,
            observe={**obs_w20, "pending_lesson_candidates": 4},
            packet=_req_pkt(f"pkt-hist-{idx}", sref),
            snapshots=hist_snaps,
        )
        assert len(op_h.calls) == 1
        assert [c["trigger"] for c in rec_h["convened"]] == ["persona_consult_request"]
        assert {"meeting_type": "MT-2", "reason": "already_convened"} in rec_h["not_fired"]

    # 5. Unrelated new patch p-2 or new window w-21 is NOT suppressed (and another persona is isolated).
    op_new_p = Opener()
    rec_new_p = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_new_p, reader=completed, now=lambda: wed),
        persona=persona_p12,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-new-p2", "harness-patch:p-1"),
        snapshots=snaps_tue,
    )
    assert len(op_new_p.calls) == 2
    assert [c["trigger"] for c in rec_new_p["convened"]] == ["persona_consult_request", "harness_patch:p-2"]

    op_new_w = Opener()
    rec_new_w = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_new_w, reader=completed, now=lambda: wed),
        persona=persona_p1,
        observe={"counterfactual_window": {"window_id": "w-21", "trading_days": 20}},
        packet=_req_pkt("pkt-wed-new-w21", "harness-patch:p-1"),
        snapshots=snaps_tue,
    )
    assert len(op_new_w.calls) == 2
    assert [c["trigger"] for c in rec_new_w["convened"]] == ["persona_consult_request", "counterfactual_window:w-21"]

    other_p1 = {
        **OTHER,
        "metadata": {"meeting_evolution_weekday": 0, "persona_harness": {"patches": {"p-1": {"status": "previewed"}}}},
    }
    op_iso = Opener()
    rec_iso = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_iso, reader=completed, now=lambda: wed),
        persona=other_p1,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-other", "harness-patch:p-1"),
        snapshots=snaps_tue,
    )
    assert any(c["trigger"] == "counterfactual_window:w-20" for c in rec_iso["convened"])

    # 6. Dead-lettered (recovery_exhausted) Tuesday scheduled MT-2 does NOT suppress redrive of the remaining target,
    #    and releases its weekly budget slot (both patch-covered -> window redrive and window-covered -> patch redrive).
    tue_mid = rec_tue["convened"][0]["meeting_id"]
    dead_reader = _reader({tue_mid: {"status": "dead_letter", "recovery_exhausted": True}})
    for sref, expected_trigger in (
        ("harness-patch:p-1", "counterfactual_window:w-20"),
        ("counterfactual-window:w-20", "harness_patch:p-1"),
    ):
        op_dl = Opener()
        t_dl = MeetingTriggers(
            config=MeetingTriggerConfig(max_meetings_per_persona_per_week=2),
            opener=op_dl,
            reader=dead_reader,
            now=lambda: wed,
        )
        rec_dl = run(t_dl, persona=persona_p1, observe=obs_w20, packet=_req_pkt(f"pkt-dl-{sref}", sref), snapshots=snaps_tue)
        assert len(op_dl.calls) == 2
        assert [c["trigger"] for c in rec_dl["convened"]] == ["persona_consult_request", expected_trigger]
        assert rec_dl["convened"][1]["idempotency_key"].endswith(":retry-1")
        assert any(nh["meeting_id"] == tue_mid for nh in rec_dl.get("not_held", []))

    # Refused Tuesday scheduled MT-2 (never opened) does NOT suppress Wednesday remaining target either.
    op_ref_tue = Opener(refuse="meeting_budget_exhausted")
    rec_ref_tue = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_ref_tue, reader=completed, now=lambda: tue),
        persona=persona_p1,
        observe=obs_w20,
        packet={"packet_id": "pkt-tue-ref", "persona_cycle": {}},
    )
    assert rec_ref_tue["convened"] == []
    op_after_ref = Opener()
    rec_after_ref = run(
        MeetingTriggers(config=MeetingTriggerConfig(), opener=op_after_ref, reader=completed, now=lambda: wed),
        persona=persona_p1,
        observe=obs_w20,
        packet=_req_pkt("pkt-wed-after-ref", "harness-patch:p-1"),
        snapshots=_snap("pkt-tue-ref", rec_ref_tue),
    )
    assert len(op_after_ref.calls) == 2
    assert [c["trigger"] for c in rec_after_ref["convened"]] == ["persona_consult_request", "counterfactual_window:w-20"]


def test_duplicate_consult_request_replay_is_idempotent_across_same_instance_restart_redrive_and_distinct():
    def _dup_packet(packet_id="p-dup", extra_proposals=()):
        props = [
            {"kind": "consult_request", "reason": "r", "parameters": {"meeting_type": "MT-2", "question": "Same Q?"}},
            {"kind": "consult_request", "reason": "r", "parameters": {"meeting_type": "MT-2", "question": "Same Q?"}},
            *extra_proposals,
        ]
        return {
            "packet_id": packet_id,
            "persona_cycle": {
                "output": {"proposals": props},
                "decisions": [{"kind": "consult_request", "status": "requires_owner_gate"} for _ in props],
            },
        }

    def _snap(pkt, rec, snap_id=None):
        return {
            snap_id or pkt["packet_id"]: {
                "packet_id": pkt["packet_id"],
                "tenant_id": "t1",
                "persona_ids": ["persona-b"],
                "persona_cycle": {"output": pkt["persona_cycle"]["output"], "meetings": rec},
            }
        }

    # 1. Exact R3 reproducer: duplicate MT-2 consult_request replayed same-instance and after restart/snapshot.
    pkt = _dup_packet("p-dup")
    op1 = Opener()
    t1 = triggers(op1, day=at_weekday(6))
    rec1 = run(t1, packet=pkt)
    assert len(op1.calls) == 1
    assert [(r["status"], r.get("reason")) for r in rec1["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # Same-instance replay: 0 additional opener calls, index 0 already_convened, index 1 duplicate_consult_request.
    rec_same = run(t1, packet=_dup_packet("p-dup"))
    assert len(op1.calls) == 1 and rec_same["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_same["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # Fresh instance + retained snapshot replay: 0 opener calls.
    snaps = _snap(pkt, rec1)
    op_restart = Opener()
    rec_restart = run(triggers(op_restart, day=at_weekday(6)), packet=_dup_packet("p-dup"), snapshots=snaps)
    assert len(op_restart.calls) == 0 and rec_restart["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_restart["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # 2. Out-of-order held duplicate (index 0 transiently failed on run 1, index 1 opened):
    #    replaying (same-instance and after restart) must NOT open index 0 under a second idempotency key.
    class _FailFirstOpener:
        def __init__(self):
            self.calls = []

        def __call__(self, **kw):
            self.calls.append(kw)
            if len(self.calls) == 1:
                err = RuntimeError("transient")
                err.status_code = 500
                raise err
            return {"meeting_id": f"m-ooo-{len(self.calls)}", "status": "convened"}

    op_ooo = _FailFirstOpener()
    t_ooo = triggers(op_ooo, day=at_weekday(6))
    pkt_ooo = _dup_packet("p-dup-ooo")
    rec_ooo = run(t_ooo, packet=pkt_ooo)
    assert len(op_ooo.calls) == 2 and len(rec_ooo["convened"]) == 1
    assert [(r["status"], r.get("reason")) for r in rec_ooo["requests"]] == [
        ("meeting_refused", "owner_http_500"),
        ("meeting_opened", None),
    ]
    rec_ooo_same = run(t_ooo, packet=_dup_packet("p-dup-ooo"))
    assert len(op_ooo.calls) == 2 and rec_ooo_same["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_ooo_same["requests"]] == [
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]
    op_ooo_restart = Opener()
    rec_ooo_restart = run(
        triggers(op_ooo_restart, day=at_weekday(6)),
        packet=_dup_packet("p-dup-ooo"),
        snapshots=_snap(pkt_ooo, rec_ooo),
    )
    assert len(op_ooo_restart.calls) == 0 and rec_ooo_restart["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_ooo_restart["requests"]] == [
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]

    # 3. Dead-letter redrive works once on index 0 without letting index 1 open a second meeting,
    #    post-redrive replay stays idempotent (already_convened), and replacement_budget_spent blocks index 1 too.
    class _PrefixedOpener:
        def __init__(self, prefix):
            self.prefix, self.calls = prefix, []

        def __call__(self, **kw):
            self.calls.append(kw)
            return {"meeting_id": f"{self.prefix}-{len(self.calls)}", "status": "convened"}

    m1_id = rec1["convened"][0]["meeting_id"]
    m1_key = rec1["convened"][0]["idempotency_key"]
    op_dl = _PrefixedOpener("m-r1")
    t_dl = MeetingTriggers(
        config=MeetingTriggerConfig(),
        opener=op_dl,
        reader=_reader({m1_id: {"status": "dead_letter", "recovery_exhausted": True}}),
        now=lambda: at_weekday(6),
    )
    rec_dl = run(t_dl, packet=_dup_packet("p-dup"), snapshots=snaps)
    assert len(op_dl.calls) == 1
    assert op_dl.calls[0]["idempotency_key"] == f"{m1_key}:retry-1"
    assert [(r["status"], r.get("reason")) for r in rec_dl["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # Replay after healthy retry-1 (both dead-lettered run 1 and healthy run 2 in snapshots): 0 opener calls.
    snaps_after_redrive = {**snaps, **_snap(pkt, rec_dl, snap_id="p-dup-r1")}
    m2_id = rec_dl["convened"][0]["meeting_id"]
    op_after_redrive = Opener()
    t_after_redrive = MeetingTriggers(
        config=MeetingTriggerConfig(),
        opener=op_after_redrive,
        reader=_reader({
            m1_id: {"status": "dead_letter", "recovery_exhausted": True},
            m2_id: {"status": "completed"},
        }),
        now=lambda: at_weekday(6),
    )
    rec_after_redrive = run(t_after_redrive, packet=_dup_packet("p-dup"), snapshots=snaps_after_redrive)
    assert len(op_after_redrive.calls) == 0 and rec_after_redrive["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_after_redrive["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # Exhausting MAX_MEETING_REPLACEMENTS on index 0 must NOT allow duplicate index 1 to bypass the cap.
    snaps_exhausted = dict(snaps_after_redrive)
    op_r2 = _PrefixedOpener("m-r2")
    t_r2 = MeetingTriggers(
        config=MeetingTriggerConfig(),
        opener=op_r2,
        reader=_reader({
            m1_id: {"status": "dead_letter", "recovery_exhausted": True},
            m2_id: {"status": "dead_letter", "recovery_exhausted": True},
        }),
        now=lambda: at_weekday(6),
    )
    rec_r2 = run(t_r2, packet=_dup_packet("p-dup"), snapshots=snaps_exhausted)
    assert len(op_r2.calls) == 1 and op_r2.calls[0]["idempotency_key"] == f"{m1_key}:retry-2"
    m3_id = rec_r2["convened"][0]["meeting_id"]
    snaps_exhausted.update(_snap(pkt, rec_r2, snap_id="p-dup-r2"))
    op_cap = Opener()
    t_cap = MeetingTriggers(
        config=MeetingTriggerConfig(),
        opener=op_cap,
        reader=_reader({
            m1_id: {"status": "dead_letter", "recovery_exhausted": True},
            m2_id: {"status": "dead_letter", "recovery_exhausted": True},
            m3_id: {"status": "dead_letter", "recovery_exhausted": True},
        }),
        now=lambda: at_weekday(6),
    )
    rec_cap = run(t_cap, packet=_dup_packet("p-dup"), snapshots=snaps_exhausted)
    assert len(op_cap.calls) == 0 and rec_cap["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_cap["requests"]] == [
        ("meeting_refused", "replacement_budget_spent"),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # 4. Legitimately refused request (never opened) retries cleanly once budget recovers, still opening only once.
    pkt_ref = _dup_packet("p-dup-ref")
    op_fail = Opener(refuse="meeting_budget_exhausted")
    rec_fail = run(triggers(op_fail, day=at_weekday(6)), packet=pkt_ref)
    assert rec_fail["convened"] == []
    op_recover = Opener()
    rec_recover = run(
        triggers(op_recover, day=at_weekday(6)),
        packet=_dup_packet("p-dup-ref"),
        snapshots=_snap(pkt_ref, rec_fail),
    )
    assert len(op_recover.calls) == 1
    assert [(r["status"], r.get("reason")) for r in rec_recover["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "duplicate_consult_request"),
    ]

    # 5. Distinct request in the same packet is NOT suppressed on replay when earlier duplicate is already_convened.
    extra = ({"kind": "consult_request", "reason": "r2", "parameters": {"meeting_type": "MT-2", "question": "Different Q?"}},)
    pkt_mix = _dup_packet("p-dup-distinct", extra_proposals=extra)
    op_m1 = Opener()
    rec_m1 = run(triggers(op_m1, day=at_weekday(6), max_meetings_per_cycle=1), packet=pkt_mix)
    assert len(op_m1.calls) == 1
    assert [(r["status"], r.get("reason")) for r in rec_m1["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "cycle_meeting_budget_spent"),
    ]
    snaps_m = _snap(pkt_mix, rec_m1, snap_id="p-dup-distinct-1")
    op_m2 = Opener()
    rec_m2 = run(
        triggers(op_m2, day=at_weekday(6), max_meetings_per_cycle=1),
        packet=_dup_packet("p-dup-distinct", extra_proposals=extra),
        snapshots=snaps_m,
    )
    assert len(op_m2.calls) == 1 and op_m2.calls[0]["topic"] == "Different Q?"
    assert [(r["status"], r.get("reason")) for r in rec_m2["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_opened", None),
    ]
    snaps_m.update(_snap(pkt_mix, rec_m2, snap_id="p-dup-distinct-2"))
    op_m3 = Opener()
    rec_m3 = run(
        triggers(op_m3, day=at_weekday(6), max_meetings_per_cycle=1),
        packet=_dup_packet("p-dup-distinct", extra_proposals=extra),
        snapshots=snaps_m,
    )
    assert len(op_m3.calls) == 0 and rec_m3["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_m3["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]


def test_distinct_target_or_evidence_consult_requests_with_same_question_are_preserved():
    question = "Does the submitted note meet its original baseline criterion?"
    tid_a = "rt-action-independent-baseline-a"
    tid_b = "rt-action-independent-baseline-b"
    ref_a = f"facts:meeting_action_result:{tid_a}"
    ref_b = f"facts:meeting_action_result:{tid_b}"
    case_files = _work_case_file([
        {"ticket_id": tid_a, "meeting_type": "MT-2", "subject_ref": "persona:persona-b", "state": "submitted"},
        {"ticket_id": tid_b, "meeting_type": "MT-2", "subject_ref": "persona:persona-b", "state": "submitted"},
    ])

    def _pkt(packet_id, proposals, extra_case_files=None):
        return {
            "packet_id": packet_id,
            "persona_cycle": {
                "case_files": extra_case_files or case_files,
                "output": {"proposals": proposals},
                "decisions": [{"kind": "consult_request", "status": "requires_owner_gate"} for _ in proposals],
            },
        }

    def _snap(pkt, rec, snap_id=None):
        return {
            snap_id or pkt["packet_id"]: {
                "packet_id": pkt["packet_id"],
                "tenant_id": "t1",
                "persona_ids": ["persona-b"],
                "persona_cycle": {
                    "case_files": pkt["persona_cycle"]["case_files"],
                    "output": pkt["persona_cycle"]["output"],
                    "meetings": rec,
                },
            }
        }

    def _prop(tid, refs=None):
        return {
            "kind": "consult_request",
            "reason": "Review submitted baseline note",
            "parameters": {"meeting_type": "MT-2", "question": question, "continue_ticket_id": tid},
            "case_file_item_ids": [f"facts:meeting_action_result:{tid}"] if refs is None else list(refs),
        }

    # 1. Two distinct tickets in the same series with the exact same question must BOTH open.
    two_props = [_prop(tid_a), _prop(tid_b)]
    op1 = Opener()
    t1 = triggers(op1, day=at_weekday(6))
    pkt1 = _pkt("p-two-tickets", two_props)
    rec1 = run(t1, packet=pkt1)
    assert len(op1.calls) == 2
    assert [c["subject_ref"] for c in op1.calls] == ["persona:persona-b", "persona:persona-b"]
    assert [c["evidence_refs"] for c in op1.calls] == [[ref_a], [ref_b]]
    assert [(r["status"], r.get("reason"), r.get("bound_series")) for r in rec1["requests"]] == [
        ("meeting_opened", None, {"meeting_type": "MT-2", "subject_ref": "persona:persona-b"}),
        ("meeting_opened", None, {"meeting_type": "MT-2", "subject_ref": "persona:persona-b"}),
    ]

    # Same-instance replay: 0 additional opener calls, both already_convened.
    rec1_same = run(t1, packet=_pkt("p-two-tickets", two_props))
    assert len(op1.calls) == 2 and rec1_same["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec1_same["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "already_convened"),
    ]

    # Restart/fresh-instance + retained snapshot replay: 0 opener calls, both already_convened.
    snaps1 = _snap(pkt1, rec1)
    op1_restart = Opener()
    rec1_restart = run(triggers(op1_restart, day=at_weekday(6)), packet=_pkt("p-two-tickets", two_props), snapshots=snaps1)
    assert len(op1_restart.calls) == 0 and rec1_restart["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec1_restart["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "already_convened"),
    ]

    # Budget-capped first run must not misclassify the second distinct ticket as duplicate_consult_request.
    op_cap1 = Opener()
    pkt_cap = _pkt("p-two-tickets-cap", two_props)
    rec_cap1 = run(triggers(op_cap1, day=at_weekday(6), max_meetings_per_cycle=1), packet=pkt_cap)
    assert len(op_cap1.calls) == 1 and op_cap1.calls[0]["evidence_refs"] == [ref_a]
    assert [(r["status"], r.get("reason")) for r in rec_cap1["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "cycle_meeting_budget_spent"),
    ]
    snaps_cap = _snap(pkt_cap, rec_cap1, snap_id="p-two-tickets-cap-1")
    op_cap2 = Opener()
    rec_cap2 = run(
        triggers(op_cap2, day=at_weekday(6), max_meetings_per_cycle=1),
        packet=_pkt("p-two-tickets-cap", two_props),
        snapshots=snaps_cap,
    )
    assert len(op_cap2.calls) == 1 and op_cap2.calls[0]["evidence_refs"] == [ref_b]
    assert [(r["status"], r.get("reason")) for r in rec_cap2["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_opened", None),
    ]
    snaps_cap.update(_snap(pkt_cap, rec_cap2, snap_id="p-two-tickets-cap-2"))
    op_cap3 = Opener()
    rec_cap3 = run(
        triggers(op_cap3, day=at_weekday(6), max_meetings_per_cycle=1),
        packet=_pkt("p-two-tickets-cap", two_props),
        snapshots=snaps_cap,
    )
    assert len(op_cap3.calls) == 0 and rec_cap3["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_cap3["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "already_convened"),
    ]

    # 2. Even when both proposals cite both refs, distinct continue_ticket_id targets both open;
    #    likewise non-continuation requests with identical question but distinct permitted refs both open.
    shared_refs_props = [_prop(tid_a, refs=[ref_a, ref_b]), _prop(tid_b, refs=[ref_a, ref_b])]
    op_shared = Opener()
    rec_shared = run(triggers(op_shared, day=at_weekday(6)), packet=_pkt("p-shared-refs", shared_refs_props))
    assert len(op_shared.calls) == 2
    assert [r["status"] for r in rec_shared["requests"]] == ["meeting_opened", "meeting_opened"]

    bg_distinct_props = [
        {"kind": "consult_request", "reason": "r", "parameters": {"meeting_type": "MT-2", "question": question},
         "case_file_item_ids": [ref_a]},
        {"kind": "consult_request", "reason": "r", "parameters": {"meeting_type": "MT-2", "question": question},
         "case_file_item_ids": [ref_b]},
    ]
    op_bg = Opener()
    rec_bg = run(triggers(op_bg, day=at_weekday(6)), packet=_pkt("p-bg-distinct", bg_distinct_props))
    assert len(op_bg.calls) == 2
    assert [c["evidence_refs"] for c in op_bg.calls] == [[ref_a], [ref_b]]
    assert [r["status"] for r in rec_bg["requests"]] == ["meeting_opened", "meeting_opened"]

    # 3. True identical duplicate alongside a distinct ticket still deduplicates, replays idempotently,
    #    redrives once on dead-letter, and honors replacement_budget_spent without suppressing ticket B.
    mixed_props = [_prop(tid_a), _prop(tid_a), _prop(tid_b)]
    op_mix = Opener()
    t_mix = triggers(op_mix, day=at_weekday(6))
    pkt_mix = _pkt("p-dup-and-distinct-ticket", mixed_props)
    rec_mix = run(t_mix, packet=pkt_mix)
    assert len(op_mix.calls) == 2
    assert [c["evidence_refs"] for c in op_mix.calls] == [[ref_a], [ref_b]]
    assert [(r["status"], r.get("reason")) for r in rec_mix["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_opened", None),
    ]

    # Same-instance & restart replay: 0 opener calls.
    rec_mix_same = run(t_mix, packet=_pkt("p-dup-and-distinct-ticket", mixed_props))
    assert len(op_mix.calls) == 2 and rec_mix_same["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_mix_same["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]
    snaps_mix = _snap(pkt_mix, rec_mix)
    op_mix_restart = Opener()
    rec_mix_restart = run(
        triggers(op_mix_restart, day=at_weekday(6)),
        packet=_pkt("p-dup-and-distinct-ticket", mixed_props),
        snapshots=snaps_mix,
    )
    assert len(op_mix_restart.calls) == 0 and rec_mix_restart["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_mix_restart["requests"]] == [
        ("meeting_refused", "already_convened"),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]

    # Dead-letter redrive on ticket A (m_a) while ticket B (m_b) stays healthy:
    # retries ticket A under :retry-1, keeps duplicate refused, keeps ticket B already_convened,
    # and enforces MAX_MEETING_REPLACEMENTS cap on ticket A without letting index 1 bypass it.
    class _PrefixedOpener:
        def __init__(self, prefix):
            self.prefix, self.calls = prefix, []

        def __call__(self, **kw):
            self.calls.append(kw)
            return {"meeting_id": f"{self.prefix}-{len(self.calls)}", "status": "convened"}

    m_a1 = rec_mix["convened"][0]["meeting_id"]
    m_a_key = rec_mix["convened"][0]["idempotency_key"]
    m_b1 = rec_mix["convened"][1]["meeting_id"]
    op_r1 = _PrefixedOpener("m-ta-r1")
    rec_r1 = run(
        MeetingTriggers(
            config=MeetingTriggerConfig(),
            opener=op_r1,
            reader=_reader({
                m_a1: {"status": "dead_letter", "recovery_exhausted": True},
                m_b1: {"status": "completed"},
            }),
            now=lambda: at_weekday(6),
        ),
        packet=_pkt("p-dup-and-distinct-ticket", mixed_props),
        snapshots=snaps_mix,
    )
    assert len(op_r1.calls) == 1
    assert op_r1.calls[0]["idempotency_key"] == f"{m_a_key}:retry-1"
    assert op_r1.calls[0]["evidence_refs"] == [ref_a]
    assert [(r["status"], r.get("reason")) for r in rec_r1["requests"]] == [
        ("meeting_opened", None),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]
    m_a2 = rec_r1["convened"][0]["meeting_id"]
    snaps_mix.update(_snap(pkt_mix, rec_r1, snap_id="p-dup-and-distinct-r1"))

    op_r2 = _PrefixedOpener("m-ta-r2")
    rec_r2 = run(
        MeetingTriggers(
            config=MeetingTriggerConfig(),
            opener=op_r2,
            reader=_reader({
                m_a1: {"status": "dead_letter", "recovery_exhausted": True},
                m_a2: {"status": "dead_letter", "recovery_exhausted": True},
                m_b1: {"status": "completed"},
            }),
            now=lambda: at_weekday(6),
        ),
        packet=_pkt("p-dup-and-distinct-ticket", mixed_props),
        snapshots=snaps_mix,
    )
    assert len(op_r2.calls) == 1 and op_r2.calls[0]["idempotency_key"] == f"{m_a_key}:retry-2"
    m_a3 = rec_r2["convened"][0]["meeting_id"]
    snaps_mix.update(_snap(pkt_mix, rec_r2, snap_id="p-dup-and-distinct-r2"))

    op_exhausted = Opener()
    rec_exhausted = run(
        MeetingTriggers(
            config=MeetingTriggerConfig(),
            opener=op_exhausted,
            reader=_reader({
                m_a1: {"status": "dead_letter", "recovery_exhausted": True},
                m_a2: {"status": "dead_letter", "recovery_exhausted": True},
                m_a3: {"status": "dead_letter", "recovery_exhausted": True},
                m_b1: {"status": "completed"},
            }),
            now=lambda: at_weekday(6),
        ),
        packet=_pkt("p-dup-and-distinct-ticket", mixed_props),
        snapshots=snaps_mix,
    )
    assert len(op_exhausted.calls) == 0 and rec_exhausted["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_exhausted["requests"]] == [
        ("meeting_refused", "replacement_budget_spent"),
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "already_convened"),
    ]

    # 4. Out-of-order dead-letter redrive & cap: if index 0 transiently failed and index 1 opened m-ooo,
    #    replaying after index 1 dead-letters redrives index 1's :retry-N lineage (not fresh index 0)
    #    and blocks index 0 once index 1 exhausts MAX_MEETING_REPLACEMENTS.
    class _FailFirstForTicketA:
        def __init__(self):
            self.calls = []

        def __call__(self, **kw):
            self.calls.append(kw)
            if len(self.calls) == 1:
                err = RuntimeError("transient")
                err.status_code = 500
                raise err
            return {"meeting_id": f"m-ooo-ta-{len(self.calls)}", "status": "convened"}

    op_ooo = _FailFirstForTicketA()
    pkt_ooo = _pkt("p-ooo-dup-cap", mixed_props)
    rec_ooo = run(triggers(op_ooo, day=at_weekday(6)), packet=pkt_ooo)
    assert [(r["status"], r.get("reason")) for r in rec_ooo["requests"]] == [
        ("meeting_refused", "owner_http_500"),
        ("meeting_opened", None),
        ("meeting_opened", None),
    ]
    m_ooo_a1 = rec_ooo["convened"][0]["meeting_id"]
    m_ooo_a_key = rec_ooo["convened"][0]["idempotency_key"]
    m_ooo_b1 = rec_ooo["convened"][1]["meeting_id"]
    snaps_ooo = _snap(pkt_ooo, rec_ooo)

    op_ooo_r1 = _PrefixedOpener("m-ooo-r1")
    rec_ooo_r1 = run(
        MeetingTriggers(
            config=MeetingTriggerConfig(),
            opener=op_ooo_r1,
            reader=_reader({
                m_ooo_a1: {"status": "dead_letter", "recovery_exhausted": True},
                m_ooo_b1: {"status": "completed"},
            }),
            now=lambda: at_weekday(6),
        ),
        packet=_pkt("p-ooo-dup-cap", mixed_props),
        snapshots=snaps_ooo,
    )
    assert len(op_ooo_r1.calls) == 1 and op_ooo_r1.calls[0]["idempotency_key"] == f"{m_ooo_a_key}:retry-1"
    assert [(r["status"], r.get("reason")) for r in rec_ooo_r1["requests"]] == [
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_opened", None),
        ("meeting_refused", "already_convened"),
    ]
    m_ooo_a2 = rec_ooo_r1["convened"][0]["meeting_id"]
    snaps_ooo.update(_snap(pkt_ooo, rec_ooo_r1, snap_id="p-ooo-dup-cap-r1"))

    op_ooo_r2 = _PrefixedOpener("m-ooo-r2")
    rec_ooo_r2 = run(
        MeetingTriggers(
            config=MeetingTriggerConfig(),
            opener=op_ooo_r2,
            reader=_reader({
                m_ooo_a1: {"status": "dead_letter", "recovery_exhausted": True},
                m_ooo_a2: {"status": "dead_letter", "recovery_exhausted": True},
                m_ooo_b1: {"status": "completed"},
            }),
            now=lambda: at_weekday(6),
        ),
        packet=_pkt("p-ooo-dup-cap", mixed_props),
        snapshots=snaps_ooo,
    )
    assert len(op_ooo_r2.calls) == 1 and op_ooo_r2.calls[0]["idempotency_key"] == f"{m_ooo_a_key}:retry-2"
    m_ooo_a3 = rec_ooo_r2["convened"][0]["meeting_id"]
    snaps_ooo.update(_snap(pkt_ooo, rec_ooo_r2, snap_id="p-ooo-dup-cap-r2"))

    op_ooo_cap = Opener()
    rec_ooo_cap = run(
        MeetingTriggers(
            config=MeetingTriggerConfig(),
            opener=op_ooo_cap,
            reader=_reader({
                m_ooo_a1: {"status": "dead_letter", "recovery_exhausted": True},
                m_ooo_a2: {"status": "dead_letter", "recovery_exhausted": True},
                m_ooo_a3: {"status": "dead_letter", "recovery_exhausted": True},
                m_ooo_b1: {"status": "completed"},
            }),
            now=lambda: at_weekday(6),
        ),
        packet=_pkt("p-ooo-dup-cap", mixed_props),
        snapshots=snaps_ooo,
    )
    assert len(op_ooo_cap.calls) == 0 and rec_ooo_cap["convened"] == []
    assert [(r["status"], r.get("reason")) for r in rec_ooo_cap["requests"]] == [
        ("meeting_refused", "duplicate_consult_request"),
        ("meeting_refused", "replacement_budget_spent"),
        ("meeting_refused", "already_convened"),
    ]


@pytest.mark.parametrize("params_extra", [
    {"continue_ticket_id": "rt-action-ac71eba28b4007b1941a4c4adceab910"},
    {"continue_series": True},
    {"meeting_type": "MT-2", "continue_ticket_id": "rt-action-ac71eba28b4007b1941a4c4adceab910"},
    {"meeting_type": "MT-2", "continue_series": True},
    {"meeting_type": "MT-2", "subject_ref": "persona:persona-b", "continue_series": True},
])
def test_explicit_continuation_binds_exact_original_series_deterministically(params_extra):
    tid = "rt-action-ac71eba28b4007b1941a4c4adceab910"
    pkt = proposal_packet({"question": "Review submitted rev1 baseline note", **params_extra})
    pkt["persona_cycle"]["case_files"] = _work_case_file([
        {"ticket_id": tid, "meeting_type": "MT-2", "subject_ref": "persona:persona-b", "state": "submitted"},
    ])
    pkt["persona_cycle"]["output"]["proposals"][0]["case_file_item_ids"] = [f"facts:meeting_action_result:{tid}"]
    op = Opener()
    rec = run(triggers(op, day=at_weekday(6)), packet=pkt)
    assert len(op.calls) == 1
    assert op.calls[0]["meeting_type"] == "MT-2"
    assert op.calls[0]["subject_ref"] == "persona:persona-b"
    assert op.calls[0]["evidence_refs"] == [f"facts:meeting_action_result:{tid}"]
    assert rec["requests"][0]["bound_series"] == {"meeting_type": "MT-2", "subject_ref": "persona:persona-b"}


def test_background_citation_and_independent_question_do_not_guess_or_bind_series():
    tid = "rt-action-ac71eba28b4007b1941a4c4adceab910"
    # Background citation: cites prior result without continue_ticket_id / continue_series / subject_ref.
    # Even if question prose mentions the ticket, subject_ref is NOT guessed from prose.
    pkt_bg = proposal_packet({"meeting_type": "MT-2", "question": f"Using {tid} as background, test new stop rule?"})
    pkt_bg["persona_cycle"]["case_files"] = _work_case_file([
        {"ticket_id": tid, "meeting_type": "MT-2", "subject_ref": "persona:persona-b"},
    ])
    pkt_bg["persona_cycle"]["output"]["proposals"][0]["case_file_item_ids"] = [f"facts:meeting_action_result:{tid}"]
    op_bg = Opener()
    rec_bg = run(triggers(op_bg, day=at_weekday(6)), packet=pkt_bg)
    assert len(op_bg.calls) == 1
    assert op_bg.calls[0]["subject_ref"] is None
    assert op_bg.calls[0]["evidence_refs"] == [f"facts:meeting_action_result:{tid}"]
    assert "bound_series" not in rec_bg["requests"][0]

    # Independent ad hoc question without any work citation.
    op_ind = Opener()
    pkt_ind = proposal_packet({"meeting_type": "MT-2", "question": "Which risk method deserves independent study?"})
    rec_ind = run(triggers(op_ind, day=at_weekday(6)), packet=pkt_ind)
    assert len(op_ind.calls) == 1 and op_ind.calls[0]["subject_ref"] is None
    assert "evidence_refs" not in op_ind.calls[0] and rec_ind["requests"][0]["status"] == "meeting_opened"


@pytest.mark.parametrize("params,cited_ids,case_entries,expected_reason", [
    # Conflicting meeting_type vs cited original
    ({"meeting_type": "MT-1", "question": "q", "continue_ticket_id": "rt-1"},
     ["facts:meeting_action_result:rt-1"],
     [{"ticket_id": "rt-1", "meeting_type": "MT-2", "subject_ref": "persona:persona-b"}],
     "continuation_target_conflict"),
    # Conflicting subject_ref vs cited original
    ({"meeting_type": "MT-2", "subject_ref": "pool:persona-b", "question": "q", "continue_ticket_id": "rt-1"},
     ["facts:meeting_action_result:rt-1"],
     [{"ticket_id": "rt-1", "meeting_type": "MT-2", "subject_ref": "persona:persona-b"}],
     "continuation_target_conflict"),
    # continue_series=False conflicts with continue_ticket_id
    ({"meeting_type": "MT-2", "question": "q", "continue_ticket_id": "rt-1", "continue_series": False},
     ["facts:meeting_action_result:rt-1"],
     [{"ticket_id": "rt-1", "meeting_type": "MT-2", "subject_ref": "persona:persona-b"}],
     "continuation_target_conflict"),
    # Uncited target ticket refused
    ({"meeting_type": "MT-2", "question": "q", "continue_ticket_id": "rt-uncited"},
     [],
     [{"ticket_id": "rt-uncited", "meeting_type": "MT-2", "subject_ref": "persona:persona-b"}],
     "continuation_target_not_cited_or_permitted"),
    # Cross-tenant target ticket refused
    ({"meeting_type": "MT-2", "question": "q", "continue_ticket_id": "rt-foreign"},
     ["facts:meeting_action_result:rt-foreign"],
     [{"ticket_id": "rt-foreign", "meeting_type": "MT-2", "subject_ref": "persona:persona-b", "tenant_id": "t-other"}],
     "continuation_target_not_cited_or_permitted"),
    # Ambiguous continue_series=True citing two tickets from different series
    ({"question": "q", "continue_series": True},
     ["facts:meeting_action_result:rt-1", "facts:meeting_action_result:rt-2"],
     [{"ticket_id": "rt-1", "meeting_type": "MT-2", "subject_ref": "persona:persona-b"},
      {"ticket_id": "rt-2", "meeting_type": "MT-1", "subject_ref": "pool:persona-b"}],
     "continuation_target_ambiguous"),
    # Missing stable series on cited original
    ({"question": "q", "continue_ticket_id": "rt-noseries"},
     ["facts:meeting_action_result:rt-noseries"],
     [{"ticket_id": "rt-noseries", "meeting_type": "MT-2", "subject_ref": "week:2026-W49"}],
     "continuation_series_unavailable"),
])
def test_continuation_conflicts_ambiguity_and_foreign_targets_refuse_fail_closed(
    params, cited_ids, case_entries, expected_reason
):
    pkt = proposal_packet(params)
    pkt["persona_cycle"]["case_files"] = _work_case_file(case_entries)
    pkt["persona_cycle"]["output"]["proposals"][0]["case_file_item_ids"] = cited_ids
    op = Opener()
    rec = run(triggers(op, day=at_weekday(6)), packet=pkt)
    assert not op.calls
    assert rec["requests"][0]["status"] == "meeting_refused"
    assert rec["requests"][0]["reason"] == expected_reason
    assert pkt["persona_cycle"]["decisions"][0]["status"] == "meeting_refused"
    assert pkt["persona_cycle"]["decisions"][0]["reason"] == expected_reason


def test_persisted_voluntary_continuation_meeting_reads_submitted_original_revision_and_note(tmp_path, monkeypatch):
    """End-to-end persisted proof (reproducer shape): ordinary registered PersonaToolBroker ->
    output_from_tool_record -> MeetingTriggers -> persisted ConsultationStore -> reloaded store ->
    meeting_outputs.read_meeting_actions verifies exact submitted revision and Research note body."""
    import sys
    from pathlib import Path
    from services.knowledge import case_file
    from services.consultation import meetings, meeting_outputs
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore
    from services.persona.persona_cycle_controller import _action_case_file, output_from_tool_record

    adapter_dir = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    from test_persona_tool_broker import ALPHA, env as broker_env, call as broker_call, register as broker_register

    person = {"persona_id": ALPHA, "tenant_id": "tenant-a", "lifecycle_state": "paper_owner"}
    subject = f"persona:{ALPHA}"
    tid = "rt-action-ac71eba28b4007b1941a4c4adceab910"
    nid = "note-action-e9828a0f33fb33dedea2861719268a51"
    note_body = "The measured window covers six observations out of twenty."
    note_digest = "a" * 64
    submitted_ticket = {
        "ticket_id": tid,
        "action_id": tid,
        "tenant_id": "tenant-a",
        "owner": person["persona_id"],
        "revision": 1,
        "action_state": "submitted",
        "required_actor": "consultation-svc",
        "meeting_action": {
            "meeting_id": "mtg-e585f6a827ede4d4",
            "meeting_type": "MT-2",
            "subject_ref": subject,
            "source_action_id": "mtg-e585f6a827ede4d4-baseline-health-note",
            "assignee_kind": "persona",
            "deliverable": "One read-only research_note covering baseline lookup and pool health.",
            "acceptance_criterion": "Baseline lookup and pool version health verified.",
            "next_review": f"Next MT-2 optimisation review for {person['persona_id']}",
        },
        "evidence_refs": [{"kind": "research_note", "artifact_id": nid, "checksum": note_digest}],
    }
    saved_note = {
        "note_id": nid,
        "tenant_id": "tenant-a",
        "title": "Baseline lookup note",
        "body": note_body,
        "source_refs": ["facts:strategy_pool:p@6"],
        "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid, "actor_id": "persona-pool-cycle"},
        "_meeting_digest": note_digest,
    }
    observe_row = {
        "ticket_id": tid,
        "revision": 1,
        "state": "submitted",
        "review_status": "submitted",
        "accepted": False,
        "owner": person["persona_id"],
        "assignee": person["persona_id"],
        "assignee_kind": "persona",
        "meeting_id": "mtg-e585f6a827ede4d4",
        "meeting_type": "MT-2",
        "subject_ref": subject,
        "deliverable": submitted_ticket["meeting_action"]["deliverable"],
        "next_review": submitted_ticket["meeting_action"]["next_review"],
        "evidence_refs": [{"kind": "research_note", "artifact_id": nid, "checksum": note_digest, "excerpt": note_body}],
    }
    observe = {"meeting_actions": {"runnable": [], "verified_results": [observe_row]}}
    case = _action_case_file({"groups": {"facts": {"items": [], "status": "empty"}}, "budgets": {}}, observe)
    anchor = f"facts:meeting_action_result:{tid}"
    # Verify Observe/CaseFile surfaces original meeting_type, subject_ref, and submitted-vs-adopted state
    case_item = next(i for i in case["groups"]["facts"]["items"] if i["item_id"] == anchor)
    assert case_item["subject_fields"]["meeting_type"] == "MT-2"
    assert case_item["subject_fields"]["subject_ref"] == subject
    assert case_item["subject_fields"]["accepted"] is False
    assert case_item["subject_fields"]["awaiting_chair_review"] is True

    monkeypatch.setattr(case_file.Owners, "from_env", staticmethod(lambda *a, **kw: case_file.Owners()))
    monkeypatch.setenv("PANTHEON_RESEARCH_API_URL", "http://research.local")
    monkeypatch.setenv("CONSULTATION_RESEARCH_SERVICE_TOKEN", "tok-test")
    calls = []

    def research_http(method, url, headers=None, body=None):
        calls.append((method, url))
        if "/api/research/tickets?" in url:
            if "action_state=submitted" in url and f"subject_ref={subject.replace(':', '%3A')}" in url:
                return 200, {"data": [submitted_ticket], "page_info": {"has_more": False, "next_page_token": None}}
            return 200, {"data": [], "page_info": {"has_more": False, "next_page_token": None}}
        if url.endswith(f"/api/research/notes/{nid}"):
            return 200, saved_note
        if url.endswith(f"/api/research/tickets/{submitted_ticket['ticket_id']}"):
            return 200, submitted_ticket
        return 404, {"detail": "not_found"}

    def brokered_packet(packet_id, proposal):
        broker, _, _ = broker_env.__wrapped__()
        run_ref = broker_register(broker)
        assert broker_call(broker, "persona_memory_recall", {"query": "prior research"}).status_code == 200
        assert broker_call(broker, "persona_proposal_submit", proposal).status_code == 200
        out, _ = output_from_tool_record(broker.run_record(run_ref), ALPHA, run_ref)
        return {
            "packet_id": packet_id,
            "tenant_id": "tenant-a",
            "persona_ids": [ALPHA],
            "persona_cycle": {
                "output": out.model_dump(mode="json"),
                "case_files": {case["case_file_id"]: case},
                "decisions": [{"kind": "consult_request", "status": "requires_owner_gate"}],
            },
        }

    store = ConsultationStore(str(tmp_path / "meetings"))
    wf = WorkflowStateStore(tmp_path / "workflow.sqlite3")
    opened = []

    def open_case(**body):
        opened.append(body)
        row, _ = meetings.convene_persona_meeting(store=store, workflow_state=wf, tenant_id="tenant-a", payload=body)
        return row

    # 1. Explicit continuation (omitting subject_ref) via real broker -> binds series, survives reload, reads rev1 + note!
    pkt_cont = brokered_packet("pkt-cont", {
        "kind": "consult_request",
        "reason": "Ask for peer review of our submitted rev1 baseline note.",
        "parameters": {
            "meeting_type": "MT-2",
            "question": "Does the submitted rev1 baseline note answer our original MT-2 question?",
            "continue_ticket_id": tid,
        },
        "case_file_item_ids": [anchor],
        "evidence_refs": [],
    })
    rec = run(triggers(open_case, day=at_weekday(6)), persona=person, observe=observe, packet=pkt_cont,
              enrolled=(ALPHA, "persona-beta"))
    assert rec["requests"][0]["status"] == "meeting_opened"
    mid = rec["requests"][0]["meeting_id"]
    reloaded = ConsultationStore(str(tmp_path / "meetings")).get_meeting(mid)
    assert reloaded["meeting_series"] == {"meeting_type": "MT-2", "subject_ref": subject}
    intake = meeting_outputs.read_meeting_actions(reloaded, transport=research_http)
    # The explicitly named original is read first and by name (one extra owner call over the 3 lanes
    # plus its note); the named item leads the first-round intake.
    assert intake["status"] == "ok" and len(calls) == 5
    assert calls[0][1].endswith("/api/research/tickets/" + tid)
    assert intake["items"][0]["action_id"] == tid and intake["named_original"]["status"] == "ok"
    assert any(r["action_id"] == tid and r["state"] == "submitted" and r["revision"] == 1
               and r.get("evidence_available") for r in intake["items"])
    assert any(e["action_id"] == tid and e["artifact_id"] == nid and e["status"] == "ok"
               and e["checksum"] == note_digest and (e.get("content") or {}).get("body") == note_body
               for e in intake.get("evidence", []))

    # 2. Background citation via real broker (no continue_ticket_id / continue_series, no subject_ref) stays unbound!
    calls.clear()
    pkt_bg = brokered_packet("pkt-bg", {
        "kind": "consult_request",
        "reason": "Ask a new question using the prior note as background only.",
        "parameters": {
            "meeting_type": "MT-2",
            "question": "Using the prior note as background, should we study a new stop rule?",
        },
        "case_file_item_ids": [anchor],
        "evidence_refs": [],
    })
    rec_bg = run(triggers(open_case, day=at_weekday(6)), persona=person, observe=observe, packet=pkt_bg,
                 enrolled=(ALPHA, "persona-beta"))
    reloaded_bg = ConsultationStore(str(tmp_path / "meetings")).get_meeting(rec_bg["requests"][0]["meeting_id"])
    assert reloaded_bg.get("meeting_series") is None
    bg_open = next(c for c in reversed(opened) if c["meeting_type"] == "MT-2")
    assert anchor in (bg_open.get("evidence_refs") or [])
    intake_bg = meeting_outputs.read_meeting_actions(reloaded_bg, transport=research_http)
    assert intake_bg["status"] == "unavailable" and intake_bg["reason"] == "stable_series_unavailable" and calls == []


def test_named_continuation_wire_carries_ticket_and_submission_revision():
    work = {"item_id": "facts:meeting_action_result:rt-1", "ticket_id": "rt-1",
            "meeting_type": "MT-2", "subject_ref": "persona:persona-b", "revision": 2}
    detail = {"ticket_id": "rt-1", "item_id": work["item_id"], "submission_revision": 2}
    assert mt._named_continuation_body(detail) == {"continue_ticket_id": "rt-1", "submission_revision": 2}
    # no revision visible, series continuation or background citation: existing body unchanged
    assert mt._named_continuation_body({"ticket_id": "rt-1", "item_id": "x"}) == {"continue_ticket_id": "rt-1"}
    assert mt._named_continuation_body({"ticket_ids": ["rt-1"]}) == {}
    assert mt._named_continuation_body(None) == {}
    # same question/ticket at a different submitted revision is a different substantive request
    sig = mt._consult_request_dedupe_sig
    assert sig("MT-2", "s", "q", detail, []) != sig("MT-2", "s", "q", {**detail, "submission_revision": 3}, [])
    assert mt._positive_int(0, True, "2", 3) == 3 and mt._positive_int(None) is None


def test_evidence_question_body_carries_only_explicit_question():
    from services.persona.meeting_triggers import _evidence_question_body

    assert _evidence_question_body({"question": "  Why   now? ", "topic": "Weekly title"}) == {
        "metadata": {"evidence_question": "Why now?"}}
    assert _evidence_question_body({"topic": "Weekly title"}) == {}
    assert _evidence_question_body({"question": 5}) == {}
    assert len(_evidence_question_body({"question": "x" * 900})["metadata"]["evidence_question"]) == 500
