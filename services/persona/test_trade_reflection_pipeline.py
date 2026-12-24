from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from services.persona.trade_reflection_pipeline import (
    LESSON_SCOPE_DESCRIPTIONS,
    LESSON_SCOPE_LABELS,
    FactsUnavailable,
    ReflectionError,
    ReflectionRequest,
    TradeReflectionPipeline,
    due_pattern_requests,
    facts_snapshot,
    provider_extraction_schema,
    reflection_schema_errors,
)

REAL_HOSTED_FREE_TEXT_SCOPES = (
    "Paper-trade performance attribution",
    "Scheduled paper-trade review",
    "Runtime reconciliation",
    "Paper-trade evidence",
    "pre-trade governance",
    "position sizing",
    "post-trade telemetry",
    "exit attribution",
    "scheduled_pattern/exit auditability",
)


class Provider:
    name = "test-provider"
    model = "test-model-v1"

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.calls = 0

    def reflect(self, *, facts, trigger):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("provider timeout")
        return {
            "expected_vs_actual": {"thesis": "supported by supplied facts"},
            "attribution": "process",
            "counterfactuals": [{"alternative_action": "wait", "estimated_impact": "unknown", "assumptions": "same market"}],
            "lesson_candidates": [{"scope": "strategy", "proposed_change": "review entry timing", "confidence": 0.6}],
        }


def request(**changes):
    values = {
        "request_id": "req-1",
        "persona_id": "persona-a",
        "trade_episode_ids": ("episode-1",),
        "trigger": "episode_closed",
        "facts": {"status": "closed", "realized_pnl": 12.5, "decision_ref": "decision://1"},
    }
    values.update(changes)
    return ReflectionRequest(**values)


def test_no_facts_never_calls_provider():
    provider = Provider()
    pipeline = TradeReflectionPipeline(provider)
    with pytest.raises(FactsUnavailable):
        pipeline.process(request(facts={}))
    assert provider.calls == 0


def test_snapshot_is_stable_and_detached_from_input():
    facts = {"b": [2, 1], "a": {"value": 3}}
    ref1, hash1, snapshot = facts_snapshot(facts)
    facts["a"]["value"] = 99
    ref2, hash2, _ = facts_snapshot({"a": {"value": 3}, "b": [2, 1]})
    assert (ref1, hash1) == (ref2, hash2)
    assert snapshot["a"]["value"] == 3


def test_partial_reflection_marks_unknowns_and_candidate_only():
    artifact = TradeReflectionPipeline(Provider()).process(
        request(missing_refs=("attribution://episode-1",))
    )
    assert artifact["evidence_coverage"] == "partial"
    assert artifact["unknowns"] == ["missing canonical ref: attribution://episode-1"]
    assert artifact["counterfactuals"][0]["estimated_impact"] == "unknown"
    assert artifact["lesson_candidates"][0]["expiry"]
    assert artifact["review_state"] == "proposed"


@pytest.mark.parametrize(
    ("trigger", "episode_ids"),
    [
        ("episode_closed", ("episode-1",)),
        ("scheduled_pattern", ("episode-1", "episode-2")),
    ],
)
def test_process_output_conforms_to_reflection_schema(trigger, episode_ids):
    schema_path = Path(__file__).with_name("persona_trade_reflection.schema.json")
    schema = json.loads(schema_path.read_text())
    artifact = TradeReflectionPipeline(Provider()).process(
        request(trigger=trigger, trade_episode_ids=episode_ids)
    )

    jsonschema.validate(instance=artifact, schema=schema)
    assert set(artifact["expected_vs_actual"]) == {
        "thesis", "entry_quality", "exit_quality", "sizing", "timing", "risk_adherence"
    }


def test_retry_is_idempotent_after_success_and_dead_letters_terminal_failure():
    provider = Provider(failures=1)
    pipeline = TradeReflectionPipeline(provider, max_attempts=2)
    with pytest.raises(ReflectionError):
        pipeline.process(request())
    first = pipeline.process(request())
    assert pipeline.process(request()) == first
    assert provider.calls == 2

    failing = TradeReflectionPipeline(Provider(failures=3), max_attempts=2)
    with pytest.raises(ReflectionError):
        failing.process(request())
    with pytest.raises(ReflectionError):
        failing.process(request())
    assert failing.dead_letters[0]["attempts"] == 2
    assert failing.dead_letters[0]["facts_snapshot_hash"].startswith("sha256:")


