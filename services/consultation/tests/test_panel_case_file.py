"""Case-file composition and citation rejection through the real panel entry."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from services.consultation import workflow_executor as wf
from services.consultation.client import ConsultationServiceClient
from services.consultation.provider import QualifiedContribution
from services.consultation.tests.test_persona_panel_integration import (
    CANDIDATE_CHECKSUM, CANDIDATE_REF, INITIATOR, SERVICE_TOKEN, TENANT, _bootstrap, _config, _get,
    _provider, _provider_fake, stack, trial_admission_panel, triggers,
)
from services.consultation.workflow_state import WorkflowStateStore

# Capture all adapter-local modules together so root pytest's service isolation
# restores the same provider/provisioner pair when this module runs.
import sys
from pathlib import Path
_ADAPTER = Path(__file__).resolve().parents[2] / "openclaw-gateway-adapter"
sys.path.insert(0, str(_ADAPTER))
import consult_agent_provisioning as provisioning
from consultation_provider import create_app, consult_agent_id, CONSULTATION_CONTRIBUTION_PATH
from main import _OPENCLAW_AGENT_WORKSPACE_ROOT, _PERSONA_OPINION_RUNTIME_POLICY


def _digest(ref=CANDIDATE_REF, checksum=CANDIDATE_CHECKSUM):
    return hashlib.sha256(f"{ref}|{checksum}".encode()).hexdigest()


@pytest.mark.parametrize("canary", [False, True], ids=["trial-admission", "canary-candidacy"])
def test_panel_composes_case_and_rejects_uncited_answer(stack, canary):
    _bootstrap(stack)
    red = triggers.RED_TEAM_PERSONA_ID
    risk = triggers.RISK_PERSONA_ID
    # Canary's target is a persona, NOT a member registry id. No case fields
    # are added by the caller (same shape as persona-evaluator candidacy_panel).
    if canary:
        target = INITIATOR
        requirement = triggers.required_consultation(
            "trial_admission", target, initiator_persona_id=INITIATOR,
            touches=("paper_canary_candidacy",), target_version="ranking-snapshot-7")
        panel_kwargs = {"persona_id": INITIATOR}
    else:
        target = CANDIDATE_REF
        requirement, panel_kwargs = trial_admission_panel()
    answers = {p.persona_id: "approve" for p in requirement.participants}
    invalid_persona = red if canary else risk
    with _provider_fake(answers, uncited=(invalid_persona,)) as fake:
        config = _config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute")
        created = ConsultationServiceClient(
            base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT
        ).open_persona_panel(requirement, trace_id="trace-case", **panel_kwargs)
        state = WorkflowStateStore(config.state_path)
        result = wf.run_tick(config=config, state=state, provider=_provider(config))
    assert result["completed"] == 1, result
    cases = [c["payload"]["request"]["case_file"] for c in fake.calls]
    assert len(cases) == len(answers) and all(c == cases[0] for c in cases)
    case = cases[0]
    assert case["subject"]["member_artifact_refs"] == (["reg-member"] if canary else [target])
    assert fake.calls[0]["payload"]["request"]["case_file_binding"]["gated_decision"] == requirement.to_panel_metadata()["gated_decision"]
    import jsonschema
    from pathlib import Path
    jsonschema.validate(case, json.loads((Path(wf.decision_case.__file__).with_name("case_file.schema.json")).read_text()))
    assert "momentum" in case["lesson_query"]["query"]
    assert (target if canary else requirement.decision_id) in case["lesson_query"]["query"]
    if canary:
        assert "paper_canary_candidacy" in case["lesson_query"]["query"]
    body = {k: v for k, v in case.items() if k not in {"case_file_id", "digest"}}
    assert case["digest"] == hashlib.sha256(json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    rid = created["request_id"]
    transcript = _get(stack["api"], f"/api/consult/requests/{rid}/transcript")
    attached = next(e for e in transcript["events"] if e["event_type"] == "panel_case_file_attached")
    assert attached["content"]["case_file"] == case
    rejected = [e for e in transcript["events"] if e["event_type"] == "panel_contribution_rejected"]
    assert [e["content"]["reason"] for e in rejected] == ["claim_uncited"]
    synthesis = next(e["content"] for e in transcript["events"] if e["event_type"] == "panel_synthesis")
    assert synthesis["gate"]["operator_decision_required"] is True
    assert synthesis["rejected_contributions"][0]["persona_id"] == invalid_persona
    accepted = [e for e in transcript["events"] if e["event_type"] == "persona_contribution"]
    assert {e["actor"]["actor_id"] for e in accepted} == set(answers) - {invalid_persona}
    assert all(e["content"]["claims"][0]["evidence_refs"] for e in accepted)
    memo = _get(stack["api"], f"/api/consult/memos?request_id={rid}")[0]
    assert case["case_file_id"] in memo["summary"] and case["digest"] in memo["summary"]
    assert f"{invalid_persona} (" not in memo["summary"]
    assert "Invalid contributions excluded" in memo["summary"]


def _contribution():
    return QualifiedContribution.from_payload({
        "contribution_id": "c1", "tenant_id": "t1", "request_id": "r1",
        "participant_type": "persona", "participant_ref": "p1", "summary": "summary",
        "recommendation": "approve", "confidence": .7,
        "event_content": {"claims": [{"claim": "bounded claim", "evidence_refs": ["item-1"]}],
                          "summary_evidence_refs": ["item-1"],
                          "interpretation": {"mode": "fallback", "reason": "broker_disabled", "citations": []}},
        "evidence": [{"id": "item-1", "evidence_type": "case_file_item", "link": "casefile://1"}],
        "findings": []}, expected_tenant_id="t1", expected_request_id="r1")


CASE = {"subject": {"tenant_id": "t1"}, "groups": {"facts": {
    "items": [{"item_id": "item-1", "subject_fields": {"strategy_id": "momentum"}}]}}}


@pytest.mark.parametrize("change,reason", [
    ({"claims": []}, "claims_missing"),
    ({"claims": [{"claim": "uncited"}]}, "claim_uncited"),
    ({"claims": [{"claim": "forged", "evidence_refs": ["other-file-item"]}]}, "case_item_unknown"),
    ({"summary_evidence_refs": []}, "claim_uncited"),
    ({"claims": [{"claim": "wrong subject", "evidence_refs": ["item-1"],
                  "subject_fields": {"strategy_id": "carry"}}]}, "claim_subject_mismatch"),
    ({"claims": [{"claim": "bad subject", "evidence_refs": ["item-1"],
                  "subject_fields": ["momentum"]}]}, "claim_subject_malformed"),
    ({"other_claim": "smuggled assertion"}, "unvalidated_claim_fields"),
])
def test_per_claim_citations_cannot_be_replaced_by_global_evidence(change, reason):
    contribution = _contribution()
    assert wf._case_file_rejection(contribution, CASE) is None
    changed = replace(contribution, event_content={**contribution.event_content, **change})
    assert wf._case_file_rejection(changed, CASE) == reason


@pytest.mark.parametrize("record,reason", [
    (None, "interpretation_missing"),
    ({"mode": "interpretation", "text": "t", "citations": ["c"] * 13, "run_ref": "r"}, "interpretation_too_many_citations"),
    ({"mode": "interpretation", "text": "", "citations": [], "run_ref": "r"}, "interpretation_incomplete"),
    ({"mode": "fallback", "citations": []}, "interpretation_fallback_reason_missing"),
    ({"mode": "guess", "citations": []}, "interpretation_mode_unknown"),
])
def test_interpretation_record_is_required_and_bounded(record, reason):
    content = {k: v for k, v in _contribution().event_content.items() if k != "interpretation"}
    if record is not None:
        content["interpretation"] = record
    assert wf._case_file_rejection(replace(_contribution(), event_content=content), CASE) == reason


def test_uncited_finding_is_invalid():
    contribution = replace(_contribution(), findings=({"claim": "finding", "evidence_refs": []},))
    assert wf._case_file_rejection(contribution, CASE) == "claim_uncited"


def test_all_invalid_participants_leave_operator_hold():
    gate, summary, recommendation, findings, confidence = wf._synthesize(
        [{"persona_id": "risk", "role": "risk_reviewer", "may_veto": True}], [])
    assert gate["operator_decision_required"] and recommendation == "escalate"
    assert confidence == 0


def test_missing_owner_records_reason_and_calls_no_agent(stack, monkeypatch):
    monkeypatch.delenv("PANTHEON_REGISTRY_API_URL")
    requirement, panel_kwargs = trial_admission_panel()
    with _provider_fake({INITIATOR: "approve", triggers.RISK_PERSONA_ID: "approve"}) as fake:
        config = _config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute")
        created = ConsultationServiceClient(base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT).open_persona_panel(
            requirement, trace_id="trace-missing", **panel_kwargs)
        result = wf.run_tick(config=config, state=WorkflowStateStore(config.state_path), provider=_provider(config))
    assert result["completed"] == 0 and not fake.calls
    transcript = _get(stack["api"], f"/api/consult/requests/{created['request_id']}/transcript")
    failure = next(e for e in transcript["events"] if e["event_type"] == "panel_case_file_unavailable")
    assert "owner_unconfigured" in failure["content"]["reason"]


@pytest.mark.parametrize("canary,memory_available", [(False, True), (True, True), (True, False)])
def test_real_adapter_receives_case_and_queries_each_personas_own_memory(stack, canary, memory_available, monkeypatch):
    """Case-file routing with preprovisioned agent/owner-read boundary doubles."""
    from types import SimpleNamespace
    from services.consultation.tests.test_persona_panel_integration import _serve, PROVIDER_TOKEN

    if canary:
        requirement = triggers.required_consultation(
            "trial_admission", INITIATOR, initiator_persona_id=INITIATOR,
            touches=("paper_canary_candidacy",))
        panel_kwargs = {"persona_id": INITIATOR}
    else:
        requirement, panel_kwargs = trial_admission_panel()
    personas = [p.persona_id for p in requirement.participants]
    queries, prompts = [], []

    def memory(tenant, persona, session, query):
        queries.append((tenant, persona, query))
        if not memory_available:
            return None
        def hit(pid, scope, text):
            return {"type": "persona", "relevance_score": 1., "entry": {
                "memory_id": "memory-" + text, "persona_id": pid, "tenant_id": tenant,
                "relevance_scope": scope, "memory_type": "lesson", "content": {"summary": text}}}
        return {"hits": [hit(persona, "persona_and_committee", "SHARED-" + persona),
                         hit(persona, "persona_private", "PRIVATE-SENTINEL"),
                         hit("persona-stranger", "persona_and_committee", "OTHER-PERSONA-SENTINEL")]}

    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(stack["root"] / "agents.lock"))
    monkeypatch.setattr(provisioning, "_persona_record", lambda tenant, persona: {"tenant_id": tenant})

    class Gateway:
        def _gateway_call(self, method, **kwargs):
            assert method == "config.get"  # already provisioned: ensure must be a no-op
            return {"valid": True, "hash": "ready", "config": {"agents": {"list": [
                {"id": "main", "default": True}, *[
                    {"id": consult_agent_id(TENANT, p), **_PERSONA_OPINION_RUNTIME_POLICY,
                     "workspace": str(_OPENCLAW_AGENT_WORKSPACE_ROOT / consult_agent_id(TENANT, p))}
                    for p in personas]]}}}

        def gateway_agents_list(self, **kwargs):
            return [{"id": consult_agent_id(TENANT, p)} for p in personas]

        def invoke(self, prompt, **kwargs):
            prompts.append(prompt)
            envelope = json.loads(prompt.split("Consultation envelope JSON: ", 1)[1])
            request = envelope["request"]
            persona = request["participant"]["persona_id"]
            assert "SHARED-" + persona in prompt
            assert "PRIVATE-SENTINEL" not in prompt and "OTHER-PERSONA-SENTINEL" not in prompt
            assert all("SHARED-" + p not in prompt for p in personas if p != persona)
            assert "case_file_id" in prompt and "summary_evidence_refs" in prompt
            case = request["case_file"]
            item = case["groups"]["facts"]["items"][0]["item_id"]
            refs = [] if persona == INITIATOR else [item]
            answer = _contribution().to_dict()
            answer.update(tenant_id=TENANT, request_id=envelope["request_id"],
                          contribution_id="gateway-" + persona, participant_ref=persona,
                          event_content={"claims": [{"claim": "owner-backed claim", "evidence_refs": refs}],
                                         "summary_evidence_refs": refs},
                          evidence=[{"id": item, "evidence_type": "case_file_item", "link": "casefile://item"}])
            return SimpleNamespace(status="completed", output={
                "agent_id": kwargs["agent_id"], "json_events": [{"item": {"text": json.dumps(answer)}}]})

    adapter = create_app(provider=Gateway(), committee_memory_fetcher=memory,
                         provider_token=PROVIDER_TOKEN, expected_service_actor=wf.CONSUMER_NAME,
                         replay_path=stack["root"] / "adapter-replay.sqlite3")
    with _serve(adapter) as url:
        config = _config(stack, url + CONSULTATION_CONTRIBUTION_PATH)
        created = ConsultationServiceClient(base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT).open_persona_panel(
            requirement, trace_id="trace-gateway", **panel_kwargs)
        result = wf.run_tick(config=config, state=WorkflowStateStore(config.state_path), provider=_provider(config))
    if not memory_available:
        assert result["completed"] == 0 and not prompts
        assert "panel committee memory retrieval unavailable" in json.dumps(result)
        return
    assert result["completed"] == 1, result
    assert {(t, p) for t, p, q in queries} == {(TENANT, p) for p in personas}
    assert all("momentum" in q and "2330" in q and "trial admission" in q for t, p, q in queries)
    assert len(prompts) == len(personas)
    transcript = _get(stack["api"], f"/api/consult/requests/{created['request_id']}/transcript")
    rejection = next(e["content"] for e in transcript["events"] if e["event_type"] == "panel_contribution_rejected")
    assert rejection["persona_id"] == INITIATOR and rejection["reason"] == "claim_uncited"


def test_cross_tenant_registry_subject_is_rejected(stack, monkeypatch):
    real = wf.decision_case.http_json

    def other_tenant(endpoint, path, **kwargs):
        result = real(endpoint, path, **kwargs)
        if path.startswith("/api/registry/entries/"):
            return {**result, "tenant_id": "tenant-other"}
        return result

    monkeypatch.setattr(wf.decision_case, "http_json", other_tenant)
    config = _config(stack, "http://unused")
    with pytest.raises(wf.WorkflowBlocked, match="tenant binding mismatch"):
        wf._compose_panel_case_file(config, {
            "from_persona_id": INITIATOR, "request_id": "r1",
            "evidence_refs": ["ooda://p", CANDIDATE_REF],
            "metadata": {"panel": {"touches": []}}},
            {"type": "trial_admission", "id": "trial-admission-x", "candidate_digest": _digest()})


def test_deployed_consultation_supplies_case_file_owners():
    from pathlib import Path
    import yaml
    env = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]["consultation-svc"]["environment"]
    owners = wf.decision_case.Owners.from_env(env)
    assert all(getattr(owners, name) is not None for name in (
        "registry", "pool", "research", "telemetry", "memory", "search"))
    # Unset deployment credentials/context must stay empty, never become
    # a local service token or a privileged role.
    assert env["PANTHEON_PERSONA_SERVICE_TOKEN"] == "${PANTHEON_PERSONA_SERVICE_TOKEN:-}"
    assert env["PANTHEON_MEMORY_ACTOR_ID"] == "${PANTHEON_MEMORY_ACTOR_ID:-}"
    assert env["PANTHEON_MEMORY_ACTOR_ROLES"] == "${PANTHEON_MEMORY_ACTOR_ROLES:-}"


@pytest.mark.parametrize("key", ["PANTHEON_MEMORY_ACTOR_ID", "PANTHEON_MEMORY_ACTOR_ROLES"])
def test_case_composition_requires_explicit_caller_context(stack, monkeypatch, key):
    monkeypatch.delenv(key)
    with pytest.raises(wf.WorkflowBlocked, match="caller_context_missing"):
        wf._compose_panel_case_file(_config(stack, "http://unused"), {
            "request_id": "missing-context", "from_persona_id": INITIATOR,
            "evidence_refs": ["ooda://p", CANDIDATE_REF], "metadata": {"panel": {"touches": []}},
        }, {"type": "trial_admission", "id": "trial-admission-x", "candidate_digest": _digest()})


# ---- RETRIEVAL-CASE-FILE-QUERY-ATTRIBUTION-20261130 -------------------------

def _capture_search(monkeypatch):
    """Intercept only the composer's Search POST; every other owner read stays real."""
    real, searched = wf.decision_case.http_json, []

    def capturing(endpoint, path, **kwargs):
        if path == "/api/search/v2/query":
            searched.append(kwargs.get("body"))
            return {"retrieval_mode": "hybrid", "results": []}
        return real(endpoint, path, **kwargs)

    monkeypatch.setenv("PANTHEON_SEARCH_API_URL", "http://search.invalid")
    monkeypatch.setattr(wf.decision_case, "http_json", capturing)
    return searched


