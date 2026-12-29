from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from acceptance import persona_day as pd

PID = "persona-a"
NOW = datetime(2026, 11, 17, 11, 30, tzinfo=timezone.utc)  # after the 10:00Z cycle -> cycle day 2026-11-17
RUN_MS = int(datetime(2026, 11, 17, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)


def packet(**cycle):
    base = {"phase": "terminal", "failure_reason": None,
            "tool_use": {"memory_recall_ok": 2, "proposals_recorded": 1},
            "output": {"proposals": [{"kind": "no_action", "case_file_item_ids": ["i1"]}]}}
    base.update(cycle)
    return {"packet_id": "p1", "persona_ids": [PID], "producer": {"cron_run_at_ms": RUN_MS},
            "updated_at": "2026-11-17T10:05:00Z", "persona_cycle": base,
            "pool_autonomy": {"status": "completed"}}


def day(state="paper_owner", jobs=1, packets=()):
    return pd.evaluate_persona_day(PID, lifecycle_state=state, cron_jobs=jobs, packets=list(packets), now=NOW)


def status(result):
    return {c["name"]: c["status"] for c in result["preconditions"]}


def test_not_enrolled_governance_loop_fails_at_lifecycle():
    r = day(state="research_only", jobs=0)
    assert not r["passed"] and r["first_failed_precondition"] == "lifecycle_paper_owner"
    assert status(r)["terminal_packet_today"] == "failed"


def test_enrolled_but_harness_not_initialised():
    r = day(packets=[packet(failure_reason="harness_unavailable:no_active_version",
                            tool_use={}, output=None)])
    assert r["first_failed_precondition"] == "terminal_packet_today"
    assert status(r)["memory_read_via_broker"] == "failed"
    assert status(r)["lifecycle_paper_owner"] == "passed"


def test_cycle_completed():
    r = day(packets=[packet()])
    assert r["passed"] and r["first_failed_precondition"] is None
    assert all(c["status"] == "passed" and c["evidence_ref"] for c in r["preconditions"])


def test_missing_citation_and_pool_failure_are_named():
    bad = packet(output={"proposals": [{"kind": "no_action"}]})
    assert day(packets=[bad])["first_failed_precondition"] == "proposal_recorded_with_citations"
    bad = packet()
    bad["pool_autonomy"] = {"status": "failed", "reason": "x"}
    assert day(packets=[bad])["first_failed_precondition"] == "pool_cycle_ok"


def test_two_cron_jobs_fail_and_yesterdays_packet_does_not_count():
    assert day(jobs=2, packets=[packet()])["first_failed_precondition"] == "daily_cycle_cron_job"
    old = packet()
    old["producer"]["cron_run_at_ms"] -= 86400_000
    assert day(packets=[old])["first_failed_precondition"] == "terminal_packet_today"


def test_consultation_flag_and_secret_free_output():
    r = pd.evaluate_persona_day(PID, lifecycle_state="paper_owner", cron_jobs=1, packets=[packet()], now=NOW,
                                consultations=[{"at": "2026-11-01T00:00:00Z"}])
    assert r["no_consultation_in_7_days"] and r["passed"]
    r = pd.evaluate_persona_day(PID, lifecycle_state="paper_owner", cron_jobs=1, packets=[packet()], now=NOW,
                                consultations=[{"at": "2026-11-15T00:00:00Z"}])
    assert not r["no_consultation_in_7_days"]


def test_run_aggregates_and_is_get_only():
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/personas?"):
            return {"items": [row(PID, "research_only")]}
        raise AssertionError(path)

    report = pd.run(fetch, NOW)
    assert report["verdict"] == "failed" and seen == ["/bff/personas?page_size=200"]
    assert pd.aggregate([])["verdict"] == "failed"


def test_tool_use_survives_packet_store_compaction():
    from services.persona.cron_ooda_closure import bound_packet_payload
    packet = {"persona_cycle": {"tool_use": {"memory_recall_ok": 1, "proposals_recorded": 2},
                                "observe_bundle": {"quarter_equity_observations": list(range(5000))}}}
    out = bound_packet_payload(packet)
    assert out["persona_cycle"]["tool_use"] == {"memory_recall_ok": 1, "proposals_recorded": 2}
    assert len(json.dumps(out["persona_cycle"]["tool_use"])) < 200


def test_cycle_day_is_utc_and_late_run_is_harmless():
    early = datetime(2026, 11, 17, 6, 30, tzinfo=timezone.utc)
    assert pd.cycle_day(early) == "2026-11-16"            # before the window ends: previous cycle
    assert pd.cycle_day(datetime(2026, 11, 17, 10, 44, tzinfo=timezone.utc)) == "2026-11-16"
    for h in (10, 11, 15, 23):                              # 10:45Z.. end of day: same cycle day
        assert pd.cycle_day(datetime(2026, 11, 17, h, 45, tzinfo=timezone.utc)) == "2026-11-17"
    r = day(packets=[packet()])
    assert r["cycle_day"] == "2026-11-17" and r["cycle_due_at_utc"] == "2026-11-17T10:00:00+00:00"
    late = pd.evaluate_persona_day(PID, lifecycle_state="paper_owner", cron_jobs=1, packets=[packet()],
                                   now=datetime(2026, 11, 17, 22, 0, tzinfo=timezone.utc))
    assert late["passed"] and late["cycle_day"] == "2026-11-17"
    at_0630 = pd.evaluate_persona_day(PID, lifecycle_state="paper_owner", cron_jobs=1, packets=[packet()], now=early)
    assert at_0630["cycle_day"] == "2026-11-16" and not at_0630["passed"]
    assert pd.aggregate([r])["cycle_day"] == "2026-11-17"


@pytest.mark.parametrize("stamp, expected", [
    ("2026-11-27T10:44+00:00", "2026-11-26"),
    ("2026-11-27T10:45+00:00", "2026-11-27"),
    ("2026-11-28T11:42+00:00", "2026-11-27"),  # Saturday, run 46141040434
    ("2026-12-13T09:00+00:00", "2026-12-11"),
    ("2026-12-13T11:30+00:00", "2026-12-11"),
    ("2026-12-14T00:40+00:00", "2026-12-11"),  # Monday, run 49186538030
    ("2026-12-14T10:44+00:00", "2026-12-11"),
    ("2026-12-14T10:45+00:00", "2026-12-14"),
    ("2026-12-13T23:45-11:00", "2026-12-14"),  # same instant, still Sunday locally
    ("2026-12-14T18:45+08:00", "2026-12-14"),
])
def test_latest_settled_weekday_cycle(stamp, expected):
    now = datetime.fromisoformat(stamp)
    pkt = packet()
    run = datetime.fromisoformat(f"{expected}T10:01+00:00")
    pkt["producer"]["cron_run_at_ms"] = int(run.timestamp() * 1000)
    result = pd.evaluate_persona_day(PID, lifecycle_state="paper_owner", cron_jobs=None, packets=[pkt], now=now)
    assert pd.cycle_day(now) == expected
    assert result["passed"] and result["trading_day"] == expected
    for report in (result, pd.aggregate([result])):
        assert report["cycle_day"] == expected
        assert report["cycle_due_at_utc"] == f"{expected}T10:00:00+00:00"


def test_weekday_market_closures_still_require_a_cron_packet():
    from services.control_plane.cron.workflows import PERSONA_DAILY_CYCLE_WORKFLOW
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    assert PERSONA_DAILY_CYCLE_WORKFLOW.schedule == "0 10 * * 1-5"
    # Friday's emergency closure and Monday's holiday both have scheduled cycles.
    for day in ("2026-10-23", "2026-10-26"):
        calendar = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=day)
        assert day in calendar["holidays"]
    friday = packet()
    friday["producer"]["cron_run_at_ms"] = int(datetime.fromisoformat("2026-10-23T10:01+00:00").timestamp() * 1000)
    before = datetime(2026, 10, 26, 10, 44, tzinfo=timezone.utc)
    assert pd.cycle_day(before) == "2026-10-23"
    result = pd.evaluate_persona_day(PID, lifecycle_state="paper_owner", cron_jobs=None,
                                     packets=[friday], now=before.replace(minute=45))
    assert result["cycle_day"] == "2026-10-26"
    assert result["cycle_due_at_utc"] == "2026-10-26T10:00:00+00:00"
    assert not result["passed"] and result["first_failed_precondition"] == "daily_cycle_cron_job"
    assert pd.aggregate([result])["verdict"] == "failed"