def test_pattern_review_requires_multiple_episodes_and_scheduler_threshold():
    pipeline = TradeReflectionPipeline(Provider())
    with pytest.raises(FactsUnavailable):
        pipeline.process(request(trigger="scheduled_pattern"))
    episodes = [
        {"persona_id": "p1", "trade_episode_id": f"e{i}", "status": "closed"}
        for i in range(3)
    ] + [{"persona_id": "p2", "trade_episode_id": "open", "status": "open"}]
    assert due_pattern_requests(episodes) == [("p1", ("e0", "e1", "e2"))]


def _generated(**changes):
    base = Provider().reflect(facts={}, trigger="t")
    base["expected_vs_actual"] = {"thesis": "held", "entry_quality": "late", "exit_quality": None}
    return {**base, **changes}


class Fixed:
    name, model = "fixed", "fixed-v1"

    def __init__(self, output):
        self.output, self.calls = output, 0

    def reflect(self, *, facts, trigger):
        self.calls += 1
        return self.output


@pytest.mark.parametrize(
    "bad",
    [
        {"expected_vs_actual": {"expected": "up", "actual": "down", "comparison": "missed"}},
        {"counterfactuals": [{"scenario": "wait", "expected_effect": "better"}]},
        {"lesson_candidates": [{"lesson": "wait", "confidence": "medium", "evidence_refs": ["e1"]}]},
        {"lesson_candidates": [{"scope": "s", "proposed_change": "c", "confidence": "medium"}]},
        {"lesson_candidates": [{"scope": "s", "proposed_change": "c", "confidence": 1.5}]},
    ],
)
def test_real_provider_shapes_and_bad_confidence_are_rejected_not_nulled(bad):
    pipeline = TradeReflectionPipeline(Fixed(_generated(**bad)), max_attempts=1)
    with pytest.raises(ReflectionError):
        pipeline.process(request())
    assert pipeline.completed == {} and pipeline.dead_letters[0]["error_type"] == "ReflectionError"


def test_meaningful_provider_content_survives_canonical_validation():
    artifact = TradeReflectionPipeline(Fixed(_generated())).process(request())
    assert reflection_schema_errors(artifact) == []
    assert artifact["expected_vs_actual"]["entry_quality"] == "late"
    assert artifact["counterfactuals"][0]["alternative_action"] == "wait"
    assert artifact["lesson_candidates"][0]["confidence"] == 0.6


def test_provider_request_schema_reuses_canonical_properties():
    schema = provider_extraction_schema()
    canonical = json.loads(Path(__file__).with_name("persona_trade_reflection.schema.json").read_text())["properties"]
    assert schema["properties"]["expected_vs_actual"] == canonical["expected_vs_actual"]
    assert schema["properties"]["counterfactuals"] == canonical["counterfactuals"]
    lesson = schema["properties"]["lesson_candidates"]["items"]
    assert lesson["properties"]["confidence"] == canonical["lesson_candidates"]["items"]["properties"]["confidence"]
    assert set(lesson["properties"]) == {"scope", "proposed_change", "confidence"}


def test_unknown_root_fields_are_rejected_not_dropped():
    assert provider_extraction_schema()["additionalProperties"] is False
    pipeline = TradeReflectionPipeline(Fixed(_generated(follow_ups=["review exit"])), max_attempts=1)
    with pytest.raises(ReflectionError):
        pipeline.process(request())
    assert pipeline.completed == {} and pipeline.dead_letters[0]["error_type"] == "ReflectionError"
    artifact = TradeReflectionPipeline(Fixed(_generated(followups=["review exit"]))).process(request())
    assert artifact["followups"] == ["review exit"]


def test_single_scope_constant_drives_extraction_schema_and_daily_cycle_format():
    from services.persona.lesson_cycle import MEMORY_CANDIDATE_FORMAT

    expected = ("strategy", "regime", "pattern", "execution", "risk", "policy")
    assert LESSON_SCOPE_LABELS == expected
    lesson_props = provider_extraction_schema()["properties"]["lesson_candidates"]["items"]["properties"]
    assert lesson_props["scope"]["enum"] == list(LESSON_SCOPE_LABELS)
    for label in LESSON_SCOPE_LABELS:
        assert label in lesson_props["scope"]["description"]
        assert LESSON_SCOPE_DESCRIPTIONS[label] in lesson_props["scope"]["description"]
    assert "proposed_change" in lesson_props["scope"]["description"]
    assert "proposed_change" in lesson_props["proposed_change"]["description"]
    assert "topic" in lesson_props["proposed_change"]["description"].lower()
    assert f'"scope": one of {"|".join(LESSON_SCOPE_LABELS)}' in MEMORY_CANDIDATE_FORMAT