def test_panel_case_file_search_carries_decision_type_and_owned_request_id(stack, monkeypatch):
    searched = _capture_search(monkeypatch)
    _bootstrap(stack)
    requirement, panel_kwargs = trial_admission_panel()
    answers = {p.persona_id: "approve" for p in requirement.participants}
    with _provider_fake(answers) as fake:
        config = _config(stack, f"http://127.0.0.1:{fake.server_address[1]}/contribute")
        created = ConsultationServiceClient(
            base_url=stack["api"], token=SERVICE_TOKEN, tenant_id=TENANT
        ).open_persona_panel(requirement, trace_id="trace-attr", **panel_kwargs)
        wf.run_tick(config=config, state=WorkflowStateStore(config.state_path), provider=_provider(config))
    assert searched, "the panel case file must issue its Search query"
    for body in searched:
        assert body["caller_decision_type"] == "trial_admission"
        assert body["source_event_id"] == created["request_id"]
        assert body["request_id"] == f"case-file-consult-{created['request_id']}"
        assert body["persona_id"] == INITIATOR and body["retrieval_mode"] == "hybrid"


def test_meeting_case_file_search_carries_consult_and_owned_meeting_id(tmp_path, monkeypatch):
    from services.consultation import meetings as meetings_mod
    from services.consultation.store import ConsultationStore

    searched = []

    def owners_http(endpoint, path, **kwargs):
        if path == "/api/search/v2/query":
            searched.append(kwargs.get("body"))
            return {"retrieval_mode": "hybrid", "results": []}
        if path.endswith("/strategy-pool"):
            return {"pool_version": 1, "members": []}
        if path.endswith("/instruments"):  # empty pool: the persona record names the watched instrument
            return {"persona_id": "persona-alpha", "instruments": ["2330.TWSE"]}
        return {}

    monkeypatch.setattr(wf.decision_case, "http_json", owners_http)
    monkeypatch.setenv("PANTHEON_SEARCH_API_URL", "http://search.invalid")
    created, _ = meetings_mod.convene_persona_meeting(
        store=ConsultationStore(str(tmp_path / "attr")), workflow_state=WorkflowStateStore(tmp_path / "attr.sqlite3"),
        tenant_id=TENANT, persona_directory={},
        payload={"meeting_type": "MT-1", "topic": "Attribution review",
                 "convened_by": {"kind": "persona", "id": "persona-alpha"},
                 "participants": ["persona-alpha", "persona-risk-officer"],
                 "evidence_refs": [{"item_id": "m-1", "excerpt": "Observed drawdown is 0.12"}],
                 "iso_week": "2026-W48"})
    assert created["meeting_id"].startswith("mtg-")
    assert len(searched) == 1
    assert searched[0]["caller_decision_type"] == "consult"
    assert searched[0]["source_event_id"] == created["meeting_id"]
    assert searched[0]["request_id"] == f"case-file-meeting-{created['meeting_id']}"