def _env(monkeypatch, **kw):
    for k in ("ACCEPTANCE_BFF_URL", "ACCEPTANCE_VIEWER_CLIENT_ID", "ACCEPTANCE_VIEWER_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for k, v in kw.items():
        monkeypatch.setenv(k, v)


def test_missing_credential_is_failed_not_skipped(monkeypatch, capsys):
    _env(monkeypatch, ACCEPTANCE_BFF_URL="https://bff.example")
    assert pd.main() == 1
    assert json.loads(capsys.readouterr().out) == {"verdict": "failed", "reason": "credential_missing:viewer_client"}


def test_auth_and_read_failures_carry_http_status(monkeypatch, capsys):
    import urllib.error
    _env(monkeypatch, ACCEPTANCE_BFF_URL="https://bff.example", ACCEPTANCE_VIEWER_CLIENT_ID="v",
         ACCEPTANCE_VIEWER_CLIENT_SECRET="SECRET-VALUE")

    def boom(code):
        def opener(request, timeout=0):
            raise urllib.error.HTTPError(request.full_url, code, "x", {}, None)
        return opener
    monkeypatch.setattr(pd.urllib.request, "urlopen", boom(401))
    assert pd.main() == 1
    out = capsys.readouterr().out
    assert json.loads(out)["reason"] == "auth_failed:401" and "SECRET-VALUE" not in out

    class Resp:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return self.body
    calls = []

    def opener(request, timeout=0):
        calls.append((request.get_method(), request.full_url))
        if request.get_method() == "POST":
            return Resp(b'{"access_token": "TOKEN-VALUE"}')
        assert request.headers["Authorization"] == "Bearer TOKEN-VALUE"
        raise urllib.error.HTTPError(request.full_url, 503, "x", {}, None)
    monkeypatch.setattr(pd.urllib.request, "urlopen", opener)
    assert pd.main() == 1
    out = capsys.readouterr().out
    assert json.loads(out)["reason"] == "read_failed:503" and "TOKEN-VALUE" not in out
    assert [m for m, _ in calls] == ["POST", "GET"]


TRADING = ["persona-2448c7053e33ea48da47", "persona-ee7112a829d38b9135ac", "persona-6507750312870d03a241"]
BASELINE = "persona-d64835a203ce276b8fbb"


def row(pid, owner_state, state=None, tenant="tenant-dev", **kw):
    """Reduced BFF /bff/personas row: only the fields the probe reads, no credential."""
    r = {"id": pid, "name": kw.pop("name", pid), "mandate": kw.pop("mandate", ""), "state": state or owner_state,
         "ownerLifecycleState": owner_state, "tenantId": tenant}
    r.update(kw)
    return r


def _hosted_1118():
    """The 2026-11-18 hosted persona list: 177 rows, read-only capture reduced to the fields the probe reads, with
    owner facts (ownerLifecycleState/tenantId) populated from persona.personas (see fixture owner_fact_note)."""
    import pathlib
    fx = pathlib.Path(__file__).parent / "fixtures" / "hosted_persona_day_20261118.json"
    return json.loads(fx.read_text())["list_rows"]


def test_hosted_fixture_is_the_177_row_capture_and_selects_only_trading():
    items = _hosted_1118()
    assert len(items) == 177
    assert {x["id"] for x in pd.daily_cycle_personas(items)} == set(TRADING)


def test_probe_set_equals_controller_set_for_same_list():
    from services.persona import persona_cycle_controller as ctl
    items = _hosted_1118()
    probe_ids = {x["id"] for x in pd.daily_cycle_personas(items)}
    controller_ids = {x["id"] for x in items if x.get("tenantId")
                      and ctl.is_daily_cycle_persona({"lifecycle_state": x["ownerLifecycleState"], "status": "active"})}
    assert probe_ids == controller_ids == set(TRADING)
    assert pd.DAILY_CYCLE_STATES == ctl.DAILY_CYCLE_STATES == ctl.ELIGIBLE_STATES - {"consultable"}


def test_baseline_left_out_by_owner_lifecycle_not_bff_state():
    judged, left = pd.partition_personas(_hosted_1118())
    assert [x["id"] for x in judged] == TRADING
    reasons = {x["persona_id"]: x["reason"] for x in left}
    assert reasons[BASELINE] == "owner_lifecycle_state_not_daily_cycle:research_only"


def test_hosted_replay_evaluates_exactly_the_three_trading_personas():
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/personas?"):
            return {"items": _hosted_1118()}
        return {"data": {"personaCycle": {"dayStatus": {"persona_id": path.rsplit("/", 1)[1], "passed": True,
                                                         "preconditions": [{}]}}}}

    report = pd.run(fetch, NOW)
    assert [r["persona_id"] for r in report["personas"]] == TRADING
    assert report["verdict"] == "passed"
    assert report["left_out_count"] == len(_hosted_1118()) - 3 == len(report["left_out"])


@pytest.mark.parametrize("run_day,phase,expected", [
    (27, "terminal", "failed"),
    (30, "terminal", "passed"),
    (30, "observing", "passed"),
])
def test_hosted_rows_infer_cron_only_from_judged_day(run_day, phase, expected):
    # Replay the captured list/detail shapes; packet timestamps and phase are
    # controlled inputs, not a claim of a fresh hosted capture.
    from pathlib import Path
    fixture = json.loads((Path(__file__).parent / "fixtures" / "hosted_persona_day_20261118.json").read_text())
    now = datetime(2026, 11, 30, 11, 30, tzinfo=timezone.utc)
    packets = []
    for pid in TRADING:
        pkt = packet(phase=phase, failure_reason="tool_record_unavailable:tool_record_no_calls",
                     tool_use={}, output=None)
        pkt["persona_ids"] = [pid]
        pkt["packet_id"] = f"cron-{pid}-{run_day}"
        pkt["producer"]["cron_run_at_ms"] = int(datetime(2026, 11, run_day, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
        packets.append(pkt)

    results = []

    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"items": fixture["list_rows"]}
        pid = path.rsplit("/", 1)[1]
        detail = fixture["details"][pid]
        result = pd.evaluate_persona_day(pid, lifecycle_state=detail["lifecycleStatus"],
                                         cron_jobs=None, packets=packets, now=now)
        results.append(result)
        return {"data": {**detail, "personaCycle": {**detail["personaCycle"], "dayStatus": result}}}

    report = pd.run(fetch, now)
    assert [r["persona_id"] for r in results] == TRADING
    assert report["verdict"] == "failed"  # captured cycles lack successful broker calls
    assert report["left_out"] == pd.partition_personas(fixture["list_rows"])[1]
    for result in results:
        cron = next(c for c in result["preconditions"] if c["name"] == "daily_cycle_cron_job")
        assert cron["status"] == expected
        assert cron["reason"] == ("inferred_from_consumed_cron_run" if expected == "passed"
                                  else "no_cron_run_consumed_for_2026-11-30")
        assert result["first_failed_precondition"] == ("daily_cycle_cron_job" if expected == "failed"
                                                       else "terminal_packet_today")
        assert [c["name"] for c in result["preconditions"]] == list(pd.PRECONDITIONS)
        if phase == "terminal" and expected == "passed":
            captured = fixture["details"][result["persona_id"]]["personaCycle"]["dayStatus"]
            assert [{k: c[k] for k in ("name", "status", "reason")} for c in result["preconditions"]] == captured["preconditions"]


def test_selected_persona_without_cron_or_packet_still_fails_verdict():
    def fetch(path):
        if path.startswith("/bff/personas?"):
            return {"items": [row(TRADING[0], "paper_owner")]}
        return {"data": {"personaCycle": {"dayStatus": pd.evaluate_persona_day(
            TRADING[0], lifecycle_state="paper_owner", cron_jobs=0, packets=[], now=NOW)}}}
    report = pd.run(fetch, NOW)
    assert report["verdict"] == "failed" and report["personas"][0]["first_failed_precondition"] == "daily_cycle_cron_job"


def test_probe_test_and_acceptance_personas_are_never_judged():
    items = [row("p-release", "paper_owner", name="Release Probe 1"),
             row("p-test", "paper_owner", dataScope="test"),
             row("p-acc", "paper_owner", metadata={"acceptance_run": True}),
             row("p-ok", "paper_owner")]
    judged, left = pd.partition_personas(items)
    assert [x["id"] for x in judged] == ["p-ok"]
    assert {x["persona_id"] for x in left if x["reason"] == "probe_or_test_persona"} == {"p-release", "p-test", "p-acc"}


def test_controller_conditions_status_and_tenant():
    judged, left = pd.partition_personas([row("a", "paper_owner", tenant=""), row("b", "paper_owner", state="archived"),
                                          row("c", "paper_owner", status="suspended")])
    assert not judged and [x["reason"] for x in left] == ["no_tenant_id", "status_not_active:archived",
                                                          "status_not_active:suspended"]


def test_eligible_persona_without_cron_is_failed_not_dropped():
    r = pd.evaluate_persona_day("t-1", lifecycle_state="paper_running", cron_jobs=0, packets=[], now=NOW)
    assert status(r)["daily_cycle_cron_job"] == "failed" and status(r)["lifecycle_paper_owner"] == "passed"


def test_row_without_owner_lifecycle_field_is_not_selected_by_projection():
    # A row carrying only the projected/legacy fields must not be guessed into the set.
    r = {"id": "x", "state": "paper_running", "lifecycleStatus": "paper_owner", "tenantId": "t"}
    judged, left = pd.partition_personas([r])
    assert judged == [] and left[0]["reason"] == "owner_lifecycle_state_not_daily_cycle:None"


@pytest.mark.parametrize("identity", [
    {"persona_class": "consult_panel"}, {"persona_class": "agora_servant"},
    {"persona_class": "agora_advisor"}, {"origin": "private_servant"},
    {"origin": "agora_advisor"}, {"owner_scope": "user_private"},
    {"consult_policy_id": "consult-panel.non-trading"},
    {"agora_user_id": "u", "execution_authority": "none"},
])
@pytest.mark.parametrize("lifecycle", ["paper_owner", "paper_running"])
def test_controller_probe_and_bff_projection_agree(identity, lifecycle):
    from services.persona.persona_cycle_controller import is_daily_cycle_persona
    from services.control_plane.bff.personas.fleet_classification import persona_classification
    owner = {"metadata": identity, "lifecycle_state": lifecycle, "status": "active", "tenant_id": "tenant-dev"}
    assert not is_daily_cycle_persona(owner)
    raw = row("assistant", lifecycle, metadata=identity)
    projected = row("assistant", lifecycle, **persona_classification(owner))
    for p in (raw, projected):
        assert pd.partition_personas([p]) == ([], [{"persona_id": "assistant",
            "reason": "persona_not_enrolled_for_daily_execution"}])


# Field set recorded from hosted GET /bff/personas on 2026-11-27 at 22:43Z
# (run 46078393132). Non-selection scalar values are representative; purpose
# is the new owner-derived field. No metadata/persona_class is present on wire.
HOSTED_1127_ROW_KEYS = frozenset("""
    id name owner tenantId updatedAt state listScope risk archetype
    routedStrategies successRate labelKey lifecycleStatus ownerLifecycleState
    provisioningLifecycleState dataScope paperLedgerId legacyPaperCapitalPoolId
    capitalMode runtimeId runtimeBindingId deploymentPlanId deploymentStage
    oodaStage currentWork governanceRequired recommendedGovernanceAction
    mandate strategyFamily
""".split())
HOSTED_1127_SERVANT = "agora-servant-799a3ce8c021b91cbb54"
HOSTED_1127_SERVANT_RUNTIME = "rt-persona-paper-3ca8da543bef6ede0a07"


def hosted_1127_persona_rows(purpose_field="personaPurpose"):
    """Replay the observed wire shape, shared by the day and risk probes."""
    rows = []
    for pid in [*TRADING, HOSTED_1127_SERVANT]:
        advisory = pid == HOSTED_1127_SERVANT
        rec = dict.fromkeys(HOSTED_1127_ROW_KEYS)
        rec.update(id=pid, name="Agora Servant" if advisory else "Trading persona",
                   owner="pantheon-dev-admin-test", tenantId="pantheon-dev",
                   updatedAt="2026-11-27T22:43:00Z", state="paper_running",
                   listScope="current", risk="low",
                   archetype="agora_servant" if advisory else "momentum",
                   routedStrategies=0, lifecycleStatus="paper_owner",
                   ownerLifecycleState="paper_owner", capitalMode="paper",
                   deploymentStage="paper", governanceRequired=False,
                   mandate="user_private_agora_servant" if advisory else "daily paper learning",
                   strategyFamily="agora_servant" if advisory else "daily_learning_paper_momentum")
        if advisory:
            rec["runtimeId"] = HOSTED_1127_SERVANT_RUNTIME
            rec["runtimeBindingId"] = "rb-77d962be4e324032808324109f2c154e"
        rec[purpose_field] = "advisory_assistant" if advisory else "trading"
        rows.append(rec)
    return rows


def test_hosted_1127_fixture_has_only_recorded_wire_keys_plus_purpose():
    for rec in hosted_1127_persona_rows():
        assert set(rec) == HOSTED_1127_ROW_KEYS | {"personaPurpose"}
        assert "metadata" not in rec and "persona_class" not in rec


@pytest.mark.parametrize("purpose", [None, "unknown", "trading"])
def test_hosted_1127_missing_or_unknown_purpose_keeps_existing_selection(purpose):
    # Even a servant-looking name/archetype/mandate is not owner identity proof.
    # Older BFFs must continue judging eligible rows rather than hide traders.
    rows = hosted_1127_persona_rows()
    for rec in rows:
        if purpose is None:
            rec.pop("personaPurpose")
        else:
            rec["personaPurpose"] = purpose
    judged, left = pd.partition_personas(rows)
    assert judged == rows and left == []


@pytest.mark.parametrize("purpose_field", ["personaPurpose", "persona_purpose"])
def test_hosted_1127_three_traders_pass_with_servant_paper_book_excluded(purpose_field):
    now = datetime(2026, 11, 27, 11, 30, tzinfo=timezone.utc)
    personas = hosted_1127_persona_rows(purpose_field)[:-1]
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/personas?"):
            return {"items": personas}
        pid = path.rsplit("/", 1)[1]
        assert pid in TRADING
        pkt = packet()
        pkt["persona_ids"] = [pid]
        pkt["producer"]["cron_run_at_ms"] = int(datetime(2026, 11, 27, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
        result = pd.evaluate_persona_day(pid, lifecycle_state="paper_owner", cron_jobs=1, packets=[pkt], now=now)
        return {"data": {"personaCycle": {"dayStatus": result}}}

    control = pd.run(fetch, now)
    servant = HOSTED_1127_SERVANT
    personas.append(hosted_1127_persona_rows(purpose_field)[-1])
    seen.clear()
    report = pd.run(fetch, now)
    assert control["verdict"] == report["verdict"] == "passed"
    assert report["personas"] == control["personas"]
    assert all(len(r["preconditions"]) == 7 for r in report["personas"])
    assert report["left_out"] == [{"persona_id": servant, "reason": "persona_not_enrolled_for_daily_execution"}]
    assert not any(servant in path for path in seen)


def test_isolated_stdlib_probe_loads_shared_owner_rule(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    result = subprocess.run([sys.executable, "-I", "-S", str(Path(pd.__file__).resolve())],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 77, result.stderr
    assert result.stdout.strip() == "skipped: ACCEPTANCE_BFF_URL not set"


QUESTION = "Should exits change for the momentum baseline?"
ITEM = "evidence:search_excerpt:s1"


def _assessment(**kw):
    a = {"item_id": ITEM, "question": QUESTION, "role": "support", "summary": "Supports the exit-change question."}
    a.update(kw)
    return a


def _meeting(**kw):
    base = {"meeting_id": "m-1", "convened_by": {"kind": "persona", "id": PID}, "topic": QUESTION,
            "meeting_type": "MT-1", "subject_ref": "persona:" + PID,
            "evidence_refs": ["facts:strategy_pool:p@6"],
            "case_file_items": [{"item_id": "facts:strategy_pool:p@6", "source_owner": "persona", "source_id": "p@6"},
                                {"item_id": ITEM, "kind": "search_excerpt", "source_owner": "search", "source_id": "s1",
                                 "citations": ["source:s1"],
                                 "subject_fields": {"search_query": QUESTION + " strategy-p 2330 consult"}}]}
    base.update(kw)
    return base


def _meeting_packet(requests=(), convened=(), proposal=None):
    prop = {"kind": "consult_request", "case_file_item_ids": ["facts:strategy_pool:p@6", ITEM, "x"],
            "parameters": {"meeting_type": "MT-1", "question": QUESTION, "subject_ref": "persona:" + PID,
                           "evidence_assessments": [_assessment()]}}
    prop.update(proposal or {})
    pkt = packet(output={"proposals": [prop]})
    pkt["persona_cycle"]["meetings"] = {"requests": list(requests), "convened": list(convened)}
    return pkt


OPENED = [{"proposal_index": 0, "status": "meeting_opened", "meeting_id": "m-1"}]


def test_model_proposed_opening_with_cited_evidence_is_distinguished():
    got = pd.classify_meeting_origin(_meeting(), [_meeting_packet(requests=OPENED)], [PID])
    assert got["origin"] == "persona_consult_request" and got["citation_delivered"] is True
    assert got["cites_relevant_evidence"] is True and got["unproven"] == []
    assert got["evidence_query"].startswith(QUESTION)
    assert got["cited_item_ids"] == [ITEM, "facts:strategy_pool:p@6"]


def test_complete_retrieval_metadata_without_the_personas_own_assessment_is_unproven():
    for assessments in ([], [_assessment(role="unresolved")], [_assessment(summary="")],
                        [_assessment(question="Another question")], [_assessment(item_id="other")]):
        params = {"meeting_type": "MT-1", "question": QUESTION, "subject_ref": "persona:" + PID,
                  "evidence_assessments": assessments}
        got = pd.classify_meeting_origin(_meeting(), [_meeting_packet(requests=OPENED, proposal={"parameters": params})], [PID])
        assert got["citation_delivered"] is True and got["cites_relevant_evidence"] is None, assessments
        assert "persona_assessed_same_question_and_item" in got["unproven"][-1]


def test_test_origin_or_unavailable_search_never_qualifies_even_with_an_assessment():
    base = _meeting()
    tested = _meeting(case_file_items=[{**i, "origin": "test"} for i in base["case_file_items"]])
    for meeting in (tested, _meeting(evidence_search={"status": "unavailable"}),
                    _meeting(evidence_search={"status": "empty"})):
        got = pd.classify_meeting_origin(meeting, [_meeting_packet(requests=OPENED)], [PID])
        assert got["cites_relevant_evidence"] is None and "not_test_or_unavailable" in got["unproven"][-1]


def test_scheduled_manual_and_replayed_openings_are_not_counted_as_model_proposals():
    sched = _meeting_packet(convened=[{"meeting_id": "m-1", "trigger": "lessons:4"}])
    assert pd.classify_meeting_origin(_meeting(), [sched], [PID])["origin"] == "scheduled_trigger"
    assert pd.classify_meeting_origin(_meeting(convened_by={"kind": "human", "id": "op"}), [sched], [PID])["origin"] == "manual_or_other"
    assert pd.classify_meeting_origin(_meeting(convened_by={"kind": "persona", "id": "ghost"}), [sched], [PID])["origin"] == "unproven"
    replay = pd.classify_meeting_origin(_meeting(), [], [PID])
    assert replay["origin"] == "unproven" and "no_matching_persona_cycle_receipt" in replay["unproven"]


def test_model_opening_without_reaching_evidence_or_query_reports_unproven_sections():
    got = pd.classify_meeting_origin(_meeting(evidence_refs=[], case_file_items=[]),
                                     [_meeting_packet(requests=OPENED)], [PID])
    assert got["origin"] == "persona_consult_request" and got["citation_delivered"] is False
    assert got["cites_relevant_evidence"] is None
    assert {"no_cited_evidence_reached_the_meeting", "search_query_not_recorded"} <= set(got["unproven"])


def test_receipt_without_a_consult_request_proposal_is_not_a_model_opening():
    for proposal in ({"kind": "no_action"}, {"kind": "research_request"}):
        got = pd.classify_meeting_origin(_meeting(), [_meeting_packet(requests=OPENED, proposal=proposal)], [PID])
        assert got["origin"] == "unproven" and "no_matching_consult_request_proposal" in got["unproven"]
        assert got["cites_relevant_evidence"] is None


def test_known_e2e_excerpt_delivered_by_an_unrelated_query_is_not_relevant():
    meeting = _meeting(case_file_items=[{"item_id": ITEM, "kind": "search_excerpt", "source_owner": "search",
        "source_id": "ko-evi-7cc5f89d925599f2-8a53b61dd533", "excerpt": "Controlled research evidence for the deployed owner chain",
        "subject_fields": {"search_query": "Taiwan momentum baseline"}}])
    got = pd.classify_meeting_origin(meeting, [_meeting_packet(requests=OPENED)], [PID])
    assert got["citation_delivered"] is True and got["cites_relevant_evidence"] is None
    assert any(u.startswith("relevance_unproven:") for u in got["unproven"])
    assert got["relevance_checks"]["cited_item_sourced"] is False and got["relevance_checks"]["retrieved_with_the_question"] is False


def test_question_or_scope_mismatch_keeps_relevance_unproven():
    for meeting, proposal in ((_meeting(topic="An unrelated review"), None),
                              (_meeting(meeting_type="MT-3"), None),
                              (_meeting(), {"parameters": {"meeting_type": "MT-1", "subject_ref": "pool:other",
                                                           "question": QUESTION}})):
        got = pd.classify_meeting_origin(meeting, [_meeting_packet(requests=OPENED, proposal=proposal)], [PID])
        assert got["citation_delivered"] is True and got["cites_relevant_evidence"] is None, got


def test_entry_point_reads_a_named_meeting_and_stays_get_only():
    paths = []
    pkt = _meeting_packet(requests=OPENED)

    def fetch(path):
        paths.append(path)
        if path.startswith("/bff/management/meetings/"):
            return {"data": _meeting()}
        if path.startswith("/bff/ooda/packets"):
            return {"items": [pkt]}
        if path.startswith("/bff/personas?"):
            return {"items": [{"persona_id": PID}]}
        return {"data": {}}

    report = pd.run(fetch, NOW, meeting_ids=["m-1"])
    row, = report["meeting_origins"]
    assert row["origin"] == "persona_consult_request" and row["cites_relevant_evidence"] is True
    assert all(p.startswith("/bff/") for p in paths)
    unregistered = pd.run(lambda path: fetch(path) if "personas?" not in path else {"items": []}, NOW, meeting_ids=["m-1"])
    assert unregistered["meeting_origins"][0]["origin"] == "unproven"
    assert "meeting_origins" not in pd.run(fetch, NOW)


DIRECT = "facts:strategy_pool:persona-alpha@6"


def _direct_meeting(**kw):
    item = {"item_id": DIRECT, "kind": "strategy_pool", "source_owner": "persona",
            "source_id": "persona-alpha@6", "retrieval_mode": "owner_read"}
    base = _meeting(evidence_refs=[DIRECT], case_file_items=[item])
    base.update(kw)
    return base


def _direct_packet(item_id=DIRECT, role="support"):
    params = {"meeting_type": "MT-1", "question": QUESTION, "subject_ref": "persona:" + PID,
              "evidence_assessments": [_assessment(item_id=item_id, role=role)]}
    return _meeting_packet(requests=OPENED, proposal={"case_file_item_ids": [item_id], "parameters": params})


def test_assessed_direct_owner_fact_is_relevant_whatever_search_returned():
    for search in ({}, {"status": "empty", "query": QUESTION + " strategy-p"}, {"status": "unavailable", "query": QUESTION + " strategy-p"}):
        got = pd.classify_meeting_origin(_direct_meeting(evidence_search=search), [_direct_packet()], [PID])
        assert got["cites_relevant_evidence"] is True, (search, got["unproven"])
        if search:  # the public query is read from evidence_search, not reported missing
            assert got["evidence_query"] == QUESTION + " strategy-p" and got["unproven"] == []


def test_direct_owner_fact_controls_stay_unproven():
    for packet, meeting in (
            (_direct_packet(role="unresolved"), _direct_meeting()),
            (_direct_packet(item_id="other"), _direct_meeting()),
            (_direct_packet(), _direct_meeting(case_file_items=[{"item_id": DIRECT, "kind": "strategy_pool", "source_owner": "persona",
                                                               "source_id": "persona-alpha@6", "retrieval_mode": "search"}])),
            (_direct_packet(), _direct_meeting(case_file_items=[{"item_id": DIRECT, "kind": "strategy_pool", "source_owner": "persona",
                                                               "source_id": "persona-alpha@6", "retrieval_mode": "owner_read",
                                                               "origin": "test"}]))):
        got = pd.classify_meeting_origin(meeting, [packet], [PID])
        assert got["cites_relevant_evidence"] is None


@pytest.mark.parametrize("kind,owner,source_id,fields,proven", [
    ("strategy_pool", "persona", "persona-alpha@6", {"pool_version": 6}, True),
    ("registry_entry", "registry", "artifact-x", {"strategy_family": "momentum"}, True),
    ("member_virtual_book", "telemetry", "artifact-x", {"observation_count": 6}, True),
    ("member_virtual_book", "telemetry", "artifact-x",
     {"observation_count": 0, "status": "unavailable", "unavailable_reason": "zero_observations"}, False),
])
def test_three_original_owner_kinds_judged_on_owner_read_not_id_punctuation(kind, owner, source_id, fields, proven):
    item = {"item_id": "facts:" + kind, "kind": kind, "source_owner": owner, "source_id": source_id,
            "retrieval_mode": "owner_read", "subject_fields": fields}
    meeting = _direct_meeting(evidence_refs=[item["item_id"]], case_file_items=[item])
    got = pd.classify_meeting_origin(meeting, [_direct_packet(item_id=item["item_id"])], [PID])
    assert got["cites_relevant_evidence"] is (True if proven else None)


# --- PERSONA-MEETING-LESSON-AGENDA-20261203: read-only initiative classification ---

def _init_packet(packet_id, *, run_ms=RUN_MS, requests=(), convened=(), not_fired=(),
                 proposals=None, lesson_governance=None, waiting=None,
                 failure_reason=None, meetings_override=None, producer_extra=None, data_scope=None):
    pkt = packet(
        failure_reason=failure_reason,
        output={"proposals": proposals if proposals is not None else [{"kind": "no_action", "case_file_item_ids": ["i1"]}]},
        meetings=(meetings_override if meetings_override is not None else {
            "requests": list(requests), "convened": list(convened), "not_fired": list(not_fired), "refused": []
        }),
    )
    pkt["packet_id"] = packet_id
    pkt["producer"]["cron_run_at_ms"] = run_ms
    if producer_extra:
        pkt["producer"].update(producer_extra)
    if data_scope:
        pkt["data_scope"] = data_scope
    if lesson_governance is not None:
        pkt["persona_cycle"]["lesson_governance"] = lesson_governance
    if waiting is not None:
        pkt["persona_cycle"]["observe_bundle"] = {"lesson_endorsement_waiting": waiting}
    return pkt


def test_meeting_initiative_distinguishes_all_four_states_and_preserves_25_baseline_and_excludes_controlled():
    # 1. Genuine model receipt (new packet after 25 preserved historical packets).
    historical_ids = [f"hist-{i:02d}" for i in range(25)]
    historical = [
        _init_packet(
            pid,
            run_ms=RUN_MS - (26 - i) * 86_400_000,
            convened=[{"meeting_type": "MT-2", "trigger": "lessons:4", "meeting_id": f"m-sched-{i}"}] if i == 24 else [],
            lesson_governance={"status": "completed", "results": []},
        )
        for i, pid in enumerate(historical_ids)
    ]
    # Controlled/fabricated packet with a consult_request must NEVER count as a new live opening!
    controlled = _init_packet(
        "ctrl-1",
        run_ms=RUN_MS + 1000,
        requests=[{"proposal_index": 0, "meeting_type": "MT-2", "status": "meeting_opened", "meeting_id": "m-ctrl"}],
        proposals=[{"kind": "consult_request", "case_file_item_ids": ["i1"], "parameters": {"meeting_type": "MT-2", "question": "q"}}],
        producer_extra={"fabricated": True},
    )
    only_hist_and_ctrl = pd.classify_meeting_initiative(
        PID, [*historical, controlled], registered_persona_ids=[PID], baseline_packet_ids=historical_ids
    )
    assert only_hist_and_ctrl["state"] == "no_new_occurrence"
    assert only_hist_and_ctrl["preserved_baseline_count"] == 25
    assert only_hist_and_ctrl["excluded_controlled_count"] == 1
    assert only_hist_and_ctrl["new_packets_count"] == 0

    # Real new model consult_request -> genuine_model_receipt.
    live_model = _init_packet(
        "live-model-1",
        run_ms=RUN_MS + 2000,
        requests=[{"proposal_index": 0, "meeting_type": "MT-2", "status": "meeting_opened", "meeting_id": "m-1",
                   "bound_series": {"meeting_type": "MT-2", "subject_ref": "persona:" + PID}}],
        proposals=[{"kind": "consult_request", "case_file_item_ids": [ITEM, "facts:strategy_pool:p@6"],
                    "parameters": {"meeting_type": "MT-2", "question": QUESTION, "subject_ref": "persona:" + PID,
                                   "evidence_assessments": [_assessment()]}}],
        lesson_governance={"status": "completed", "results": []},
    )
    got_model = pd.classify_meeting_initiative(
        PID, [*historical, controlled, live_model],
        meetings=[_meeting(meeting_type="MT-2")],
        registered_persona_ids=[PID],
        baseline_packet_ids=historical_ids,
    )
    assert got_model["state"] == "genuine_model_receipt"
    assert got_model["meeting_id"] == "m-1" and got_model["packet_id"] == "live-model-1"
    assert got_model["meeting_origin"]["origin"] == "persona_consult_request"
    assert got_model["meeting_origin"]["cites_relevant_evidence"] is True
    assert got_model["preserved_baseline_count"] == 25 and got_model["excluded_controlled_count"] == 1

    # 2. Human waiting (4 human_endorsement_required lessons, 0 model requests).
    human_pkt = _init_packet(
        "live-human-1",
        lesson_governance={"status": "completed", "results": [
            {"lesson_candidate_id": f"lc-{i}", "status": "skipped", "reason": "human_endorsement_required"}
            for i in range(4)
        ]},
        not_fired=[{"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt", "pending_lesson_candidates": 4}],
    )
    got_human = pd.classify_meeting_initiative(PID, [human_pkt], registered_persona_ids=[PID])
    assert got_human["state"] == "human_waiting"
    assert got_human["human_endorsement_required_count"] == 4 and got_human["pending_count"] == 4
    assert got_human["next_action"] == "operator_trade_journal_review"

    # 3. No new occurrence (healthy readable cycle with scheduled MT-1 only, no human waiting, no model request).
    sched_only = _init_packet(
        "live-sched-1",
        convened=[{"meeting_type": "MT-1", "trigger": "weekly_evolution_day", "meeting_id": "m-mt1"}],
        lesson_governance={"status": "completed", "results": []},
    )
    got_none = pd.classify_meeting_initiative(PID, [sched_only], registered_persona_ids=[PID])
    assert got_none["state"] == "no_new_occurrence"
    assert got_none["scheduled_triggers"] == [{"meeting_type": "MT-1", "trigger": "weekly_evolution_day", "meeting_id": "m-mt1"}]

    # 4. Unavailable data cases never get misclassified as no_new_occurrence or human_waiting.
    for pkt_list, extra in (
        (None, {"read_error": "read_failed:503"}),
        ([], {}),
        ([_init_packet("u1", failure_reason="observe_unavailable:TimeoutError")], {}),
        ([_init_packet("u2", meetings_override={"status": "unavailable", "reason": "consultation_down"})], {}),
        ([_init_packet("u3", lesson_governance={"status": "unavailable", "reason": "memory_503", "results": []})], {}),
        ([_init_packet("u4", not_fired=[{"meeting_type": "MT-2", "reason": "pending_lesson_count_unavailable"}])], {}),
    ):
        got_u = pd.classify_meeting_initiative(PID, pkt_list, registered_persona_ids=[PID], **extra)
        assert got_u["state"] == "unavailable_data", (pkt_list, extra, got_u)


def test_run_with_meeting_initiative_is_read_only_and_does_not_force_any_meeting():
    paths = []
    human_pkt = _init_packet(
        "live-human-1",
        lesson_governance={"status": "completed", "results": [
            {"lesson_candidate_id": "lc-1", "status": "skipped", "reason": "human_endorsement_required"}
        ]},
    )

    def fetch(path):
        paths.append(path)
        if path.startswith("/bff/personas?"):
            return {"items": [row(PID, "paper_owner")]}
        if path == f"/bff/personas/{PID}":
            return {"data": {"personaCycle": {"dayStatus": day(packets=[packet()])}}}
        if path.startswith("/bff/ooda/packets"):
            return {"items": [human_pkt]}
        raise AssertionError(path)

    report = pd.run(fetch, NOW, include_meeting_initiative=True)
    # Daily verdict still passes even though no meeting opened (human_waiting never fails acceptance).
    assert report["verdict"] == "passed"
    assert report["meeting_initiative"][0]["state"] == "human_waiting"
    assert all(p.startswith("/bff/") for p in paths)
    # Default run without include_meeting_initiative does not add meeting_initiative or extra fetches.
    paths.clear()
    default_report = pd.run(fetch, NOW)
    assert "meeting_initiative" not in default_report
    assert not any("ooda/packets" in p for p in paths)


def test_meeting_initiative_missing_or_malformed_governance_and_waiting_return_unavailable_data():
    # Absent lesson_governance + absent waiting on a terminal no_action packet with empty meetings
    # must report unavailable_data, never assert a healthy no_new_occurrence.
    absent_pkt = _init_packet("missing-lg", requests=[], convened=[])
    got_absent = pd.classify_meeting_initiative(PID, [absent_pkt], registered_persona_ids=[PID])
    assert got_absent["state"] == "unavailable_data" and got_absent["reason"] == "lesson_governance_missing"

    # Malformed completed lesson_governance (missing/non-list/corrupt results) and non-mapping governance.
    for bad_lg, expected_reason in (
        ({"status": "completed"}, "lesson_governance_results_malformed"),
        ({"status": "completed", "results": None}, "lesson_governance_results_malformed"),
        ({"status": "completed", "results": "not-a-list"}, "lesson_governance_results_malformed"),
        ({"status": "completed", "results": ["not-a-mapping"]}, "lesson_governance_results_malformed"),
        ("corrupt", "lesson_governance_malformed"),
        ([], "lesson_governance_malformed"),
    ):
        pkt_bad = _init_packet("bad-lg", lesson_governance=bad_lg)
        got_bad = pd.classify_meeting_initiative(PID, [pkt_bad], registered_persona_ids=[PID])
        assert got_bad["state"] == "unavailable_data" and got_bad["reason"] == expected_reason, (bad_lg, got_bad)

    # Absent lesson_governance with malformed waiting data also returns unavailable_data.
    for bad_waiting in (
        "corrupt",
        {"status": "unavailable", "reason": "memory_503"},
        {},
        {"human_endorsement_required_count": True},
        {"human_endorsement_required_count": -1},
        {"human_endorsement_required_count": 0, "pending_count": "bad"},
        {"human_endorsement_required_count": 0, "pending_count": -2},
    ):
        pkt_w = _init_packet("bad-wait", waiting=bad_waiting)
        got_w = pd.classify_meeting_initiative(PID, [pkt_w], registered_persona_ids=[PID])
        assert got_w["state"] == "unavailable_data", (bad_waiting, got_w)

    # Malformed meetings payload (non-list requests/convened) returns unavailable_data.
    for bad_mtgs in ({}, {"requests": [], "convened": "bad"}, {"requests": None, "convened": []}):
        pkt_m = _init_packet("bad-mtgs", meetings_override=bad_mtgs, lesson_governance={"status": "completed", "results": []})
        got_m = pd.classify_meeting_initiative(PID, [pkt_m], registered_persona_ids=[PID])
        assert got_m["state"] == "unavailable_data" and got_m["reason"] == "meetings_record_malformed"

    # Valid fallback lesson_endorsement_waiting (when lesson_governance is omitted) still classifies cleanly.
    wait_human = _init_packet(
        "wait-human",
        waiting={"human_endorsement_required_count": 2, "pending_count": 3, "human_endorsement_candidate_ids": ["lc-1", "lc-2"]},
    )
    got_wh = pd.classify_meeting_initiative(PID, [wait_human], registered_persona_ids=[PID])
    assert got_wh["state"] == "human_waiting" and got_wh["human_endorsement_required_count"] == 2 and got_wh["other_pending_count"] == 1

    wait_zero = _init_packet("wait-zero", waiting={"human_endorsement_required_count": 0, "pending_count": 0})
    got_wz = pd.classify_meeting_initiative(PID, [wait_zero], registered_persona_ids=[PID])
    assert got_wz["state"] == "no_new_occurrence"

    # Malformed /bff/ooda/packets payload in meeting_initiative() returns unavailable_data instead of empty [].
    for bad_payload in ({}, {"items": "not-a-list"}, "bad"):
        rows = pd.meeting_initiative(lambda _path: bad_payload, [PID])
        assert rows[0]["state"] == "unavailable_data" and rows[0]["reason"] == "read_failed:ValueError"


def test_capabilities_use_broker_citations_owner_decisions_and_child_checksum():
    tools = ["market_data_get_snapshot", "quant_research_run_diagnostics",
             "research_run_backtest", "pricing_run_analytics"]
    use = {"memory_recall_ok": 1, "proposals_recorded": 1, "profile_revision": "ptp-custom-r4:123",
           "allowed_tools": [*tools, "tool_search", "tool_call", "tool_describe", "sessions_spawn",
                             "read_action_evidence_segment", "persona_proposal_submit"],
           "granted_tools": tools, "tool_search": 1, "tool_call_by_target": {tools[0]: 1},
           "child_spawn": 1, "child_announce": 1, "child_completion": 1, "child_artifact_readback_ok": 1,
           "read_action_evidence_segment_ok": 1, "granted_tool_calls_ok": dict.fromkeys(tools, 1),
           "cited_tools": [*tools, "read_action_evidence_segment"], "cited_native_targets": [tools[0]]}
    proposal = {"kind": "tool_capability_request", "case_file_item_ids": ["facts:gap", "market_snapshot:s1"]}
    decision = {"kind": proposal["kind"], "status": "capability_request_recorded", "engineering_eligible": True,
                "request_id": "req", "governance_decision_id": "gov",
                "cited_case_file_item_ids": proposal["case_file_item_ids"]}
    pkt = packet(tool_use=use, output={"proposals": [proposal]}, decisions=[decision])
    result = day(packets=[pkt])
    assert result["capability_status"] == "evaluated"
    assert result["capabilities_passed"] and pd.aggregate([result])["capabilities_passed"]
    assert set(result["capabilities"]) == {
        "v3_tool_search", "research_child", "read_action_evidence_segment", "p1_b_granted_tools",
        "dev_a_gap_intake", "dev_b_mcp", "p2_tools"}
    for capability in result["capabilities"].values():
        assert capability["offered"] and capability["used"] and capability["effective"]
        assert capability["verdict"] == "passed"

    use["child_spawn"] = 0
    assert day(packets=[pkt])["capabilities"]["research_child"]["verdict"] == "failed"
    use["child_spawn"] = 1
    del use["granted_tool_calls_ok"][tools[-1]]
    partial = day(packets=[pkt])
    assert partial["capabilities"]["p2_tools"]["by_tool"][tools[-1]]["verdict"] == "not_exercised"
    assert not partial["capabilities_passed"]
    use.update(child_artifact_readback_ok=0, cited_tools=[], cited_native_targets=[])
    decision["cited_case_file_item_ids"] = ["different"]
    failed = day(packets=[pkt])
    assert not failed["capabilities_passed"]
    assert all(c["verdict"] == "failed" and c["used"] and not c["effective"]
               for c in failed["capabilities"].values())
    assert not pd.aggregate([result, failed])["capabilities_passed"]


def test_unused_capabilities_and_text_claims_never_pass_or_change_cycle_health():
    use = {"memory_recall_ok": 1, "proposals_recorded": 1, "profile_revision": "persona-tool-profile-v3:abc"}
    pkt = packet(tool_use=use, turn={"text": "used tool_search and cited every result", "child_completion": 1},
                 output={"proposals": [{"kind": "tool_capability_request", "case_file_item_ids": ["i1"],
                                        "parameters": {"tool_search": 3, "child_artifact_readback_ok": 1}}]})
    result = day(packets=[pkt])
    assert result["passed"] and not result["capabilities_passed"]
    caps = result["capabilities"]
    assert caps["v3_tool_search"]["offered"] and caps["research_child"]["offered"]
    assert not caps["p1_b_granted_tools"]["offered"]
    assert all(c["verdict"] == "not_exercised" and not c["used"] for c in caps.values())
    use.update(allowed_tools=[], tool_search=1, child_spawn=1, child_artifact_readback_ok=1)
    caps = day(packets=[pkt])["capabilities"]
    assert caps["v3_tool_search"] == {"offered": False, "used": True, "effective": False, "verdict": "failed"}
    assert caps["research_child"]["verdict"] == "not_exercised"
    pkt["producer"]["fabricated"] = True
    controlled = day(packets=[pkt])
    assert controlled["capability_status"] == "controlled" and not controlled["capabilities"]


def test_grant_and_search_citations_are_specific_to_the_executed_tool():
    market, backtest = "market_data_get_snapshot", "research_run_backtest"
    use = {"allowed_tools": ["tool_search", "tool_call", "tool_describe", market, backtest],
           "granted_tools": [market, backtest], "tool_call_by_target": {market: 1},
           "granted_tool_calls_ok": {market: 1}, "proposals_recorded": 1,
           "cited_tools": [backtest], "cited_native_targets": [backtest]}
    caps = day(packets=[packet(tool_use=use)])["capabilities"]
    assert caps["v3_tool_search"]["verdict"] == "failed"
    assert caps["p1_b_granted_tools"]["verdict"] == "failed"
    assert caps["p2_tools"]["by_tool"][market]["verdict"] == "failed"
    assert caps["dev_b_mcp"]["verdict"] == "not_exercised"


def test_hosted_20261211_replay_no_capability_verdict_and_probe_matches_day_status():
    # Reduced cycle-packets-20261211.json and broker rows 172..177, read by 89ea7b2e.
    now = datetime(2026, 12, 11, 11, 5, tzinfo=timezone.utc)
    refused = [{"id": i, "tool": "tool_call", "outcome": "refused", "reason": "tool_call_target_required"}
               for i in range(172, 178)]
    packets = []
    for pid, created, packet_id, failure in (
        (TRADING[0], "10:02:05", "2012502a78eb92347655f1958ba017c8be020f7140cd380cefdc57b44b0a1d3b",
         "turn_input_budget_exceeded"),
        (TRADING[1], "10:04:35", "aecc1217a225b80228ecf4186bc4a7a8eccc41f8eecbb8a87bfeac6e6a747e5c",
         "tool_record_unavailable:no_proposal_submitted"),
        (TRADING[2], "10:03:39", "67d172f3a5916cebd5151016843e36f2416b4b6aff3881ddc729b884b4a3634a",
         "turn_input_budget_exceeded"),
    ):
        ms = int(datetime.fromisoformat("2026-12-11T" + created + "+00:00").timestamp() * 1000)
        use = {}
        if pid == TRADING[1]:
            use = {"profile_revision": "persona-tool-profile-v3:ae7b25e09afd", "memory_recall_ok": 0,
                   "proposals_recorded": 0, "tool_measurements_summary": {
                       "receipt_count": len(refused), "outcome_counts": {
                           "refused": sum(c["tool"] == "tool_call" and c["outcome"] == "refused" for c in refused)}}}
        packets.append({"packet_id": "ooda-persona-" + packet_id, "persona_ids": [pid],
                        "producer": {"cron_run_at_ms": ms},
                        "persona_cycle": {"phase": "terminal", "failure_reason": failure, "tool_use": use}})

    statuses = {pid: pd.evaluate_persona_day(pid, lifecycle_state="paper_owner", cron_jobs=None,
                                              packets=packets, now=now) for pid in TRADING}
    paths = []

    def fetch(path):
        paths.append(path)
        if path == "/bff/personas?page_size=200":
            return {"items": [row(pid, "paper_owner") for pid in TRADING]}
        return {"data": {"personaCycle": {"dayStatus": statuses[path.rsplit("/", 1)[1]]}}}

    report = pd.run(fetch, now)
    assert report["personas"] == list(statuses.values())
    assert len(paths) == 4 and not report["capabilities_passed"]
    for result in report["personas"]:
        assert result["first_failed_precondition"] == "terminal_packet_today"
        assert result["capability_status"] == "cycle_not_run"
        assert result["capabilities"] == {} and not result["capabilities_passed"]


def _load_persona_tool_broker():
    import importlib.util
    import sys
    from pathlib import Path

    mod_name = "_persona_tool_broker_for_persona_day_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    path = Path(__file__).resolve().parent.parent / "services" / "openclaw-gateway-adapter" / "persona_tool_broker.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def _segment_broker_env(tmp_path, *, reader=None):
    import copy
    from integrations.openclaw.persona_agent_sync import PERSONA_NATIVE_AGENT_TOOL_PROFILE

    broker_mod = _load_persona_tool_broker()
    agents = {
        PID: {
            "id": PID,
            "tenant_id": "tenant-dev",
            "profile_revision": "ptp-test:rev1",
            "tools": copy.deepcopy(PERSONA_NATIVE_AGENT_TOOL_PROFILE),
        }
    }

    def default_reader(persona_id, *, tenant_id, ticket_id, kind, artifact_id, checksum=None,
                       expected_revision=None, offset_bytes=0, max_bytes=1200):
        return {
            "ticket_id": ticket_id,
            "kind": kind,
            "artifact_id": artifact_id,
            "checksum": checksum or "a" * 64,
            "revision": expected_revision if expected_revision is not None else 1,
            "excerpt": "bounded segment excerpt",
        }

    broker = broker_mod.PersonaToolBroker(
        broker_mod.BrokerConfig(
            enabled=True,
            token="tok-seg-test",
            state_path=str(tmp_path / "broker.sqlite3"),
            registry_ttl_seconds=0.0,
            run_ttl_seconds=3600,
        ),
        agent_lookup=lambda aid: agents.get(aid),
        memory_get=lambda *a, **kw: {},
        capability_get=lambda pid_arg, *, tenant_id, run_purpose, snapshot_id=None: {
            "persona_id": pid_arg,
            "tenant_id": tenant_id,
            "run_purpose": run_purpose,
            "status": "allowed",
            "executable": True,
            "access_status": "active",
            "snapshot_id": snapshot_id or "snap-test-1",
            "effective_tools": list(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]),
        },
        action_evidence_get=reader or default_reader,
    )
    return broker_mod, broker


def _broker_segment_call(broker, *, session_key, run_id, tool_call_id, params, authorize=True,
                         via_tool_call=True, tool="read_action_evidence_segment"):
    auth = "Bearer tok-seg-test"
    if authorize:
        if via_tool_call:
            tc_id = tool_call_id + "-tc"
            auth_tc = broker.handle(
                authorization=auth,
                authorize_only=True,
                body={
                    "tool": "tool_call",
                    "agent_id": PID,
                    "run_id": run_id,
                    "session_key": session_key,
                    "tool_call_id": tc_id,
                    "params": {"id": tool, "args": params},
                },
            )
            assert auth_tc.status_code == 200, auth_tc.body
        auth_seg = broker.handle(
            authorization=auth,
            authorize_only=True,
            body={
                "tool": tool,
                "agent_id": PID,
                "run_id": run_id,
                "session_key": session_key,
                "tool_call_id": tool_call_id,
                "params": params,
            },
        )
        assert auth_seg.status_code == 200, auth_seg.body
    return broker.handle(
        authorization=auth,
        authorize_only=False,
        body={
            "tool": tool,
            "agent_id": PID,
            "run_id": run_id,
            "session_key": session_key,
            "tool_call_id": tool_call_id,
            "params": params,
        },
    )


def _eval_segment_cap(use, output):
    pkt = packet(tool_use={**use, "memory_recall_ok": 1, "proposals_recorded": 1},
                 output=output.model_dump(mode="json"))
    result = day(packets=[pkt])
    return result["capabilities"]["read_action_evidence_segment"], result["capabilities"]["v3_tool_search"]


def test_read_action_evidence_segment_valid_direct_and_meeting_action_citations(tmp_path):
    from services.persona import persona_cycle_controller as pcc

    broker_mod, broker = _segment_broker_env(tmp_path)
    run_info = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-valid", tenant_id="tenant-dev")
    sk = f"agent:{PID}:openresponses-user:daily-valid"
    params = {"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1", "checksum": "a" * 64}
    resp = _broker_segment_call(broker, session_key=sk, run_id="gw-valid-1", tool_call_id="tc-seg-1", params=params)
    assert resp.status_code == 200, resp.body
    # Broker response exposes canonical_ref and canonical_ids for the model.
    assert resp.body["result"]["canonical_ref"] == "research_note:note-1"
    assert resp.body["result"]["canonical_ids"] == ["research_ticket:rt-1", "research_note:note-1"]

    record = broker.run_record(run_info["run_ref"])
    seg_calls = [c for c in record["calls"] if c["tool"] == "read_action_evidence_segment"]
    assert len(seg_calls) == 1
    # Stored canonical_ids keeps its exact 2-element shape required by _child_use.
    assert seg_calls[0]["canonical_ids"] == ["research_ticket:rt-1", "research_note:note-1"]

    # Subcase A: direct canonical ref via case_file_item_ids / evidence_refs.
    use_a, sources_a = {}, {}
    pcc._record_tool_use(use_a, record, record["calls"], sources_a)
    output_a = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="no_action",
        reason="checked note-1",
        evidence_refs=["research_note:note-1"],
        case_file_item_ids=["research_note:note-1"],
    )])
    pcc._record_tool_citations(use_a, output_a, sources_a)
    assert "\x00" not in json.dumps(use_a)
    assert "read_action_evidence_segment" in use_a["cited_tools"]
    seg_cap_a, search_cap_a = _eval_segment_cap(use_a, output_a)
    assert seg_cap_a == {"offered": True, "used": True, "effective": True, "verdict": "passed"}
    assert search_cap_a == {"offered": True, "used": True, "effective": True, "verdict": "passed"}

    # Subcase B: real meeting_action submit citing structured parameters.evidence_refs + facts ticket id.
    use_b, sources_b = {}, {}
    pcc._record_tool_use(use_b, record, record["calls"], sources_b)
    output_b = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="submitted with verified note-1 excerpt",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
        parameters={
            "ticket_id": "rt-1",
            "action": "submit",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1", "checksum": "a" * 64}],
        },
    )])
    pcc._record_tool_citations(use_b, output_b, sources_b)
    assert "\x00" not in json.dumps(use_b)
    assert "read_action_evidence_segment" in use_b["cited_tools"]
    assert "read_action_evidence_segment" in use_b["cited_native_targets"]
    seg_cap_b, search_cap_b = _eval_segment_cap(use_b, output_b)
    assert seg_cap_b == {"offered": True, "used": True, "effective": True, "verdict": "passed"}
    assert search_cap_b == {"offered": True, "used": True, "effective": True, "verdict": "passed"}


