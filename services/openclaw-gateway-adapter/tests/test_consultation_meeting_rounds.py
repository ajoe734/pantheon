"""Tests for deliberative persona_meeting rounds at the OpenClaw consultation provider boundary."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

_ADAPTER_DIR = Path(__file__).resolve().parents[1]
if str(_ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(_ADAPTER_DIR))

from consultation_provider import (  # noqa: E402
    CONSULTATION_CONTRIBUTION_PATH,
    REQUIRED_OUTPUT,
    consult_agent_id,
    create_app,
)

TENANT = "tenant-meeting-rounds"
TOKEN = "meeting-provider-token"
ACTOR = "consultation-workflow-executor"

DENY_ALL = {
    "tools": {"allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}},
    "skills": [],
    "memorySearch": {"enabled": False, "sources": []},
    "contextInjection": "never",
}


class _ProviderDouble:
    def __init__(
        self,
        *,
        personas: tuple[str, ...] = ("persona-alpha", "persona-red-team", "persona-risk-officer"),
        policy: dict[str, Any] | None = None,
        provisioned: bool = True,
        event_content_override: dict[str, Any] | None = None,
    ) -> None:
        self.personas = personas
        self.policy = DENY_ALL if policy is None else policy
        self.provisioned = provisioned
        self.event_content_override = event_content_override
        self.prompts: list[str] = []
        self.invoked_agents: list[str | None] = []
        self.invocations: list[dict[str, Any]] = []

    def _gateway_call(self, method: str, **kwargs: Any) -> Any:
        assert method == "config.get"
        entries = (
            [{"id": consult_agent_id(TENANT, pid), **self.policy} for pid in self.personas]
            if self.provisioned
            else []
        )
        return {"valid": True, "config": {"agents": {"list": entries}}}

    def gateway_agents_list(self, **kwargs: Any) -> list[dict[str, Any]]:
        return (
            [{"id": consult_agent_id(TENANT, pid)} for pid in self.personas]
            if self.provisioned
            else []
        )

    def invoke_structured(self, prompt: str, **kwargs: Any) -> Any:
        raise AssertionError("persona_meeting turns must not use structured-extraction")

    def invoke(self, prompt: str, **kwargs: Any) -> Any:
        agent_id = kwargs.get("agent_id")
        self.invoked_agents.append(agent_id)
        self.prompts.append(prompt)
        self.invocations.append(kwargs)
        persona_id = next(
            (pid for pid in self.personas if consult_agent_id(TENANT, pid) == agent_id),
            self.personas[0],
        )
        event_content = self.event_content_override or {
            "stance": "approve_with_conditions",
            "confidence": 0.82,
            "citations": ["facts:item:1"],
            "claims": [{"claim": f"{persona_id} claim", "evidence_refs": ["facts:item:1"]}],
            "summary_evidence_refs": ["facts:item:1"],
            "accepted": ["role:chair|style:momentum#1"],
            "disputed": ["sizing assumption"],
            "changed": True,
        }
        contribution = {
            "contribution_id": f"contrib-mtg-{persona_id}-{len(self.prompts)}",
            "tenant_id": TENANT,
            "request_id": "mtg-1",
            "participant_type": "persona",
            "participant_ref": persona_id,
            "author_type": "persona",
            "summary": f"{persona_id} round contribution",
            "recommendation": "approve_with_conditions",
            "confidence": 0.82,
            "event_type": "meeting_round_position",
            "event_content": event_content,
            "evidence": [
                {
                    "id": "facts:item:1",
                    "evidence_type": "meeting_evidence",
                    "link": "artifact://mtg-1/facts:item:1",
                }
            ],
            "findings": [],
        }
        return SimpleNamespace(
            status="completed",
            output={
                "agent_id": agent_id,
                "json_events": [{"item": {"text": json.dumps(contribution)}}],
            },
        )


def _post_turn(
    double: _ProviderDouble,
    tmp_path: Path,
    *,
    persona_id: str = "persona-alpha",
    role: str = "chair",
    meeting: dict[str, Any] | None,
    case_file: dict[str, Any] | None = None,
    memory_fetcher: Any = None,
    idem_key: str = "idem-1",
) -> Any:
    app = create_app(
        committee_memory_fetcher=memory_fetcher or (lambda *a: None),
        provider=double,
        provider_token=TOKEN,
        expected_service_actor=ACTOR,
        replay_path=tmp_path / "replays.sqlite3",
    )
    cf = case_file or {
        "groups": {
            "facts": {
                "status": "ok",
                "items": [{"item_id": "facts:item:1", "excerpt": "Pool Sharpe 1.4"}],
            }
        }
    }
    context = {"meeting": meeting} if meeting is not None else {}
    if meeting is None:
        cf = {**cf, "subject": {"tenant_id": TENANT, "persona_id": persona_id},
              "lesson_query": {"query": "Review the decision evidence"}}
        digest = hashlib.sha256(json.dumps(cf, sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False).encode()).hexdigest()
        cf = {**cf, "digest": digest, "case_file_id": f"casefile-{digest[:24]}"}
        context = {
            "metadata": {"panel": {"initiator_persona_id": persona_id, "gated_decision": "publish"}},
            "case_file_binding": {"request_id": "mtg-1", "initiator_persona_id": persona_id,
                                  "gated_decision": "publish", "digest": digest,
                                  "case_file_id": cf["case_file_id"]},
        }
    return TestClient(app).post(
        CONSULTATION_CONTRIBUTION_PATH,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "X-Pantheon-Service-Actor": ACTOR,
            "X-Pantheon-Tenant-Id": TENANT,
            "Idempotency-Key": idem_key,
        },
        json={
            "tenant_id": TENANT,
            "request_id": "mtg-1",
            "required_output": REQUIRED_OUTPUT,
            "request": {
                "tenant_id": TENANT,
                "request_id": "mtg-1",
                "consultation_type": "persona_meeting" if meeting is not None else "panel",
                "case_file": cf,
                "participant": {
                    "persona_id": persona_id,
                    "role": role,
                    "style": "momentum",
                    "agent": "persona_own_agent",
                },
                **context,
            },
        },
    )


class _AnswerSequenceProvider(_ProviderDouble):
    _timeout = 20

    def __init__(self, *answers: str) -> None:
        super().__init__()
        self.answers = answers

    def invoke(self, prompt: str, **kwargs: Any) -> Any:
        result = super().invoke(prompt, **kwargs)
        answer = self.answers[len(self.prompts) - 1]
        item = result.output["json_events"][0]["item"]
        if answer == "extra_brace":
            item["text"] += "}"
        elif answer == "two_objects":
            item["text"] += item["text"]
        elif answer == "fenced":
            item["text"] = "```json\n" + item["text"] + "\n```"
        elif answer == "schema_invalid":
            data = json.loads(item["text"])
            del data["summary"]
            item["text"] = json.dumps(data)
        elif answer == "attribution_mismatch":
            data = json.loads(item["text"])
            data["participant_ref"] = "persona-stranger"
            item["text"] = json.dumps(data)
        elif answer == "tool_calls":
            result.output["function_calls"] = [{"name": "unauthorized_tool"}]
            item["text"] += "}"  # Identity/tool checks must precede parsing.
        elif answer == "wrong_agent":
            result.output["agent_id"] = "main"
            item["text"] += "}"
        elif answer == "not_completed":
            result.status = "failed"
            item["text"] += "}"
        elif answer == "non_object_output":
            result.output = []
        elif answer == "non_object":
            item["text"] = "[]"
        elif answer == "spoofed_provenance":
            data = json.loads(item["text"])
            data["event_content"]["answer_format_reask"] = {"count": 99}
            item["text"] = json.dumps(data)
        elif answer != "valid":
            item["text"] = answer
        return result


_ROUND_2 = {
    "meeting_id": "mtg-1", "meeting_type": "MT-2", "round": 2,
    "prior_round_positions": [{"label": "role:chair|style:momentum#1", "role": "chair", "style": "momentum",
                               "stance": "approve_with_conditions", "confidence": 0.82,
                               "citations": ["facts:item:1"], "summary": "Check sizing"}],
}


@pytest.mark.parametrize("meeting", [_ROUND_2, None], ids=["meeting-round-2", "panel"])
@pytest.mark.parametrize("corrected", ["valid", "fenced"])
def test_extra_closing_brace_reasks_once_and_records_provenance(tmp_path, meeting, corrected):
    provider = _AnswerSequenceProvider("extra_brace", corrected)
    reply = _post_turn(provider, tmp_path, meeting=meeting, memory_fetcher=lambda *a: {"hits": []})
    assert reply.status_code == 200, reply.text
    assert len(provider.prompts) == 2
    assert provider.invoked_agents == [consult_agent_id(TENANT, "persona-alpha")] * 2
    first, second = provider.invocations
    assert {k: v for k, v in second.items() if k != "timeout_seconds"} == first
    assert 0 < second["timeout_seconds"] <= provider._timeout
    assert "JSONDecodeError: Extra data at character position " in provider.prompts[1]
    assert "exactly one JSON object" in provider.prompts[1]
    provenance = reply.json()["contribution"]["event_content"]["answer_format_reask"]
    assert provenance == {"count": 1, "message": "Extra data", "position": provenance["position"]}
    assert f"position {provenance['position']}" in provider.prompts[1]
    # Durable replay returns the corrected contribution, without another ask.
    replay = _post_turn(provider, tmp_path, meeting=meeting, memory_fetcher=lambda *a: {"hits": []})
    assert replay.json() == reply.json()
    assert len(provider.prompts) == 2


@pytest.mark.parametrize("meeting", [_ROUND_2, None], ids=["meeting-round-2", "panel"])
@pytest.mark.parametrize("malformed", ["extra_brace", "two_objects", "{\"unterminated\":"])
def test_two_malformed_answers_keep_existing_json_error(tmp_path, meeting, malformed):
    provider = _AnswerSequenceProvider(malformed, malformed)
    reply = _post_turn(provider, tmp_path, meeting=meeting, memory_fetcher=lambda *a: {"hits": []})
    assert reply.status_code == 502
    assert reply.json()["reason"] == "persona agent answer is not valid JSON"
    assert reply.json()["retryable"] is True
    assert len(provider.prompts) == 2


@pytest.mark.parametrize("answer, error", [
    ("valid", None), ("spoofed_provenance", None),
    ("schema_invalid", "provider response is missing summary"),
    ("non_object", "persona agent answer must be a JSON object"),
    ("attribution_mismatch", "persona agent attribution must be the asked persona"),
    ("tool_calls", "persona consultation must not emit tool calls"),
    ("wrong_agent", "persona consultation output did not come from the persona's consultation agent"),
    ("not_completed", "OpenClaw persona agent did not complete"),
    ("non_object_output", "OpenClaw provider output must be an object"),
])
@pytest.mark.parametrize("after_reask", [False, True])
def test_only_parse_failure_reasks_and_corrected_answer_keeps_all_checks(tmp_path, answer, error, after_reask):
    provider = _AnswerSequenceProvider(*(["extra_brace"] if after_reask else []), answer)
    reply = _post_turn(provider, tmp_path, meeting=_ROUND_2)
    assert len(provider.prompts) == (2 if after_reask else 1)
    if error:
        assert reply.status_code == 502
        assert reply.json()["reason"] == error
    else:
        assert reply.status_code == 200, reply.text
        event = reply.json()["contribution"]["event_content"]
        assert ("answer_format_reask" in event) is after_reask
        if after_reask:
            assert event["answer_format_reask"]["count"] == 1


@pytest.mark.parametrize("elapsed", [19.0, 20.0, 21.0])
def test_no_time_for_reask_keeps_existing_error(tmp_path, monkeypatch, elapsed):
    import consultation_provider as cp
    clock = iter([100.0, 100.0 + elapsed])
    monkeypatch.setattr(cp, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    provider = _AnswerSequenceProvider("extra_brace")
    reply = _post_turn(provider, tmp_path, meeting=_ROUND_2)
    assert reply.status_code == 502
    assert reply.json()["reason"] == "persona agent answer is not valid JSON"
    assert len(provider.prompts) == 1


def test_reask_receives_only_remaining_original_budget(tmp_path, monkeypatch):
    import consultation_provider as cp
    clock = iter([100.0, 112.0])
    monkeypatch.setattr(cp, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    provider = _AnswerSequenceProvider("extra_brace", "valid")
    reply = _post_turn(provider, tmp_path, meeting=_ROUND_2)
    assert reply.status_code == 200, reply.text
    assert provider.invocations[1]["timeout_seconds"] == 8.0


def test_round_1_independent_position_and_12_committee_memory_limit(tmp_path: Path) -> None:
    hits = [
        {
            "type": "persona",
            "relevance_score": 1.0,
            "entry": {
                "memory_id": f"m-{i}",
                "tenant_id": TENANT,
                "persona_id": "persona-alpha",
                "relevance_scope": "persona_and_committee",
                "memory_type": "lesson",
                "content": {"summary": f"COMMITTEE-FULL-{i}"},
            },
        }
        for i in range(15)
    ]
    hits.append(
        {
            "type": "persona",
            "relevance_score": 1.0,
            "entry": {
                "memory_id": "m-priv",
                "tenant_id": TENANT,
                "persona_id": "persona-alpha",
                "relevance_scope": "persona_private",
                "memory_type": "lesson",
                "content": {"summary": "PRIVATE-LEAK-SENTINEL"},
            },
        }
    )
    double = _ProviderDouble()
    resp = _post_turn(
        double,
        tmp_path,
        persona_id="persona-alpha",
        meeting={"meeting_id": "mtg-1", "meeting_type": "MT-1", "round": 1},
        memory_fetcher=lambda *a: {"hits": hits},
    )
    assert resp.status_code == 200, resp.text
    assert double.invoked_agents == [consult_agent_id(TENANT, "persona-alpha")]
    prompt = double.prompts[0]
    assert "Deliberative meeting MT-1 round 1 (independent position)" in prompt
    assert "COMMITTEE-FULL-0" in prompt
    assert "COMMITTEE-FULL-11" in prompt
    assert "COMMITTEE-FULL-12" not in prompt
    assert "PRIVATE-LEAK-SENTINEL" not in prompt


def test_round_1_rejects_prior_round_positions(tmp_path: Path) -> None:
    double = _ProviderDouble()
    resp = _post_turn(
        double,
        tmp_path,
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 1,
            "prior_round_positions": [
                {"label": "role:chair|style:momentum#1", "role": "chair", "style": "momentum", "stance": "approve"}
            ],
        },
    )
    assert resp.status_code == 502
    assert "round 1 must be independent" in resp.json()["reason"]
    assert not double.invoked_agents


def test_round_2_accepts_anonymised_positions_and_rejects_persona_id_leak(tmp_path: Path) -> None:
    double = _ProviderDouble()
    # Leaking persona_id in prior_round_positions is rejected
    bad_resp = _post_turn(
        double,
        tmp_path,
        idem_key="r2-bad",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 2,
            "prior_round_positions": [
                {
                    "label": "role:chair|style:momentum#1",
                    "persona_id": "persona-alpha",
                    "role": "chair",
                    "style": "momentum",
                    "stance": "approve",
                }
            ],
        },
    )
    assert bad_resp.status_code == 502
    assert "anonymised by role and style only" in bad_resp.json()["reason"]
    assert not double.invoked_agents

    # Properly anonymised Round 2 positions succeed
    ok_resp = _post_turn(
        double,
        tmp_path,
        idem_key="r2-ok",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 2,
            "prior_round_positions": [
                {
                    "label": "role:chair|style:momentum#1",
                    "role": "chair",
                    "style": "momentum",
                    "stance": "approve",
                    "confidence": 0.8,
                    "citations": ["facts:item:1"],
                }
            ],
        },
    )
    assert ok_resp.status_code == 200, ok_resp.text
    content = ok_resp.json()["contribution"]["event_content"]
    assert content["changed"] is True
    assert content["accepted"] == ["role:chair|style:momentum#1"]
    assert content["disputed"] == ["sizing assumption"]


def test_mt4_red_team_receives_luck_or_small_sample_or_confounder_mandate(tmp_path: Path) -> None:
    double = _ProviderDouble()
    resp = _post_turn(
        double,
        tmp_path,
        persona_id="persona-red-team",
        role="red_team",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-4",
            "round": 1,
            "assigned_case": "luck_or_small_sample_or_confounder",
        },
    )
    assert resp.status_code == 200, resp.text
    assert "MUST argue luck, small sample size, or a confounder" in double.prompts[0]


def test_round_3_requires_chair_new_evidence(tmp_path: Path) -> None:
    double = _ProviderDouble()
    no_ev = _post_turn(
        double,
        tmp_path,
        idem_key="r3-no-ev",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 3,
            "prior_round_positions": [
                {"label": "role:chair|style:momentum#1", "role": "chair", "style": "momentum", "stance": "approve"}
            ],
        },
    )
    assert no_ev.status_code == 502
    assert "round 3 requires new evidence" in no_ev.json()["reason"]

    with_ev = _post_turn(
        double,
        tmp_path,
        idem_key="r3-with-ev",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 3,
            "prior_round_positions": [
                {"label": "role:chair|style:momentum#1", "role": "chair", "style": "momentum", "stance": "approve"}
            ],
            "new_evidence": [{"item_id": "facts:new:1", "excerpt": "Updated decay alarm"}],
        },
    )
    assert with_ev.status_code == 200, with_ev.text


def test_private_memory_in_case_file_or_pre_read_is_refused(tmp_path: Path) -> None:
    double = _ProviderDouble()
    resp = _post_turn(
        double,
        tmp_path,
        idem_key="priv-pre",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 1,
            "own_pre_read": {
                "persona_id": "persona-alpha",
                "entries": [{"item_id": "p1", "relevance_scope": "persona_private"}],
            },
        },
    )
    assert resp.status_code == 502
    assert "private memory cannot enter" in resp.json()["reason"]
    assert not double.invoked_agents


def _extract_prompt_schema(prompt: str) -> dict[str, Any]:
    marker = "satisfying this JSON schema:\n"
    schema_line = prompt.split(marker, 1)[1].splitlines()[0]
    return json.loads(schema_line)


def test_round_1_round_2_and_chair_synthesis_prompt_schemas_validate_meeting_fields_and_fenced_json(
    tmp_path: Path,
) -> None:
    import jsonschema

    # 1. Round 1 prompt schema explicitly allows stance, citations, proposals, accepted, disputed, changed
    r1_double = _ProviderDouble(
        event_content_override={
            "stance": "approve_with_conditions",
            "confidence": 0.85,
            "citations": ["facts:item:1"],
            "claims": [{"claim": "Independent round 1 position", "evidence_refs": ["facts:item:1"]}],
            "summary_evidence_refs": ["facts:item:1"],
            "proposals": [
                {
                    "proposal_id": "prop-r1-1",
                    "kind": "research_demand",
                    "sponsor_persona_id": "persona-alpha",
                    "citations": ["facts:item:1"],
                    "payload": {"mandate": "momentum"},
                }
            ],
        }
    )
    r1_resp = _post_turn(
        r1_double,
        tmp_path,
        idem_key="schema-r1",
        meeting={"meeting_id": "mtg-1", "meeting_type": "MT-1", "round": 1},
    )
    assert r1_resp.status_code == 200, r1_resp.text
    r1_schema = _extract_prompt_schema(r1_double.prompts[0])
    r1_ec_schema = r1_schema["properties"]["event_content"]
    assert set(r1_ec_schema["required"]) >= {"stance", "citations", "claims", "summary_evidence_refs"}
    for field in ("stance", "citations", "proposals", "accepted", "disputed", "changed"):
        assert field in r1_ec_schema["properties"]
    r1_contrib = dict(r1_resp.json()["contribution"])
    r1_contrib.pop("author_type", None)
    r1_contrib["event_content"] = dict(r1_contrib["event_content"])
    r1_contrib["event_content"].pop("committee_memory_status", None)
    jsonschema.validate(r1_contrib, r1_schema)

    # 2. Round 2 prompt schema requires accepted, disputed, changed alongside stance, citations, claims, summary_evidence_refs
    r2_double = _ProviderDouble()
    r2_resp = _post_turn(
        r2_double,
        tmp_path,
        idem_key="schema-r2",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": 2,
            "prior_round_positions": [
                {
                    "label": "role:chair|style:momentum#1",
                    "role": "chair",
                    "style": "momentum",
                    "stance": "approve",
                    "confidence": 0.8,
                    "citations": ["facts:item:1"],
                }
            ],
        },
    )
    assert r2_resp.status_code == 200, r2_resp.text
    r2_schema = _extract_prompt_schema(r2_double.prompts[0])
    r2_ec_schema = r2_schema["properties"]["event_content"]
    assert set(r2_ec_schema["required"]) == {
        "stance",
        "citations",
        "claims",
        "summary_evidence_refs",
        "accepted",
        "disputed",
        "changed",
    }
    r2_contrib = dict(r2_resp.json()["contribution"])
    r2_contrib.pop("author_type", None)
    r2_contrib["event_content"] = dict(r2_contrib["event_content"])
    r2_contrib["event_content"].pop("committee_memory_status", None)
    jsonschema.validate(r2_contrib, r2_schema)

    # 3. Chair synthesis turn schema requires synthesis={summary, outcome, proposals} and _persona_response strips markdown code fences
    class _FencedSynthesisDouble(_ProviderDouble):
        def invoke(self, prompt: str, **kwargs: Any) -> Any:
            base = super().invoke(prompt, **kwargs)
            raw_json = base.output["json_events"][0]["item"]["text"]
            fenced = f"```json\n{raw_json}\n```\n"
            return SimpleNamespace(
                status="completed",
                output={
                    "agent_id": kwargs.get("agent_id"),
                    "json_events": [{"item": {"text": fenced}}],
                },
            )

    synth_double = _FencedSynthesisDouble(
        event_content_override={
            "claims": [{"claim": "Chair synthesis conclusion", "evidence_refs": ["facts:item:1"]}],
            "summary_evidence_refs": ["facts:item:1"],
            "synthesis": {
                "summary": "Chair synthesis with one sponsored research demand proposal",
                "outcome": "proposals_issued",
                "proposals": [
                    {
                        "proposal_id": "prop-mtg-1-1",
                        "kind": "research_demand",
                        "sponsor_persona_id": "persona-alpha",
                        "citations": ["facts:item:1"],
                        "payload": {
                            "mandate": "momentum",
                            "missing_datasets": [],
                            "tried_families": ["momentum"],
                            "short_measure": "effective_bets",
                            "pool_version": 1,
                        },
                    }
                ],
            },
        }
    )
    synth_resp = _post_turn(
        synth_double,
        tmp_path,
        idem_key="schema-synth-fenced",
        meeting={
            "meeting_id": "mtg-1",
            "meeting_type": "MT-1",
            "round": "synthesis",
            "phase": "synthesis",
        },
    )
    assert synth_resp.status_code == 200, synth_resp.text
    synth_schema = _extract_prompt_schema(synth_double.prompts[0])
    synth_ec_schema = synth_schema["properties"]["event_content"]
    assert "synthesis" in synth_ec_schema["required"]
    synth_obj_schema = synth_ec_schema["properties"]["synthesis"]
    assert set(synth_obj_schema["required"]) == {"summary", "outcome", "proposals"}
    assert set(synth_obj_schema["properties"]["outcome"]["enum"]) == {
        "proposals_issued",
        "completed_no_proposal",
        "no_testable_hypothesis",
        "actions_adopted",
        "REVIEW",
    }
    synth_contrib = dict(synth_resp.json()["contribution"])
    assert synth_contrib["event_content"]["synthesis"]["outcome"] == "proposals_issued"
    assert (
        synth_contrib["event_content"]["synthesis"]["proposals"][0]["sponsor_persona_id"]
        == "persona-alpha"
    )
    synth_contrib.pop("author_type", None)
    synth_contrib["event_content"] = dict(synth_contrib["event_content"])
    synth_contrib["event_content"].pop("committee_memory_status", None)
    jsonschema.validate(synth_contrib, synth_schema)


@pytest.mark.parametrize("round_value", [1, 2, "synthesis"])
@pytest.mark.parametrize("entries", [[], [{"item_id": "pmem-1", "summary": "SUPPLIED-PRE-READ-SENTINEL"}]])
def test_supplied_preread_skips_memory_fetch_even_when_empty(tmp_path, round_value, entries):
    double = _ProviderDouble()
    calls = []

    def fetch(*args):
        calls.append(args)
        raise AssertionError("pre-read must be used without another memory read")

    response = _post_turn(double, tmp_path, memory_fetcher=fetch, meeting={
        "meeting_id": "mtg-1", "meeting_type": "MT-1", "round": round_value,
        "own_pre_read": {"persona_id": "persona-alpha", "entries": entries},
        **({"prior_round_positions": []} if round_value == 2 else {}),
    })
    assert response.status_code == 200, response.text
    assert not calls and len(double.prompts) == 1
    if entries:
        assert "SUPPLIED-PRE-READ-SENTINEL" in double.prompts[0]


def test_absent_preread_still_fetches_memory(tmp_path):
    calls = []
    response = _post_turn(_ProviderDouble(), tmp_path, memory_fetcher=lambda *a: calls.append(a) or {"hits": []},
                          meeting={"meeting_id": "mtg-1", "meeting_type": "MT-1", "round": 1})
    assert response.status_code == 200, response.text
    assert len(calls) == 1 and calls[0][0:2] == (TENANT, "persona-alpha")


@pytest.mark.parametrize("shared_source", [None, "env", "file"])
def test_memory_token_fallback_keeps_actor_and_roles_aligned(tmp_path, monkeypatch, shared_source):
    # 2026-12-10: a configured adapter file now wins over the shared variables
    # (previously shared won); token, actor and roles still come from one identity.
    import consultation_provider as cp

    for name in ("PANTHEON_MEMORY_AUTH_TOKEN", "PANTHEON_MEMORY_AUTH_TOKEN_FILE",
                 "PANTHEON_MEMORY_ACTOR_ID", "PANTHEON_MEMORY_ACTOR_ROLES"):
        monkeypatch.setenv(name, "")
    adapter_file = tmp_path / "adapter-token"
    adapter_file.write_text("synthetic-adapter-token\n")
    adapter_file.chmod(0o600)
    monkeypatch.setenv("OPENCLAW_ADAPTER_MEMORY_TOKEN_FILE", str(adapter_file))
    monkeypatch.setenv("PANTHEON_OPENCLAW_MEMORY_ACTOR_ID", "adapter-reader")
    monkeypatch.setenv("PANTHEON_OPENCLAW_MEMORY_ACTOR_ROLES", "persona_memory_reader, researcher")
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory.invalid")
    if shared_source:
        monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ID", "shared-reader")
        monkeypatch.setenv("PANTHEON_MEMORY_ACTOR_ROLES", "consultation_session")
        if shared_source == "env":
            monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "synthetic-shared-token")
        else:
            shared_file = tmp_path / "shared-token"
            shared_file.write_text("synthetic-shared-token\n")
            monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", str(shared_file))
    calls = []
    monkeypatch.setattr(cp, "fetch_canonical_memory", lambda url, **kw: calls.append((url, kw)) or {"hits": []})
    assert cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "decision") == {"hits": []}
    url, params = calls[0]
    assert url == "http://memory.invalid"
    assert params["auth_token"] == "synthetic-adapter-token"
    assert params["actor_id"] == "adapter-reader"
    assert params["actor_roles"] == ["persona_memory_reader", "researcher"]
    assert params["timeout_seconds"] == 15.0
    assert params["scope"] == "both" and params["persona_id"] == "persona-alpha"
    adapter_file.write_text("synthetic-rotated-token\n")
    adapter_file.chmod(0o600)
    assert cp._memory_auth_token() == "synthetic-rotated-token"


def test_shared_variables_work_when_no_adapter_file(tmp_path, monkeypatch):
    import consultation_provider as cp

    monkeypatch.delenv("OPENCLAW_ADAPTER_MEMORY_TOKEN_FILE", raising=False)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "synthetic-shared-token")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", "")
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory.invalid")
    calls = []
    monkeypatch.setattr(cp, "fetch_canonical_memory", lambda url, **kw: calls.append(kw) or {"hits": []})
    cp._default_committee_memory_fetcher(TENANT, "persona-alpha", "s1", "decision")
    assert calls[0]["auth_token"] == "synthetic-shared-token"
    assert calls[0]["actor_id"] == "consultation-provider" and calls[0]["actor_roles"] == ["operator"]


def test_configured_missing_adapter_file_never_falls_back_to_shared(tmp_path, monkeypatch):
    # Replaces test_configured_missing_shared_token_file_does_not_downgrade_to_adapter:
    # the old expectation (shared file wins, missing shared file raises) is inverted.
    import consultation_provider as cp

    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "synthetic-shared-token")
    monkeypatch.setenv("OPENCLAW_ADAPTER_MEMORY_TOKEN_FILE", str(tmp_path / "missing-adapter"))
    with pytest.raises(RuntimeError):
        cp._memory_auth_token()


def test_normal_chair_provider_schema_carries_explicit_adoption_and_prior_results(tmp_path):
    import jsonschema
    action = {'source_action_id': 'chair-research-1', 'assignee': 'persona-alpha', 'assignee_kind': 'persona',
              'deliverable': 'Saved analysis', 'acceptance_criterion': 'Compare costs to the stated baseline',
              'next_review': 'MT-1 pool:persona-alpha 2026-W48', 'source_refs': ['facts:item:1']}
    event = {'claims': [{'claim': 'Adopt comparison', 'evidence_refs': ['facts:item:1']}],
             'summary_evidence_refs': ['facts:item:1'],
             'synthesis': {'summary': 'Explicitly adopt one research action, zero formal proposals',
                           'outcome': 'actions_adopted', 'proposals': [], 'actions': [action],
                           'action_reviews': []}}
    provider = _ProviderDouble(event_content_override=event)
    reply = _post_turn(provider, tmp_path, idem_key='explicit-adoption', meeting={
        'meeting_id': 'mtg-1', 'meeting_type': 'MT-1', 'round': 'synthesis', 'phase': 'synthesis',
        'prior_actions': [{'action_id': 'original-owner-ticket', 'state': 'submitted'}],
        'prior_action_evidence': [{'action_id': 'original-owner-ticket', 'status': 'ok',
                                   'content': {'body': 'Real saved comparison costs 12 bps'}}],
        'participant_action_capabilities': [{'persona_id': 'persona-alpha', 'status': 'allowed',
                                             'can_receive_persona_action': True}],
        'own_pre_read': {'persona_id': 'persona-alpha', 'entries': []},
    })
    assert reply.status_code == 200, reply.text
    prompt = provider.prompts[0]
    assert 'Real saved comparison costs 12 bps' in prompt
    assert 'Round suggestions are advisory' in prompt and 'criterion' in prompt
    assert 'zero proposals is valid' in prompt and 'can_receive_persona_action' in prompt
    assert 'decision=return' in prompt and 'correction required' in prompt
    assert 'Never repeat a prior action_id or ticket_id' in prompt
    assert 'same assignee' in prompt and 'distinct new work' in prompt
    assert 'reserved even when their prior_actions page is not loaded' in prompt
    assert 'never invent an action_review from an unloaded reference' in prompt
    assert 'prior_actions_source.named_original' in prompt and 'never substitute another ticket' in prompt
    assert 'execution_authority=none' in prompt
    assert 'prior_submission_not_source_support' in prompt
    assert 'discussion, relation tracking' in prompt
    assert 'neither alone nor mixed with facts:*' in prompt
    schema = _extract_prompt_schema(prompt)['properties']['event_content']
    jsonschema.validate(event, schema)
    returned = reply.json()['contribution']['event_content']['synthesis']
    assert returned['actions'] == [action] and returned['proposals'] == []
    malformed = json.loads(json.dumps(event))
    del malformed['synthesis']['actions'][0]['next_review']
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(malformed, schema)


def test_normal_chair_human_action_schema_uses_existing_operator_inbox(tmp_path):
    import jsonschema
    from consultation_provider import _meeting_event_content_schema
    requirement = 'Only a human can obtain the broker-signed source statement.'
    action = {'source_action_id': 'human-document', 'assignee': 'operator', 'assignee_kind': 'human',
              'deliverable': 'Provide broker-signed statement', 'acceptance_criterion': 'Complete quarter of fees',
              'next_review': 'MT-1 pool:persona-alpha 2026-W48', 'source_refs': ['facts:item:1'],
              'human_requirement': requirement}
    event = {'claims': [{'claim': 'Obtain the unavailable external document', 'evidence_refs': ['facts:item:1']}],
             'summary_evidence_refs': ['facts:item:1'],
             'synthesis': {'summary': 'Adopt a specific human deliverable', 'outcome': 'actions_adopted',
                           'proposals': [], 'actions': [action]}}
    provider = _ProviderDouble(event_content_override=event)
    meeting = {'meeting_id': 'mtg-1', 'meeting_type': 'MT-1', 'round': 'synthesis', 'phase': 'synthesis',
               'own_pre_read': {'persona_id': 'persona-alpha', 'entries': []}}
    reply = _post_turn(provider, tmp_path, idem_key='human-adoption', meeting=meeting)
    assert reply.status_code == 200, reply.text
    prompt = provider.prompts[0]
    assert 'existing tenant operator inbox' in prompt and 'Do not invent usernames' in prompt
    schema = _extract_prompt_schema(prompt)['properties']['event_content']
    jsonschema.validate(event, schema)
    assert schema == _meeting_event_content_schema(meeting)
    for override in ({'assignee': 'fabricated-human'}, {'human_requirement': ''}, {'human_requirement': 'x' * 2001}):
        malformed = json.loads(json.dumps(event))
        malformed['synthesis']['actions'][0].update(override)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(malformed, schema)
    malformed = json.loads(json.dumps(event))
    del malformed['synthesis']['actions'][0]['human_requirement']
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(malformed, schema)


def test_normal_chair_schema_preserves_bounded_deliverable_dataset_ids(tmp_path):
    import jsonschema
    from consultation_provider import _meeting_event_content_schema
    action = {'source_action_id': 'data-analysis', 'assignee': 'persona-alpha', 'assignee_kind': 'persona',
              'deliverable': 'Compare market feed observations', 'acceptance_criterion': 'Cite both feed records',
              'next_review': 'next pool review', 'source_refs': ['facts:item:1'],
              'required_data': ['tw_price_daily', 'tw_broker_top']}
    event = {'claims': [{'claim': 'Use available data', 'evidence_refs': ['facts:item:1']}],
             'summary_evidence_refs': ['facts:item:1'],
             'synthesis': {'summary': 'Adopt a data-aware action', 'outcome': 'actions_adopted',
                           'proposals': [], 'actions': [action]}}
    provider = _ProviderDouble(event_content_override=event)
    meeting = {'meeting_id': 'mtg-data', 'meeting_type': 'MT-1', 'round': 'synthesis', 'phase': 'synthesis',
               'own_pre_read': {'persona_id': 'persona-alpha', 'entries': []}}
    reply = _post_turn(provider, tmp_path, idem_key='data-adoption', meeting=meeting)
    assert reply.status_code == 200, reply.text
    assert reply.json()['contribution']['event_content']['synthesis']['actions'][0]['required_data'] == action['required_data']
    prompt = provider.prompts[0]
    assert 'Evidence-only analysis' in prompt and 'these exact requirements before assignment' in prompt
    schema = _extract_prompt_schema(prompt)['properties']['event_content']
    assert schema == _meeting_event_content_schema(meeting)
    for datasets in ([], ['x'] * 8):
        sample = json.loads(json.dumps(event))
        sample['synthesis']['actions'][0]['required_data'] = datasets
        if datasets:
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(sample, schema)
        else:
            jsonschema.validate(sample, schema)
    for datasets in (None, 'tw_price_daily', [''], ['x' * 257], [str(i) for i in range(9)]):
        sample = json.loads(json.dumps(event))
        sample['synthesis']['actions'][0]['required_data'] = datasets
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(sample, schema)


# --- Read-only replay lookup used to recover a filtered chair review ---------------------------

def _replay_app(tmp_path):
    from consultation_provider import ConsultationProviderReplayStore
    from services.consultation.provider import provider_idempotency_key

    class NoModel:
        def __getattr__(self, name):  # any model/gateway use would be a new turn
            raise AssertionError(f"replay lookup must not invoke the provider ({name})")

    path = tmp_path / "replays.sqlite3"
    app = create_app(provider=NoModel(), provider_token=TOKEN, expected_service_actor=ACTOR,
                     replay_path=path, committee_memory_fetcher=lambda *a: None)
    store = ConsultationProviderReplayStore(path)
    key = provider_idempotency_key("tenant-dev", "mtg-10c3352ec89c3bfd", "persona-chair:synthesis")
    stored = {"contribution": {"tenant_id": "tenant-dev", "request_id": "mtg-10c3352ec89c3bfd",
                               "participant_type": "persona", "participant_ref": "persona-chair",
                               "author_type": "persona", "summary": "W49 review", "recommendation": "approve",
                               "confidence": 0.7, "event_type": "persona_meeting_synthesis",
                               "event_content": {"synthesis": {"outcome": "completed_no_proposal",
                                                               "action_reviews": []}},
                               "contribution_id": "contrib-w49-chair",
                               "evidence": [{"id": "meeting_action:rt-1", "evidence_type": "case_file_item",
                                             "link": "consultation://case/meeting_action:rt-1"}],
                               "findings": []}}
    assert store.claim(idempotency_key=key, request_fingerprint="fp") is None
    store.complete(idempotency_key=key, request_fingerprint="fp", response=stored)
    return app, store, key, stored


def _replay_post(app, body, *, token=TOKEN, actor=ACTOR, tenant="tenant-dev"):
    from consultation_provider import CONSULTATION_REPLAY_PATH
    return TestClient(app).post(CONSULTATION_REPLAY_PATH, json=body, headers={
        "Authorization": f"Bearer {token}", "X-Pantheon-Service-Actor": actor, "X-Pantheon-Tenant-Id": tenant})


def test_replay_lookup_returns_only_the_completed_turn_for_the_derived_key(tmp_path):
    app, store, key, stored = _replay_app(tmp_path)
    body = {"tenant_id": "tenant-dev", "request_id": "mtg-10c3352ec89c3bfd", "participant_scope": "persona-chair:synthesis"}
    reply = _replay_post(app, body)
    assert reply.status_code == 200 and reply.json() == {"status": "replayed", "idempotency_key": key, "response": stored}
    # Lookup is read-only: the exact completed row still replays for its original fingerprint.
    assert store.claim(idempotency_key=key, request_fingerprint="fp") == stored
    for change in ({"participant_scope": "persona-other:synthesis"}, {"request_id": "mtg-other"}):
        assert _replay_post(app, {**body, **change}).status_code == 404
    assert _replay_post(app, {**body, "tenant_id": "tenant-other"}, tenant="tenant-other").status_code == 404
    assert _replay_post(app, body, tenant="tenant-other").status_code == 400
    assert _replay_post(app, body, token="wrong").status_code == 403
    assert _replay_post(app, body, actor="bff").status_code == 403
    assert _replay_post(app, {"tenant_id": "tenant-dev"}).status_code == 422


def test_replay_lookup_does_not_expose_a_running_or_released_turn(tmp_path):
    from services.consultation.provider import provider_idempotency_key
    app, store, _key, _ = _replay_app(tmp_path)
    running = provider_idempotency_key("tenant-dev", "mtg-running", "persona-chair:synthesis")
    assert store.claim(idempotency_key=running, request_fingerprint="fp") is None
    assert _replay_post(app, {"tenant_id": "tenant-dev", "request_id": "mtg-running",
                              "participant_scope": "persona-chair:synthesis"}).status_code == 404


def test_provider_key_derivation_is_byte_for_byte_stable():
    """Stored adapter rows are keyed by these exact bytes; scoped and legacy unscoped shapes both hold."""
    from services.consultation.provider import provider_idempotency_key
    assert provider_idempotency_key("tenant-dev", "mtg-10c3352ec89c3bfd", "persona-chair:synthesis") == (
        "consultation-provider:5cd8b5be924e9df0169174952e467c26420093204f0ca513627dfe8fb652d76a")
    assert provider_idempotency_key("tenant-dev", "req-1") == provider_idempotency_key("tenant-dev", "req-1", "") == (
        "consultation-provider:c8cd0f8132d8cd7947981722f080caee6c773ed6f420648be9833685955df2d8")


def test_normal_client_reads_and_verifies_the_replayed_contribution(tmp_path, monkeypatch):
    import io
    import urllib.error
    import urllib.parse
    import urllib.request
    from consultation_provider import CONSULTATION_REPLAY_PATH
    from services.consultation.provider import ContributionBlocked, HttpContributionProvider
    app, _store, key, _stored = _replay_app(tmp_path)
    client = TestClient(app)
    seen = []

    def urlopen(request, timeout):
        seen.append((request.full_url, request.get_header("Idempotency-key")))
        if request.full_url.endswith("/contributions"):
            raise urllib.error.URLError("stop after capturing the normal turn key")
        reply = client.post(urllib.parse.urlsplit(request.full_url).path, content=request.data,
                            headers=dict(request.header_items()))
        if reply.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, reply.status_code, "x", {}, None)
        return io.BytesIO(reply.content)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    endpoint = "http://adapter:8104" + CONSULTATION_CONTRIBUTION_PATH
    provider = HttpContributionProvider(endpoint=endpoint, bearer_token=TOKEN, service_actor=ACTOR, timeout_seconds=5)
    # obtain() sends exactly the key the adapter derives for the stored chair turn.
    with pytest.raises(Exception):
        provider.obtain(tenant_id="tenant-dev", request={"request_id": "mtg-10c3352ec89c3bfd"},
                        participant_scope="persona-chair:synthesis")
    assert seen.pop()[1] == key
    contribution, source = provider.read_completed(
        tenant_id="tenant-dev", request_id="mtg-10c3352ec89c3bfd", participant_scope="persona-chair:synthesis")
    assert seen == [("http://adapter:8104" + CONSULTATION_REPLAY_PATH, None)]
    assert contribution.participant_ref == "persona-chair" and contribution.request_id == "mtg-10c3352ec89c3bfd"
    assert source["idempotency_key"] == key and len(source["response_sha256"]) == 64
    with pytest.raises(ContributionBlocked):
        provider.read_completed(tenant_id="tenant-dev", request_id="mtg-missing", participant_scope="persona-chair:synthesis")


def test_round_2_chair_prompt_requires_real_source_refs_for_new_research(tmp_path: Path) -> None:
    prompts = {}
    for rnd in (2, 3):
        double = _ProviderDouble()
        resp = _post_turn(
            double, tmp_path, idem_key=f"src-{rnd}",
            meeting={
                "meeting_id": "mtg-1", "meeting_type": "MT-1", "round": rnd,
                "prior_round_positions": [{
                    "label": "role:chair|style:momentum#1", "role": "chair",
                    "style": "momentum", "stance": "approve", "confidence": 0.8,
                    "citations": ["facts:item:1"],
                }],
            },
        )
        assert resp.status_code in (200, 502), resp.text
        prompts[rnd] = double.prompts[0] if double.prompts else ""
    assert "source_refs" in prompts[2] and "never invent a reference" in prompts[2]
    assert "never meeting_action:* or prior ticket references, alone or mixed" in prompts[2]
    assert "original ticket_id and create nothing new" in prompts[2]
    assert "never invent a reference" not in prompts[3]