# --- envelope_publication of an empty pool: the subject is the removed members still running ---

def _publication_owners(monkeypatch, members, pins, *, history_status="published"):
    calls = []

    def owners_http(endpoint, path, **kwargs):
        calls.append(path)
        if path.endswith("/strategy-pool"):
            return {"pool_version": 17, "members": members}
        if path.endswith("/strategy-pool/publish-history"):
            return {"data": {"published": {"16": {
                "pool_version": 16, "status": history_status,
                "members": [{"artifact_ref": r} for r in pins]}}}}
        if path.startswith("/api/registry/entries/"):
            ref = path.rsplit("/", 1)[1]
            return {"registry_id": ref, "tenant_id": TENANT, "strategy_id": "drawdown",
                    "metadata": {"underlyings": ["2330"], "instrument_class": "equity"}}
        return {}

    monkeypatch.setattr(wf.decision_case, "http_json", owners_http)
    monkeypatch.setenv("PANTHEON_PERSONA_API_URL", "http://persona.invalid")
    monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", "http://registry.invalid")
    monkeypatch.setenv(wf.PUBLISH_HISTORY_URL_ENV, "http://bff.invalid")
    return calls


def _compose_publication(stack):
    return wf._compose_panel_case_file(_config(stack, "http://unused"), {
        "from_persona_id": INITIATOR, "request_id": "r-pub",
        "metadata": {"panel": {"touches": []}}},
        {"type": "envelope_publication", "id": "envelope-publication-x", "target_version": "17"})