def test_read_action_evidence_segment_missing_and_wrong_citations_fail(tmp_path):
    from services.persona import persona_cycle_controller as pcc

    broker_mod, broker = _segment_broker_env(tmp_path)
    run_info = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-miss", tenant_id="tenant-dev")
    sk = f"agent:{PID}:openresponses-user:daily-miss"
    assert _broker_segment_call(
        broker, session_key=sk, run_id="gw-miss-1", tool_call_id="tc-seg-1",
        params={"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1"},
    ).status_code == 200
    assert _broker_segment_call(
        broker, session_key=sk, run_id="gw-miss-1", tool_call_id="tc-seg-2",
        params={"ticket_id": "rt-2", "kind": "research_note", "artifact_id": "note-2"},
    ).status_code == 200
    record = broker.run_record(run_info["run_ref"])

    cases = [
        # Missing citation: unrelated no_action item.
        pcc.CaseFileProposal(kind="no_action", reason="unrelated", evidence_refs=[],
                             case_file_item_ids=["facts:pool_shortfall:1"]),
        # Missing citation: meeting_action cites ticket fact only with empty parameters.evidence_refs.
        pcc.CaseFileProposal(kind="meeting_action", reason="no ref", evidence_refs=[],
                             case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
                             parameters={"ticket_id": "rt-1", "action": "submit", "evidence_refs": []}),
        # Wrong citation: same ticket, wrong artifact.
        pcc.CaseFileProposal(kind="meeting_action", reason="wrong art", evidence_refs=[],
                             case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
                             parameters={"ticket_id": "rt-1", "action": "submit",
                                         "evidence_refs": [{"kind": "research_note", "artifact_id": "note-other"}]}),
        # Wrong citation: wrong ticket, read artifact.
        pcc.CaseFileProposal(kind="meeting_action", reason="wrong ticket", evidence_refs=[],
                             case_file_item_ids=["facts:meeting_action_ticket:rt-other"],
                             parameters={"ticket_id": "rt-other", "action": "submit",
                                         "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}]}),
        # Wrong citation: cross-paired (rt-1, note-2) from two different reads in the same run.
        pcc.CaseFileProposal(kind="meeting_action", reason="cross paired", evidence_refs=[],
                             case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
                             parameters={"ticket_id": "rt-1", "action": "submit",
                                         "evidence_refs": [{"kind": "research_note", "artifact_id": "note-2"}]}),
        # Wrong citation: ungrounded meeting_action missing facts:meeting_action_ticket:<tid>.
        pcc.CaseFileProposal(kind="meeting_action", reason="ungrounded", evidence_refs=[],
                             case_file_item_ids=["facts:pool_shortfall:1"],
                             parameters={"ticket_id": "rt-1", "action": "submit",
                                         "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}]}),
        # Wrong citation: forged internal sentinel string in case_file_item_ids / evidence_refs.
        pcc.CaseFileProposal(kind="no_action", reason="forged sentinel",
                             evidence_refs=["\x00action_evidence:rt-1:research_note:note-1"],
                             case_file_item_ids=["\x00action_evidence:rt-1:research_note:note-1"]),
    ]

    for proposal in cases:
        use, sources = {}, {}
        pcc._record_tool_use(use, record, record["calls"], sources)
        output = pcc.CaseFileTurnOutput(proposals=[proposal])
        pcc._record_tool_citations(use, output, sources)
        assert "read_action_evidence_segment" not in use["cited_tools"], proposal.reason
        assert "\x00" not in json.dumps(use)
        seg_cap, _ = _eval_segment_cap(use, output)
        assert seg_cap == {"offered": True, "used": True, "effective": False, "verdict": "failed"}, proposal.reason


def test_read_action_evidence_segment_cross_run_citation_not_credited(tmp_path):
    from services.persona import persona_cycle_controller as pcc

    broker_mod, broker = _segment_broker_env(tmp_path)
    run1 = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-r1", tenant_id="tenant-dev")
    sk1 = f"agent:{PID}:openresponses-user:daily-r1"
    assert _broker_segment_call(
        broker, session_key=sk1, run_id="gw-r1", tool_call_id="tc-r1",
        params={"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1"},
    ).status_code == 200

    # Run 2 reads (rt-2, note-2) with fresh sources and cites (rt-1, note-1) from Run 1.
    run2 = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-r2", tenant_id="tenant-dev")
    sk2 = f"agent:{PID}:openresponses-user:daily-r2"
    assert _broker_segment_call(
        broker, session_key=sk2, run_id="gw-r2", tool_call_id="tc-r2",
        params={"ticket_id": "rt-2", "kind": "research_note", "artifact_id": "note-2"},
    ).status_code == 200
    record2 = broker.run_record(run2["run_ref"])
    use2, sources2 = {}, {}
    pcc._record_tool_use(use2, record2, record2["calls"], sources2)
    output2 = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="stale run 1 ref",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
        parameters={"ticket_id": "rt-1", "action": "submit",
                    "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}]},
    )])
    pcc._record_tool_citations(use2, output2, sources2)
    seg_cap2, _ = _eval_segment_cap(use2, output2)
    assert seg_cap2 == {"offered": True, "used": True, "effective": False, "verdict": "failed"}

    # Run 3 makes no segment reads at all and cites note-1 from Run 1.
    run3 = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-r3", tenant_id="tenant-dev")
    record3 = broker.run_record(run3["run_ref"])
    use3, sources3 = {}, {}
    pcc._record_tool_use(use3, record3, record3["calls"], sources3)
    output3 = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="no_action", reason="no read in run 3", evidence_refs=[],
        case_file_item_ids=["research_note:note-1"],
    )])
    pcc._record_tool_citations(use3, output3, sources3)
    assert use3["read_action_evidence_segment_ok"] == 0
    seg_cap3, _ = _eval_segment_cap(use3, output3)
    assert seg_cap3 == {"offered": True, "used": False, "effective": False, "verdict": "not_exercised"}
    assert run1["run_ref"] != run2["run_ref"]