@pytest.mark.parametrize("scope", LESSON_SCOPE_LABELS)
def test_allowed_scope_labels_pass_new_reflection(scope):
    payload = _generated(lesson_candidates=[{"scope": scope, "proposed_change": "review setup", "confidence": 0.6}])
    artifact = TradeReflectionPipeline(Fixed(payload)).process(request())
    assert artifact["lesson_candidates"][0]["scope"] == scope


@pytest.mark.parametrize(
    "bad_scope",
    [
        *REAL_HOSTED_FREE_TEXT_SCOPES,
        " strategy ",
        "STRATEGY",
        "Execution",
        "",
        "portfolio",
    ],
)
def test_disallowed_scope_labels_are_rejected_and_never_mapped(bad_scope):
    payload = _generated(lesson_candidates=[{"scope": bad_scope, "proposed_change": "review setup", "confidence": 0.6}])
    pipeline = TradeReflectionPipeline(Fixed(payload), max_attempts=1)
    with pytest.raises(ReflectionError) as exc_info:
        pipeline.process(request())
    assert "disallowed lesson scope" in str(exc_info.value.__cause__)
    assert pipeline.completed == {}
    assert pipeline.dead_letters[0]["error_type"] == "ReflectionError"


def test_disallowed_scope_triggers_retry_and_accepts_valid_second_attempt():
    class RetryScopeProvider:
        name, model = "retry-scope", "v1"

        def __init__(self) -> None:
            self.calls = 0

        def reflect(self, *, facts, trigger):
            self.calls += 1
            scope = "Paper-trade performance attribution" if self.calls == 1 else "execution"
            return _generated(lesson_candidates=[{"scope": scope, "proposed_change": "tighten entry", "confidence": 0.7}])

    provider = RetryScopeProvider()
    pipeline = TradeReflectionPipeline(provider, max_attempts=2)
    with pytest.raises(ReflectionError):
        pipeline.process(request())
    assert pipeline.completed == {}
    artifact = pipeline.process(request())
    assert provider.calls == 2
    assert artifact["lesson_candidates"][0]["scope"] == "execution"


@pytest.mark.parametrize("legacy_scope", REAL_HOSTED_FREE_TEXT_SCOPES)
def test_stored_free_text_reflection_remains_valid_for_reader_checks(legacy_scope):
    stored = TradeReflectionPipeline(Fixed(_generated())).process(request())
    stored["lesson_candidates"][0]["scope"] = legacy_scope
    assert reflection_schema_errors(stored) == []


def test_provider_extraction_schema_is_enforced_by_openclaw_adapter_validator():
    import importlib.util
    import sys

    adapter_dir = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
    adapter_path = Path(adapter_dir) / "assistant_openclaw_provider.py"
    spec = importlib.util.spec_from_file_location("assistant_openclaw_provider_testmod", adapter_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    inserted_path = adapter_dir not in sys.path
    if inserted_path:
        sys.path.insert(0, adapter_dir)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
        if inserted_path and adapter_dir in sys.path:
            sys.path.remove(adapter_dir)

    schema = provider_extraction_schema()
    assert module.unsupported_schema_keyword_paths(schema) == []

    full_eva = {
        "thesis": "held",
        "entry_quality": "late",
        "exit_quality": None,
        "sizing": None,
        "timing": None,
        "risk_adherence": None,
    }
    for scope in LESSON_SCOPE_LABELS:
        candidate = _generated(
            expected_vs_actual=full_eva,
            lesson_candidates=[{"scope": scope, "proposed_change": "keep notes", "confidence": 0.5}],
        )
        module._validate_extraction_arguments(candidate, schema)

    bad = _generated(
        expected_vs_actual=full_eva,
        lesson_candidates=[{"scope": "Paper-trade performance attribution", "proposed_change": "keep notes", "confidence": 0.5}],
    )
    with pytest.raises(module.OpenClawProviderError, match="enum"):
        module._validate_extraction_arguments(bad, schema)