def test_empty_pool_publication_subject_is_removed_member_still_running(stack, monkeypatch):
    _publication_owners(monkeypatch, [{"artifact_ref": "reg-gone", "stage": "removed"}], ["reg-gone"])
    case = _compose_publication(stack)
    assert case["subject"]["member_artifact_refs"] == ["reg-gone"]


def test_live_pool_publication_subject_is_unchanged(stack, monkeypatch):
    calls = _publication_owners(monkeypatch, [
        {"artifact_ref": "reg-live", "stage": "active"},
        {"artifact_ref": "reg-gone", "stage": "removed"}], ["reg-gone", "reg-live"])
    case = _compose_publication(stack)
    assert case["subject"]["member_artifact_refs"] == ["reg-live"]
    assert not any(c.endswith("/publish-history") for c in calls)


def test_member_removed_earlier_and_not_running_is_not_in_subject(stack, monkeypatch):
    _publication_owners(monkeypatch, [
        {"artifact_ref": "reg-old", "stage": "removed"},
        {"artifact_ref": "reg-gone", "stage": "removed"}], ["reg-gone"])
    assert _compose_publication(stack)["subject"]["member_artifact_refs"] == ["reg-gone"]


@pytest.mark.parametrize("pins,status", [([], "published"), (["reg-old"], "dispatched")])
def test_empty_pool_with_nothing_running_blocks_with_named_reason(stack, monkeypatch, pins, status):
    _publication_owners(monkeypatch, [{"artifact_ref": "reg-gone", "stage": "removed"}], pins,
                        history_status=status)
    with pytest.raises(wf.WorkflowBlocked, match="running envelope holds no removed member"):
        _compose_publication(stack)