def test_read_action_evidence_segment_revision_remove_and_retain(tmp_path):
    from services.persona import persona_cycle_controller as pcc

    broker_mod, broker = _segment_broker_env(tmp_path)
    run_info = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-rev", tenant_id="tenant-dev")
    sk = f"agent:{PID}:openresponses-user:daily-rev"
    assert _broker_segment_call(
        broker, session_key=sk, run_id="gw-rev-1", tool_call_id="tc-rev-1",
        params={"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1"},
    ).status_code == 200
    record = broker.run_record(run_info["run_ref"])

    use, sources = {}, {}
    pcc._record_tool_use(use, record, record["calls"], sources)
    initial = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="initial with citation",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
        parameters={"ticket_id": "rt-1", "action": "submit",
                    "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}]},
    )])
    pcc._record_tool_citations(use, initial, sources)
    assert use["cited_tools"] == ["read_action_evidence_segment"]

    # Revision removes the note-1 citation -> effective becomes False while ok count stays 1.
    revised_removed = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="revised removed ref",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
        parameters={"ticket_id": "rt-1", "action": "submit", "evidence_refs": []},
    )])
    pcc._record_tool_citations(use, revised_removed, sources)
    assert use["read_action_evidence_segment_ok"] == 1
    assert use["cited_tools"] == []
    assert use["cited_native_targets"] == []
    seg_cap_removed, _ = _eval_segment_cap(use, revised_removed)
    assert seg_cap_removed == {"offered": True, "used": True, "effective": False, "verdict": "failed"}

    # Positive revision retains the note-1 citation -> stays effective=True.
    revised_kept = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="revised retained ref",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
        parameters={"ticket_id": "rt-1", "action": "submit",
                    "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}]},
    )])
    pcc._record_tool_citations(use, revised_kept, sources)
    assert use["read_action_evidence_segment_ok"] == 1
    assert use["cited_tools"] == ["read_action_evidence_segment"]
    seg_cap_kept, _ = _eval_segment_cap(use, revised_kept)
    assert seg_cap_kept == {"offered": True, "used": True, "effective": True, "verdict": "passed"}