def test_empty_pool_without_publish_history_owner_names_the_gap(stack, monkeypatch):
    _publication_owners(monkeypatch, [{"artifact_ref": "reg-gone", "stage": "removed"}], ["reg-gone"])
    monkeypatch.delenv(wf.PUBLISH_HISTORY_URL_ENV)
    with pytest.raises(wf.WorkflowBlocked, match="publish history owner unconfigured"):
        _compose_publication(stack)


# --- trial_admission subject is the candidate artifact the request carries, not the decision id ---

def _registry_paths(monkeypatch):
    real, paths = wf.decision_case.http_json, []

    def spy(endpoint, path, **kwargs):
        paths.append(path)
        return real(endpoint, path, **kwargs)

    monkeypatch.setattr(wf.decision_case, "http_json", spy)
    return paths


def _request(evidence_refs):
    return {"from_persona_id": INITIATOR, "request_id": "r-trial", "evidence_refs": evidence_refs,
            "metadata": {"panel": {"touches": []}}}


def _decision(**over):
    requirement, kwargs = trial_admission_panel()
    gated = requirement.to_panel_metadata()["gated_decision"]
    return {**gated, **over}, kwargs


def test_trial_admission_composes_on_the_candidate_not_the_decision_id(stack, monkeypatch):
    paths = _registry_paths(monkeypatch)
    decision, kwargs = _decision()
    assert decision["id"].startswith("trial-admission-") and decision["candidate_digest"] == _digest()
    case = wf._compose_panel_case_file(_config(stack, "http://unused"), _request(kwargs["evidence_refs"]), decision)
    assert case["subject"]["member_artifact_refs"] == [CANDIDATE_REF]
    registry_reads = [p for p in paths if p.startswith("/api/registry/entries/")]
    assert set(registry_reads) == {"/api/registry/entries/" + CANDIDATE_REF}
    assert not any("trial-admission-" in p for p in paths)