def test_read_action_evidence_segment_refusals_and_retry_accounting(tmp_path):
    from services.persona import persona_cycle_controller as pcc

    broker_mod = _load_persona_tool_broker()

    def refusing_reader(persona_id, *, tenant_id, ticket_id, kind, artifact_id, **_kw):
        if ticket_id == "rt-unattached":
            raise broker_mod.ActionEvidenceCallError(403, "evidence_not_attached_to_ticket", "not attached")
        return {
            "ticket_id": ticket_id,
            "kind": kind,
            "artifact_id": artifact_id,
            "checksum": "a" * 64,
            "revision": 1,
            "excerpt": "retried segment excerpt",
        }

    _, broker = _segment_broker_env(tmp_path, reader=refusing_reader)
    daily_run = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-ref", tenant_id="tenant-dev")
    daily_sk = f"agent:{PID}:openresponses-user:daily-ref"

    # 1. invalid_parameters refusal
    r_invalid = _broker_segment_call(
        broker, session_key=daily_sk, run_id="gw-ref-1", tool_call_id="tc-inv",
        params={"ticket_id": "rt-1", "kind": "invalid_kind", "artifact_id": "note-1"},
    )
    assert r_invalid.status_code == 422 and r_invalid.body["reason"] == "invalid_parameters"

    # 2. forged_identity_parameter refusal (blocked both at tool_call and at direct segment call)
    r_forged_tc = broker.handle(
        authorization="Bearer tok-seg-test",
        authorize_only=True,
        body={
            "tool": "tool_call",
            "agent_id": PID,
            "run_id": "gw-ref-1",
            "session_key": daily_sk,
            "tool_call_id": "tc-forg-outer",
            "params": {
                "id": "read_action_evidence_segment",
                "args": {"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1", "tenant_id": "evil"},
            },
        },
    )
    assert r_forged_tc.status_code == 403 and r_forged_tc.body["reason"] == "forged_identity_parameter"
    r_forged = _broker_segment_call(
        broker, session_key=daily_sk, run_id="gw-ref-1", tool_call_id="tc-forg",
        params={"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1", "tenant_id": "evil"},
        via_tool_call=False,
    )
    assert r_forged.status_code == 403 and r_forged.body["reason"] == "forged_identity_parameter"

    # 3. owner 403 evidence_not_attached_to_ticket refusal
    r_owner = _broker_segment_call(
        broker, session_key=daily_sk, run_id="gw-ref-1", tool_call_id="tc-own",
        params={"ticket_id": "rt-unattached", "kind": "research_note", "artifact_id": "note-1"},
    )
    assert r_owner.status_code == 403 and r_owner.body["reason"] == "evidence_not_attached_to_ticket"

    # 4. tool_not_allowed_for_purpose refusal on panel run
    panel_run = broker.register_run(PID, broker_mod.PURPOSE_PANEL_INTERPRETATION, "panel-ref", tenant_id="tenant-dev")
    panel_sk = f"agent:{PID}:openresponses-user:panel-ref"
    r_panel = broker.handle(
        authorization="Bearer tok-seg-test",
        authorize_only=True,
        body={
            "tool": "read_action_evidence_segment",
            "agent_id": PID,
            "run_id": "gw-panel-1",
            "session_key": panel_sk,
            "tool_call_id": "tc-panel",
            "params": {"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1"},
        },
    )
    assert r_panel.status_code == 403 and r_panel.body["reason"] == "tool_not_allowed_for_purpose"
    assert [
        (c["outcome"], c["reason"])
        for c in broker.run_record(panel_run["run_ref"])["calls"]
        if c["tool"] == "read_action_evidence_segment"
    ] == [("refused", "tool_not_allowed_for_purpose")]

    # All daily refusals preserve exact reasons and count 0 successes.
    record_ref = broker.run_record(daily_run["run_ref"])
    assert [
        (c["outcome"], c["reason"])
        for c in record_ref["calls"]
        if c["tool"] == "read_action_evidence_segment"
    ] == [
        ("refused", "invalid_parameters"),
        ("refused", "forged_identity_parameter"),
        ("refused", "evidence_not_attached_to_ticket"),
    ]
    use_ref, sources_ref = {}, {}
    pcc._record_tool_use(use_ref, record_ref, record_ref["calls"], sources_ref)
    assert use_ref["read_action_evidence_segment_ok"] == 0
    output_cite = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="no_action", reason="cites refused note", evidence_refs=[],
        case_file_item_ids=["research_note:note-1"],
    )])
    pcc._record_tool_citations(use_ref, output_cite, sources_ref)
    seg_cap_ref, _ = _eval_segment_cap(use_ref, output_cite)
    assert seg_cap_ref == {"offered": True, "used": False, "effective": False, "verdict": "not_exercised"}

    # 5. Refusal followed by genuine retry (mirrors 2026-12-25 ptr-d877d390...): counts 1 ok and passes when cited.
    r_ok = _broker_segment_call(
        broker, session_key=daily_sk, run_id="gw-ref-1", tool_call_id="tc-retry-ok",
        params={"ticket_id": "rt-1", "kind": "research_note", "artifact_id": "note-1"},
    )
    assert r_ok.status_code == 200 and r_ok.body["result"]["canonical_ref"] == "research_note:note-1"
    record_retry = broker.run_record(daily_run["run_ref"])
    use_retry, sources_retry = {}, {}
    pcc._record_tool_use(use_retry, record_retry, record_retry["calls"], sources_retry)
    assert use_retry["read_action_evidence_segment_ok"] == 1
    output_retry = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="cited retried read",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-1"],
        parameters={"ticket_id": "rt-1", "action": "submit",
                    "evidence_refs": [{"kind": "research_note", "artifact_id": "note-1"}]},
    )])
    pcc._record_tool_citations(use_retry, output_retry, sources_retry)
    seg_cap_retry, _ = _eval_segment_cap(use_retry, output_retry)
    assert seg_cap_retry == {"offered": True, "used": True, "effective": True, "verdict": "passed"}