def test_trial_admission_candidate_digest_mismatch_blocks(stack):
    decision, kwargs = _decision(candidate_digest=_digest(checksum="sha256:" + "d" * 64))
    with pytest.raises(wf.WorkflowBlocked, match="candidate digest mismatch"):
        wf._compose_panel_case_file(_config(stack, "http://unused"), _request(kwargs["evidence_refs"]), decision)


@pytest.mark.parametrize("refs", [["ooda://packet-1"], [], ["ooda://packet-1", "reg-a", "reg-b"]],
                         ids=["no-candidate", "empty", "two-candidates"])
def test_trial_admission_without_exactly_one_candidate_ref_blocks(stack, monkeypatch, refs):
    paths = _registry_paths(monkeypatch)
    decision, _ = _decision()
    with pytest.raises(wf.WorkflowBlocked, match="exactly one candidate artifact_ref"):
        wf._compose_panel_case_file(_config(stack, "http://unused"), _request(refs), decision)
    assert not any(p.startswith("/api/registry/entries/") for p in paths)

def test_publish_history_read_sends_the_issued_reader_token(stack, monkeypatch, tmp_path):
    seen = {}
    _publication_owners(monkeypatch, [{"artifact_ref": "reg-gone", "stage": "removed"}], ["reg-gone"])

    def owners_http(endpoint, path, **kwargs):
        if path.endswith("/publish-history"):
            seen["url"], seen["token"] = endpoint.base_url if hasattr(endpoint, "base_url") else endpoint.url, endpoint.token
            return {"data": {"published": {"16": {"pool_version": 16, "status": "published",
                                                  "members": [{"artifact_ref": "reg-gone"}]}}}}
        if path.endswith("/strategy-pool"):
            return {"pool_version": 17, "members": [{"artifact_ref": "reg-gone", "stage": "removed"}]}
        if path.startswith("/api/registry/entries/"):
            return {"registry_id": "reg-gone", "tenant_id": TENANT, "strategy_id": "drawdown",
                    "metadata": {"underlyings": ["2330"], "instrument_class": "equity"}}
        return {}

    monkeypatch.setattr(wf.decision_case, "http_json", owners_http)
    token_file = tmp_path / "history-token"
    token_file.write_text("issued-history-reader")
    token_file.chmod(0o600)
    monkeypatch.delenv(wf.CASE_FILE_PUBLISH_HISTORY_TOKEN_ENV, raising=False)
    monkeypatch.setenv(wf.CASE_FILE_PUBLISH_HISTORY_TOKEN_ENV + "_FILE", str(token_file))
    case = _compose_publication(stack)
    assert case["subject"]["member_artifact_refs"] == ["reg-gone"]
    assert seen["token"] == "issued-history-reader"