def test_read_action_evidence_segment_counterexample_and_empty_results(tmp_path):
    from services.persona import persona_cycle_controller as pcc

    broker_mod = _load_persona_tool_broker()

    # 1. Exact hosted 2026-12-25 counterexample (ptr-d877d390f64849ff987fffeee311f1af pattern):
    #    1 invalid_parameters refusal + 2 ok segment reads in one daily_cycle run.
    _, broker = _segment_broker_env(tmp_path / "counterexample")
    run_ce = broker.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-ce", tenant_id="tenant-dev")
    sk_ce = f"agent:{PID}:openresponses-user:daily-ce"
    r_bad = _broker_segment_call(
        broker, session_key=sk_ce, run_id="gw-ce-1", tool_call_id="tc-ce-bad",
        params={"ticket_id": "rt-ce-1", "kind": "bad_kind", "artifact_id": "note-ce-1"},
    )
    assert r_bad.status_code == 422 and r_bad.body["reason"] == "invalid_parameters"
    r_ok1 = _broker_segment_call(
        broker, session_key=sk_ce, run_id="gw-ce-1", tool_call_id="tc-ce-ok1",
        params={"ticket_id": "rt-ce-1", "kind": "research_note", "artifact_id": "note-ce-1", "checksum": "c" * 64},
    )
    r_ok2 = _broker_segment_call(
        broker, session_key=sk_ce, run_id="gw-ce-1", tool_call_id="tc-ce-ok2",
        params={"ticket_id": "rt-ce-1", "kind": "research_note", "artifact_id": "note-ce-1",
                "checksum": "c" * 64, "offset_bytes": 1200},
    )
    assert r_ok1.status_code == 200 and r_ok2.status_code == 200
    record_ce = broker.run_record(run_ce["run_ref"])
    seg_calls_ce = [c for c in record_ce["calls"] if c["tool"] == "read_action_evidence_segment"]
    assert [(c["outcome"], c["reason"]) for c in seg_calls_ce] == [
        ("refused", "invalid_parameters"),
        ("ok", ""),
        ("ok", ""),
    ]

    # Without structured parameters.evidence_refs or direct canonical refs: ok==2, effective=False, failed.
    use_ce_uncited, sources_ce_uncited = {}, {}
    pcc._record_tool_use(use_ce_uncited, record_ce, record_ce["calls"], sources_ce_uncited)
    assert use_ce_uncited["read_action_evidence_segment_ok"] == 2
    output_ce_uncited = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="omitted evidence_refs",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-ce-1"],
        parameters={"ticket_id": "rt-ce-1", "action": "submit"},
    )])
    pcc._record_tool_citations(use_ce_uncited, output_ce_uncited, sources_ce_uncited)
    assert "read_action_evidence_segment" not in use_ce_uncited["cited_tools"]
    cap_ce_uncited, _ = _eval_segment_cap(use_ce_uncited, output_ce_uncited)
    assert cap_ce_uncited == {"offered": True, "used": True, "effective": False, "verdict": "failed"}

    # With genuine meeting_action structured citation: ok==2, effective=True, passed.
    use_ce_cited, sources_ce_cited = {}, {}
    pcc._record_tool_use(use_ce_cited, record_ce, record_ce["calls"], sources_ce_cited)
    assert use_ce_cited["read_action_evidence_segment_ok"] == 2
    output_ce_cited = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="cited both segment reads",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-ce-1"],
        parameters={
            "ticket_id": "rt-ce-1",
            "action": "submit",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-ce-1", "checksum": "c" * 64}],
        },
    )])
    pcc._record_tool_citations(use_ce_cited, output_ce_cited, sources_ce_cited)
    assert "read_action_evidence_segment" in use_ce_cited["cited_tools"]
    cap_ce_cited, _ = _eval_segment_cap(use_ce_cited, output_ce_cited)
    assert cap_ce_cited == {"offered": True, "used": True, "effective": True, "verdict": "passed"}

    # 2(a). Empty note body -> owner raises evidence_content_missing (422).
    def empty_body_reader(persona_id, *, tenant_id, ticket_id, kind, artifact_id, **_kw):
        raise broker_mod.ActionEvidenceCallError(422, "evidence_content_missing", "empty body")

    _, broker_empty_body = _segment_broker_env(tmp_path / "empty_body", reader=empty_body_reader)
    run_eb = broker_empty_body.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-eb", tenant_id="tenant-dev")
    sk_eb = f"agent:{PID}:openresponses-user:daily-eb"
    r_eb = _broker_segment_call(
        broker_empty_body, session_key=sk_eb, run_id="gw-eb-1", tool_call_id="tc-eb-1",
        params={"ticket_id": "rt-eb", "kind": "research_note", "artifact_id": "note-eb"},
    )
    assert r_eb.status_code == 422 and r_eb.body["reason"] == "evidence_content_missing"
    record_eb = broker_empty_body.run_record(run_eb["run_ref"])
    assert [
        (c["outcome"], c["reason"])
        for c in record_eb["calls"]
        if c["tool"] == "read_action_evidence_segment"
    ] == [("refused", "evidence_content_missing")]
    use_eb, sources_eb = {}, {}
    pcc._record_tool_use(use_eb, record_eb, record_eb["calls"], sources_eb)
    assert use_eb["read_action_evidence_segment_ok"] == 0
    out_eb = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="no_action", reason="empty note refused", evidence_refs=[],
        case_file_item_ids=["research_note:note-eb"],
    )])
    pcc._record_tool_citations(use_eb, out_eb, sources_eb)
    cap_eb, _ = _eval_segment_cap(use_eb, out_eb)
    assert cap_eb == {"offered": True, "used": False, "effective": False, "verdict": "not_exercised"}

    # 2(b). Empty proposals / proposals_recorded == 0 after an ok read -> effective=False, failed.
    from types import SimpleNamespace
    from pydantic import ValidationError

    use_ep, sources_ep = {}, {}
    single_ok_record = {
        "run_ref": "ptr-ep",
        "run_id": "gw-ep",
        "persona_id": PID,
        "purpose": "daily_cycle",
        "allowed_tools": ["tool_search", "tool_call", "read_action_evidence_segment"],
        "calls": [
            {"tool": "read_action_evidence_segment", "outcome": "ok",
             "canonical_ids": ["research_ticket:rt-ep", "research_note:note-ep"]},
        ],
        "proposals": [],
    }
    pcc._record_tool_use(use_ep, single_ok_record, single_ok_record["calls"], sources_ep)
    assert use_ep["read_action_evidence_segment_ok"] == 1
    with pytest.raises(pcc.ToolRecordError, match="no_proposal_submitted"):
        pcc.output_from_tool_record(single_ok_record, PID, "ptr-ep")
    with pytest.raises(ValidationError):
        pcc.CaseFileTurnOutput(proposals=[])
    pcc._record_tool_citations(use_ep, SimpleNamespace(proposals=[]), sources_ep)
    assert use_ep["cited_tools"] == []
    pkt_empty_props = packet(
        tool_use={**use_ep, "memory_recall_ok": 1, "proposals_recorded": 1},
        output={"proposals": []},
    )
    assert day(packets=[pkt_empty_props])["capabilities"]["read_action_evidence_segment"] == {
        "offered": True, "used": True, "effective": False, "verdict": "failed",
    }

    pkt_no_rec = packet(
        tool_use={
            **use_ep,
            "cited_tools": ["read_action_evidence_segment"],
            "memory_recall_ok": 1,
            "proposals_recorded": 0,
        },
        output={"proposals": []},
    )
    assert day(packets=[pkt_no_rec])["capabilities"]["read_action_evidence_segment"] == {
        "offered": True, "used": True, "effective": False, "verdict": "failed",
    }

    # 2(c). Empty canonical_ids on an ok call -> ok==1, cited_tools==[], effective=False, failed.
    use_ec, sources_ec = {}, {}
    empty_ids_record = {
        "allowed_tools": ["tool_search", "tool_call", "read_action_evidence_segment"],
        "calls": [{"tool": "read_action_evidence_segment", "outcome": "ok", "canonical_ids": []}],
    }
    pcc._record_tool_use(use_ec, empty_ids_record, empty_ids_record["calls"], sources_ec)
    assert use_ec["read_action_evidence_segment_ok"] == 1
    out_ec = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="tries citing note without broker canonical_ids",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-ec"],
        parameters={
            "ticket_id": "rt-ec",
            "action": "submit",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-ec"}],
        },
    )])
    pcc._record_tool_citations(use_ec, out_ec, sources_ec)
    assert use_ec["cited_tools"] == []
    cap_ec, _ = _eval_segment_cap(use_ec, out_ec)
    assert cap_ec == {"offered": True, "used": True, "effective": False, "verdict": "failed"}

    # 2(d). EOF empty continuation slice -> broker returns 200 with canonical_ref & 2 canonical_ids.
    def eof_reader(persona_id, *, tenant_id, ticket_id, kind, artifact_id, checksum=None,
                   expected_revision=None, offset_bytes=0, max_bytes=1200):
        return {
            "ticket_id": "rt-eof",
            "kind": "research_note",
            "artifact_id": "note-eof",
            "checksum": "e" * 64,
            "revision": 1,
            "excerpt": "",
            "excerpt_truncated": True,
            "excerpt_original_bytes": 40,
            "excerpt_offset_bytes": 40,
            "excerpt_kept_bytes": 0,
            "continuation_hint": {
                "kind": "research_note",
                "ticket_id": "rt-eof",
                "artifact_id": "note-eof",
                "checksum": "e" * 64,
                "next_offset_bytes": 40,
                "remaining_bytes": 0,
            },
        }

    _, broker_eof = _segment_broker_env(tmp_path / "eof", reader=eof_reader)
    run_eof = broker_eof.register_run(PID, broker_mod.PURPOSE_DAILY_CYCLE, "daily-eof", tenant_id="tenant-dev")
    sk_eof = f"agent:{PID}:openresponses-user:daily-eof"
    r_eof = _broker_segment_call(
        broker_eof, session_key=sk_eof, run_id="gw-eof-1", tool_call_id="tc-eof-1",
        params={"ticket_id": "rt-eof", "kind": "research_note", "artifact_id": "note-eof",
                "checksum": "e" * 64, "offset_bytes": 40},
    )
    assert r_eof.status_code == 200
    assert r_eof.body["result"]["canonical_ref"] == "research_note:note-eof"
    assert r_eof.body["result"]["canonical_ids"] == ["research_ticket:rt-eof", "research_note:note-eof"]
    assert len(r_eof.body["result"]["canonical_ids"]) == 2
    record_eof = broker_eof.run_record(run_eof["run_ref"])

    use_eof_uncited, sources_eof_uncited = {}, {}
    pcc._record_tool_use(use_eof_uncited, record_eof, record_eof["calls"], sources_eof_uncited)
    assert use_eof_uncited["read_action_evidence_segment_ok"] == 1
    out_eof_uncited = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="no_action", reason="eof read uncited", evidence_refs=[],
        case_file_item_ids=["facts:pool_shortfall:1"],
    )])
    pcc._record_tool_citations(use_eof_uncited, out_eof_uncited, sources_eof_uncited)
    cap_eof_uncited, _ = _eval_segment_cap(use_eof_uncited, out_eof_uncited)
    assert cap_eof_uncited == {"offered": True, "used": True, "effective": False, "verdict": "failed"}

    use_eof_cited, sources_eof_cited = {}, {}
    pcc._record_tool_use(use_eof_cited, record_eof, record_eof["calls"], sources_eof_cited)
    assert use_eof_cited["read_action_evidence_segment_ok"] == 1
    out_eof_cited = pcc.CaseFileTurnOutput(proposals=[pcc.CaseFileProposal(
        kind="meeting_action",
        reason="eof slice verified and cited",
        evidence_refs=[],
        case_file_item_ids=["facts:meeting_action_ticket:rt-eof"],
        parameters={
            "ticket_id": "rt-eof",
            "action": "submit",
            "evidence_refs": [{"kind": "research_note", "artifact_id": "note-eof", "checksum": "e" * 64}],
        },
    )])
    pcc._record_tool_citations(use_eof_cited, out_eof_cited, sources_eof_cited)
    cap_eof_cited, _ = _eval_segment_cap(use_eof_cited, out_eof_cited)
    assert cap_eof_cited == {"offered": True, "used": True, "effective": True, "verdict": "passed"}