# --- registry read through the issued rotating file (CONSULT-REGISTRY-READ-TOKEN-FILE-20261210) -------------

_REGISTRY_SECRET = "registry-strict-secret-0123456789abcdef"


def _issued_registry_reader_token(secret=_REGISTRY_SECRET, issuer_name="reg-iss", audience="reg-aud"):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
    try:
        import issue_dev_paper_principals as issuer
    finally:
        sys.path.pop(0)
    values = issuer.issue_environment({
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": "tenant-dev",
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true", "PANTHEON_DEV_BFF_JWT_SECRET": secret,
        "PANTHEON_DEV_BFF_JWT_ISSUER": issuer_name, "PANTHEON_DEV_BFF_JWT_AUDIENCE": audience})
    return values["CONSULTATION_REGISTRY_READ_TOKEN"]


def _strict_registry(monkeypatch, seen):
    """Registry double running the real strict tenant verifier with the registry's read roles."""
    from fastapi import FastAPI, Header, HTTPException
    from services.deployment.auth import authenticate_tenant
    from services.runtime_auth_inbound import AuthError
    from services.registry.service import _REGISTRY_READ_ROLES
    for name, value in (("AUTH_MODE", "strict"), ("JWT_SECRET", _REGISTRY_SECRET),
                        ("JWT_ISSUER", "reg-iss"), ("JWT_AUDIENCE", "reg-aud")):
        monkeypatch.setenv("PANTHEON_REGISTRY_" + name, value)
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    app = FastAPI()

    @app.get("/api/registry/entries/{ref}")
    def entry(ref: str, authorization: str = Header(default=""), tenant_id: str = Header(alias="X-Tenant-Id")):
        try:
            binding = authenticate_tenant(authorization=authorization, tenant_id=tenant_id,
                                          service_prefix="REGISTRY", required_roles=_REGISTRY_READ_ROLES)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        seen.append(binding.actor_id)
        return {"registry_id": ref, "tenant_id": tenant_id, "strategy_id": "momentum",
                "artifact_type": "strategy_spec", "version": "1", "artifact_state": "candidate",
                "checksum": CANDIDATE_CHECKSUM,
                "metadata": {"underlyings": ["2330"], "instrument_class": "equity"},
                "evaluation_summary": {"sharpe": 1.1}}

    @app.get("/api/registry/strategies/{family}/entries")
    def history(family: str):
        return []

    return app


def _trial_case(stack):
    # The issued principal admits only the dev tenant, exactly as deployed.
    return wf._compose_panel_case_file(replace(_config(stack, "http://unused"), tenant_id="tenant-dev"), {
        "from_persona_id": INITIATOR, "request_id": "r-reg",
        "evidence_refs": ["ooda://p", CANDIDATE_REF], "metadata": {"panel": {"touches": []}}},
        {"type": "trial_admission", "id": "trial-admission-x", "candidate_digest": _digest()})


def _registry_token_file(tmp_path, monkeypatch, token):
    path = tmp_path / "CONSULTATION_REGISTRY_READ_TOKEN"
    path.write_text(token, encoding="utf-8")
    path.chmod(0o600)
    for key in ("PANTHEON_REGISTRY_SERVICE_TOKEN", "CONSULTATION_REGISTRY_READ_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PANTHEON_REGISTRY_SERVICE_TOKEN_FILE", str(path))
    return path


def test_registry_read_uses_issued_token_file_against_strict_registry_and_follows_rotation(
        stack, monkeypatch, tmp_path):
    from services.consultation.tests.test_persona_panel_integration import _serve
    seen = []
    with _serve(_strict_registry(monkeypatch, seen)) as registry_url:
        monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", registry_url)
        # A stale credential (signed by an old key) is refused by the strict registry ...
        stale = _issued_registry_reader_token(secret="previous-registry-secret-0123456789abcdef")
        path = _registry_token_file(tmp_path, monkeypatch, stale)
        with pytest.raises(wf.WorkflowBlocked, match="http_401"):
            _trial_case(stack)
        assert seen == []
        # ... and once the issuer replaces the file content the same process uses the new token, no restart.
        issued = _issued_registry_reader_token()
        assert issued != stale
        path.write_text(issued + "\n", encoding="utf-8")
        case = _trial_case(stack)
        assert case["case_file_id"].startswith("casefile-")
        assert seen and set(seen) == {"pantheon-dev-consultation-registry-reader"}

        # Without any token the strict registry refuses and the panel names the missing credential.
        path.unlink()
        with pytest.raises(wf.WorkflowBlocked, match="registry owner credential missing"):
            _trial_case(stack)


def test_unreadable_registry_token_file_ends_in_named_credential_missing_reason(stack, monkeypatch, tmp_path):
    from services.consultation.tests.test_persona_panel_integration import _serve
    with _serve(_strict_registry(monkeypatch, [])) as registry_url:
        monkeypatch.setenv("PANTHEON_REGISTRY_API_URL", registry_url)
        for key in ("PANTHEON_REGISTRY_SERVICE_TOKEN", "CONSULTATION_REGISTRY_READ_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("PANTHEON_REGISTRY_SERVICE_TOKEN_FILE", str(tmp_path / "absent"))
        with pytest.raises(wf.WorkflowBlocked) as blocked:
            _trial_case(stack)
    assert "registry owner credential missing: PANTHEON_REGISTRY_SERVICE_TOKEN" in str(blocked.value)
    assert "http_401" in str(blocked.value)


def test_registry_credential_missing_dead_letter_is_auth_class_and_redrive_is_existing_code():
    from services.consultation.workflow_state import REDRIVE_AUTH, recoverable_kind
    reason = ("panel_case_file: registry owner credential missing: PANTHEON_REGISTRY_SERVICE_TOKEN "
              "(or PANTHEON_REGISTRY_SERVICE_TOKEN_FILE) is not configured for consultation-svc (http_401:missing Bearer token)")
    # Redrive itself (probe answers -> redriven once) is covered by
    # services/consultation/test_workflow_executor.py::test_hosted_shape_recovers_only_after_probes_pass_and_converges.
    assert recoverable_kind(reason) == REDRIVE_AUTH
