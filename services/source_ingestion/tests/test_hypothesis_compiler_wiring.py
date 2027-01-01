"""DISCOVERY-COMPILER-PRODUCTION-WIRING-20261111: compiler runs in the controller tick path."""

from __future__ import annotations

import copy
import json
import sqlite3
from typing import Any

import pytest

from services.source_ingestion import distillation_controller as dc
from services.source_ingestion import semantic_extraction_client as sec
from services.source_ingestion.controller_state import ControllerState, ControllerStateStore
from services.source_ingestion.distillation_controller import DistillationControllerConfig, run_controller_tick
from services.source_ingestion.hypothesis_compiler import compiler_from_env
from services.source_ingestion.tests.test_distillation_controller import DummyLoopWriter
from services.source_ingestion.tests.test_hypothesis_compiler import _proposal
from services.source_ingestion.tests.test_hypothesis_extraction import _card, _source

ENABLED = "PANTHEON_L2_EXTRACTION_ENABLED"


class _Calls:
    extract = 0
    compile = 0


def _install_fake_client(monkeypatch, proposal: dict[str, Any], testability: str,
                         *, universe: str = "TWSE listed") -> _Calls:
    calls = _Calls()
    card = _card(testability=testability, universe=universe)

    def transport(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["prompt"].startswith("Propose a factor_rule_v1"):
            calls.compile += 1
            return {"output": {"structured_data": copy.deepcopy(proposal)}}
        calls.extract += 1
        s = {"is_abstained": False, "abstention_reason": None, "hypothesis_card": card}
        return {"output": {"structured_data": s, "usage": {"input_tokens": 1, "output_tokens": 1}}}

    real = sec.SemanticExtractionClient

    class Client(real):  # type: ignore[misc, valid-type]
        def __init__(self, **kw: Any) -> None:
            super().__init__(transport_fn=transport, **kw)

    monkeypatch.setattr(sec, "SemanticExtractionClient", Client)
    return calls


def _tick(tmp_path, monkeypatch, *, body=None, market=None):
    evidence = tmp_path / "evidence.jsonl"
    record = _source("src-1")
    if market:
        record.metadata["market"] = market
    if body is not None:
        record.metadata["body"] = body
    record.metadata["tenant_id"] = "test"
    evidence.write_text(json.dumps({"record_type": "source_record", "payload": record.to_dict()}) + "\n")
    config = DistillationControllerConfig(
        database_url="postgresql://x", registry_url="http://reg", interval_seconds=60, max_ticks=1,
        state_path=tmp_path / "state.json", alive_path=None, job_queue_path=tmp_path / "q.jsonl",
        seed_store_path=tmp_path / "seeds.jsonl", evidence_store_path=evidence, source_dirs=[tmp_path],
    )
    state = ControllerState(controller_id="c", controller_name="n", environment="test", tenant_id="test",
                            deployment={"git_sha": "s"})
    store = ControllerStateStore(config.state_path)
    store.save(state)
    registry: dict[str, dict] = {}
    monkeypatch.setattr(dc, "_get_registry_entry", lambda url, rid: registry.get(rid))

    def register(url: str, payload: dict) -> dict:
        md = dict(payload.get("metadata") or {})
        if isinstance(payload.get("strategy_spec"), dict):
            md.setdefault("strategy_spec", payload["strategy_spec"])
        entry = {**payload, "artifact_type": "strategy_spec", "artifact_state": "draft",
                 "lineage": {"parent_registry_ids": None, **dict(payload.get("lineage") or {}),
                             "source_strategy_spec_id": None}, "metadata": md}
        entry.pop("strategy_spec", None)
        entry.pop("source_digest", None)
        registry[payload["registry_id"]] = {"entry": entry}
        return {"entry": entry}

    monkeypatch.setattr(dc, "_register_strategy_spec_if_absent", register)
    res = run_controller_tick(config=config, state=state, store=store, writer=DummyLoopWriter())
    return res, config


@pytest.mark.parametrize("sector", [False, True])
def test_screen_entry_recording_through_environment_controller(tmp_path, monkeypatch, sector):
    from services.source_ingestion.hypothesis_compiler import CompilerStore
    from services.source_ingestion.tests.test_hypothesis_extraction import _screen_entry_recording
    from services.registry.candidate_pool import evaluate_screened_views
    from services.registry.test_candidate_pool import recorded_market

    recording = _screen_entry_recording()
    seen = []

    def transport(payload):
        seen.append(payload)
        if payload["prompt"].startswith("Propose a factor_rule_v1"):
            assert '"screen_idea"' in payload["prompt"] and '"entry_idea"' in payload["prompt"]
            return {"output": {"structured_data": copy.deepcopy(recording["proposal"])}}
        response = copy.deepcopy(recording["response"])
        if sector:
            response["output"]["structured_data"]["hypothesis_card"] = recording["sector_card"]
        return response

    real = sec.SemanticExtractionClient

    class Client(real):
        def __init__(self, **kwargs):
            super().__init__(transport_fn=transport, **kwargs)

    monkeypatch.setattr(sec, "SemanticExtractionClient", Client)
    monkeypatch.setenv(ENABLED, "1")
    res, config = _tick(tmp_path, monkeypatch, body=recording["stored_text"])
    store = CompilerStore(config.seed_store_path.with_name("hypothesis_compiler.sqlite"))
    assert all(p["agent_id"] == "structured-extraction" and "tools" not in p for p in seen)
    if sector:
        assert len(seen) == 1 and res["reconcile"]["created"] == 0
        assert [s for s, _ in _outcomes(config)] == ["needs_data"]
        assert store.drafts() == []
        # Industry is catalogued; the recorded net_inflow field is still unsupported.
        assert store.needs_data_report() == [
            {"dataset": "tw_sector_flows", "count": 1}]
    else:
        assert len(seen) == 2 and res["reconcile"]["created"] == 1
        artifact = store.drafts()[0]["artifact"]
        seeds = config.seed_store_path.read_text()
        assert artifact["screen_fingerprint"] in seeds and artifact["entry_fingerprint"] in seeds
        assert [s["kind"] for s in artifact["strategy_logic"]["screen"]["steps"]] == ["filter", "rank"]
        views = evaluate_screened_views(artifact, recorded_market(), "2026-09-02")
        assert views["2317.TW"]["candidate_pool_snapshot"]["members"] == ["2317.TW"]
        assert views["2317.TW"]["action"] == "BUY"
        assert views["2330.TW"]["hold_reason"] == "outside_candidate_pool"


def _outcomes(config) -> list[tuple[str, str]]:
    conn = sqlite3.connect(str(config.seed_store_path.with_name("hypothesis_compiler.sqlite")))
    return conn.execute("SELECT status, reason FROM compile_outcomes").fetchall()


def test_tick_compiles_testable_card_into_factor_rule(tmp_path, monkeypatch):
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv("PANTHEON_L2_EXTRACTION_BUDGET_PATH", str(tmp_path / "ledger.sqlite"))
    calls = _install_fake_client(monkeypatch, _proposal(), "testable")
    res, config = _tick(tmp_path, monkeypatch)
    assert res["status"] == "success" and res["reconcile"]["created"] == 1
    assert calls.extract == 1 and calls.compile == 1
    seeds = [json.loads(l) for l in config.seed_store_path.read_text().splitlines() if l.strip()]
    text = json.dumps(seeds)
    assert "factor_rule_v1" in text and "rule_fingerprint" in text
    assert [s for s, _ in _outcomes(config)] == ["compiled"]


def test_tick_records_not_expressible_outcome(tmp_path, monkeypatch):
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv("PANTHEON_L2_EXTRACTION_BUDGET_PATH", str(tmp_path / "ledger.sqlite"))
    calls = _install_fake_client(monkeypatch, _proposal(op="exec_python"), "testable")
    res, config = _tick(tmp_path, monkeypatch)
    assert res["reconcile"]["created"] == 0 and res["reconcile"]["skipped"] == 1
    assert calls.compile == 1
    assert [s for s, _ in _outcomes(config)] == ["not_expressible"]


def test_tick_records_needs_data_outcome(tmp_path, monkeypatch):
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv("PANTHEON_L2_EXTRACTION_BUDGET_PATH", str(tmp_path / "ledger.sqlite"))
    _install_fake_client(monkeypatch, _proposal(), "needs_data:monthly_revenue")
    res, config = _tick(tmp_path, monkeypatch)
    assert res["reconcile"]["skipped"] == 1
    assert [s for s, _ in _outcomes(config)] == ["needs_data"]


def test_extraction_disabled_runs_neither_extraction_nor_compilation(tmp_path, monkeypatch):
    monkeypatch.delenv(ENABLED, raising=False)
    calls = _install_fake_client(monkeypatch, _proposal(), "testable")
    assert compiler_from_env() is None
    _tick(tmp_path, monkeypatch)
    assert calls.extract == 0 and calls.compile == 0
    assert not (tmp_path / "hypothesis_compiler.sqlite").exists()
    assert not (tmp_path / "ledger.sqlite").exists()


def test_compiler_transport_uses_restricted_structured_agent():
    from services.source_ingestion.hypothesis_compiler import client_proposer
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient

    seen = []

    def transport(payload):
        seen.append(payload)
        return {"output": {"structured_data": {"outcome": "not_expressible", "reason": "x"}}}

    proposer = client_proposer(SemanticExtractionClient(transport_fn=transport))
    proposer({"claim": "c", "cited_spans": [{}]}, {})
    assert seen and seen[0]["agent_id"] == "structured-extraction"


def test_proposer_failure_is_retried_not_materialized():
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler

    def boom(card, cat):
        raise RuntimeError("422")

    out = HypothesisCompiler(boom, CompilerStore(":memory:")).compile({"testability": "testable", "claim": "c"})
    assert out.status == "skipped" and out.reason.startswith("proposer_failed")


def test_authenticated_adapter_contract_controller_tick_compiles(tmp_path, monkeypatch):
    """Real client HTTP dispatch -> real adapter app with service auth enforced (no transport injection)."""
    import sys
    from pathlib import Path
    from unittest.mock import patch

    adapter_dir = Path(__file__).resolve().parents[2] / "openclaw-gateway-adapter"
    monkeypatch.syspath_prepend(str(adapter_dir))
    for stale in ("main",):
        if stale in sys.modules and not hasattr(sys.modules[stale], "_ASSISTANT_SERVICE_TOKEN"):
            monkeypatch.delitem(sys.modules, stale)
    import main as adapter_main
    from fastapi.testclient import TestClient

    tc = TestClient(adapter_main.app, raise_server_exceptions=True)
    token = "adapter-test-secret"
    monkeypatch.setenv(ENABLED, "1")
    monkeypatch.setenv("PANTHEON_L2_EXTRACTION_BUDGET_PATH", str(tmp_path / "ledger.sqlite"))
    monkeypatch.setenv("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL", "http://adapter.test")
    monkeypatch.setenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", token)

    calls = _Calls()
    card = _card(testability="testable")
    proposal = _proposal()

    class _Result:
        def __init__(self, data):
            self._data = data

        def to_dict(self):
            return {"provider": "openclaw", "mode": "user", "status": "completed",
                    "output": {"structured_data": self._data, "usage": {"input_tokens": 1, "output_tokens": 1}}}

    def fake_invoke(prompt, **kw):
        assert kw["agent_id"] == adapter_main.OPENCLAW_STRUCTURED_AGENT_ID
        if prompt.startswith("Propose a factor_rule_v1"):
            calls.compile += 1
            return _Result(copy.deepcopy(proposal))
        calls.extract += 1
        return _Result({"is_abstained": False, "abstention_reason": None, "hypothesis_card": card})

    seen_status: list[int] = []
    seen_bodies: list[dict[str, Any]] = []
    seen_Invoke_kw: list[dict[str, Any]] = []

    def tracking_invoke(prompt, **kw):
        seen_Invoke_kw.append({"prompt": prompt, **kw})
        return fake_invoke(prompt, **kw)

    def bridge(endpoint, *, body_bytes, headers, deadline_at, max_body_bytes=10_000_000):
        seen_bodies.append(json.loads(body_bytes))
        path = "/" + endpoint.split("://", 1)[1].split("/", 1)[1]
        resp = tc.post(path, content=body_bytes, headers=headers)
        seen_status.append(resp.status_code)
        return resp.status_code, resp.content, {}

    snapshot = {"valid": True, "config": {"agents": {
        "defaults": {"cliBackends": {"claude-cli": {
            "args": adapter_main._CLAUDE_CLI_TOOLSEARCH_ARGS,
            "resumeArgs": adapter_main._CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS}}},
        "list": [{"id": adapter_main.OPENCLAW_STRUCTURED_AGENT_ID,
                  "tools": {"deny": ["*"], "exec": {"security": "deny", "ask": "always"}}}]}}}
    provider = adapter_main._OPENCLAW_AGENT_PROVIDER
    monkeypatch.setattr(sec, "_perform_http_request", bridge)
    with (
        patch.object(adapter_main, "_ASSISTANT_SERVICE_TOKEN", token),
        patch.object(adapter_main, "_ASSISTANT_SERVICE_AUTH_REQUIRED", True),
        patch.object(provider, "_gateway_call", return_value=snapshot),
        patch.object(provider, "invoke_structured", side_effect=tracking_invoke),
    ):
        res, config = _tick(tmp_path, monkeypatch)
    assert 401 not in seen_status and seen_status
    assert res["reconcile"]["created"] == 1
    assert calls.extract == 1 and calls.compile == 1
    assert [s for s, _ in _outcomes(config)] == ["compiled"]
    assert len(seen_bodies) == 2 and len(seen_Invoke_kw) == 2
    proposer_body = seen_bodies[1]
    proposer_kw = seen_Invoke_kw[1]
    assert proposer_body["prompt"].startswith("Propose a factor_rule_v1")
    assert proposer_body["timeout_seconds"] == pytest.approx(88.0, abs=1.0)
    assert proposer_body["max_output_tokens"] == 6144
    assert proposer_kw["timeout_seconds"] == pytest.approx(88.0, abs=1.0)
    assert proposer_kw["max_output_tokens"] == 6144


def test_real_client_adapter_and_gateway_proposer_path_carries_deadline_and_limit(tmp_path, monkeypatch):
    """Acceptance 1: real SemanticExtractionClient -> real adapter /structured route -> real
    AssistantOpenClawProvider.invoke_structured -> Gateway /v1/responses body, with no stubbed
    dispatcher, proves the proposer payload carries the governed HYPOTHESIS_CARD deadline and
    max_output_tokens across client, adapter and gateway alike."""
    import sys
    import time
    from pathlib import Path
    from unittest.mock import patch

    from services.source_ingestion.hypothesis_card import ExtractionLedger
    from services.source_ingestion.hypothesis_compiler import (
        COMPILED,
        CompilerStore,
        HypothesisCompiler,
        client_proposer,
    )

    adapter_dir = Path(__file__).resolve().parents[2] / "openclaw-gateway-adapter"
    monkeypatch.syspath_prepend(str(adapter_dir))
    for stale in ("main", "assistant_openclaw_provider"):
        if stale in sys.modules and not hasattr(sys.modules[stale], "OPENCLAW_STRUCTURED_AGENT_ID"):
            monkeypatch.delitem(sys.modules, stale)
    import assistant_openclaw_provider as provider_mod
    import main as adapter_main
    from fastapi.testclient import TestClient

    tc = TestClient(adapter_main.app, raise_server_exceptions=True)
    token = "adapter-test-secret"
    monkeypatch.setenv("PANTHEON_L2_EXTRACTION_DEADLINE_SECONDS", "60")
    monkeypatch.setenv("PANTHEON_L2_EXTRACTION_MAX_OUTPUT_TOKENS", "4096")
    monkeypatch.setenv("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL", "http://adapter.test")
    monkeypatch.setenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", token)
    monkeypatch.setenv("OPENCLAW_MODEL_CHAIN", "fx-a/model-1")

    adapter_requests: list[dict[str, Any]] = []
    gateway_requests: list[dict[str, Any]] = []

    def bridge(endpoint, *, body_bytes, headers, deadline_at, max_body_bytes=10_000_000):
        adapter_requests.append({
            "endpoint": endpoint,
            "body": json.loads(body_bytes.decode("utf-8")),
            "client_budget": deadline_at - time.monotonic(),
        })
        path = "/" + endpoint.split("://", 1)[1].split("/", 1)[1]
        resp = tc.post(path, content=body_bytes, headers=headers)
        return resp.status_code, resp.content, {}

    class _SSE:
        def __init__(self, events):
            self._lines = [("data: " + json.dumps(e) + "\n").encode() for e in events] + [b"data: [DONE]\n"]

        def __iter__(self):
            return iter(self._lines)

        def close(self):
            pass

    def fake_gateway_urlopen(req, timeout=None, deadline=None):
        body = json.loads(req.data.decode("utf-8"))
        gateway_requests.append({
            "body": body,
            "timeout": timeout,
            "gateway_budget": (deadline - time.monotonic()) if deadline is not None else timeout,
        })
        proposal = _proposal()
        usage = {"input_tokens": 12, "output_tokens": 896, "total_tokens": 12 + 896 + 2400}
        return _SSE([
            {"type": "response.output_text.done", "text": json.dumps(proposal)},
            {"type": "response.completed", "response": {
                "id": "resp-propose-1", "object": "response", "status": "completed",
                "model": "openclaw/structured-extraction", "output": [], "usage": usage,
            }},
        ])

    snapshot = {"valid": True, "config": {"agents": {
        "defaults": {"cliBackends": {"claude-cli": {
            "args": adapter_main._CLAUDE_CLI_TOOLSEARCH_ARGS,
            "resumeArgs": adapter_main._CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS}}},
        "list": [{"id": adapter_main.OPENCLAW_STRUCTURED_AGENT_ID,
                  "tools": {"deny": ["*"], "exec": {"security": "deny", "ask": "always"}}}]}}}
    provider = provider_mod.AssistantOpenClawProvider(
        gateway_url="ws://openclaw-gateway:18789",
        agent_id="main",
        token="t",
        _which_func=lambda _: None,
    )
    monkeypatch.setattr(sec, "_perform_http_request", bridge)

    ledger = ExtractionLedger(tmp_path / "l.sqlite", daily_cap=400)
    client = sec.SemanticExtractionClient()  # real HTTP adapter path, no transport_fn
    compiler = HypothesisCompiler(
        client_proposer(client),
        CompilerStore(tmp_path / "compiler.sqlite"),
        ledger=ledger,
    )

    with (
        patch.object(adapter_main, "_OPENCLAW_AGENT_PROVIDER", provider),
        patch.object(adapter_main, "_ASSISTANT_SERVICE_TOKEN", token),
        patch.object(adapter_main, "_ASSISTANT_SERVICE_AUTH_REQUIRED", True),
        patch.object(provider, "_gateway_call", return_value=snapshot),
        patch.object(provider_mod, "_urlopen_with_deadline", fake_gateway_urlopen),
    ):
        outcome = compiler.compile(_card(testability="testable"), source_id="src-1", digest="sha256:d1")

    assert outcome.status == COMPILED and outcome.artifact is not None, outcome.reason
    # 1. Client -> Adapter payload carries the bounded deadline (60s - 2s margin = 58s) and max_output_tokens (7168).
    assert len(adapter_requests) == 1
    assert adapter_requests[0]["client_budget"] == pytest.approx(60.0, abs=1.5)
    assert adapter_requests[0]["body"]["timeout_seconds"] == pytest.approx(58.0, abs=1.0)
    assert adapter_requests[0]["body"]["max_output_tokens"] == 7168
    # 2. Adapter -> Gateway /v1/responses payload carries max_output_tokens (7168) and the bounded deadline (~58s).
    assert len(gateway_requests) == 1
    assert gateway_requests[0]["body"]["max_output_tokens"] == 7168
    assert gateway_requests[0]["gateway_budget"] == pytest.approx(58.0, abs=2.0)
    # 3. Ledger metered the proposer call and recorded the event with its outcome and usage.
    assert ledger.calls_today() == 1
    events = ledger.events("src-1")
    assert len(events) == 1
    assert events[0]["outcome"] == "compiled"
    assert events[0]["detail"] == outcome.fingerprint
    assert events[0]["usage"]["output_tokens"] == 896
    assert events[0]["usage"]["input_tokens"] == 2412


def _read_and_open_demand(config, market="TW"):
    from services.persona.pool_autonomy_cycle import HttpPoolCyclePorts, PoolAutonomyCycle
    from services.persona.test_pool_autonomy_cycle import LOW, PERSONA, Ports, observe, pool
    from services.source_ingestion.discovery_summary import read_discovery_summary

    summaries, sent = [], []

    def load(persona):
        summary = read_discovery_summary(queue_path=config.job_queue_path, tenant_id=persona["tenant_id"])
        summaries.append(summary["data_needs"])
        return summary

    def transport(method, service, path, tenant, body=None):
        sent.append((method, service, path, tenant, body))
        return {"demand_id": "rd-1", "created": True}

    real = HttpPoolCyclePorts(transport, data_needs_loader=load)

    class Wired(Ports):
        def missing_datasets(self, persona, pool):
            out = real.missing_datasets(persona, pool)
            self.last_missing_reasons = real.last_missing_reasons
            self.last_data_need_only = real.last_data_need_only
            return out

        def open_demand(self, persona, body):
            return real.open_demand(persona, body)

    persona = {**PERSONA, "tenant_id": "test", "market_scope": [market], "required_data_sources": []}
    result = PoolAutonomyCycle(Wired(), now=lambda: "2026-12-15T00:00:00Z").run(
        persona, observe(pool(), LOW), "pk1")
    assert result["status"] == "completed", result
    [(method, service, path, tenant, body)] = sent
    assert (method, service, path, tenant) == ("POST", "research", "/api/research/persona-demands", "test")
    [needs] = summaries
    assert needs["status"] == "ok", needs
    return needs, body, result["act"]["receipts"][0].get("reasons", [])


def test_compiler_need_reaches_persona_open_demand_for_the_same_tenant_and_market(tmp_path, monkeypatch):
    """Worker tick -> compiler store -> Source summary -> persona owner read -> open_demand body."""
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler

    _install_fake_client(monkeypatch, {"outcome": "needs_data", "dataset": "tw_tdcc_holders", "reason": "x"},
                         "testable")
    monkeypatch.setenv(ENABLED, "1")
    _, config = _tick(tmp_path, monkeypatch)
    store_path = config.seed_store_path.with_name("hypothesis_compiler.sqlite")

    def other(tenant, universe, dataset):
        HypothesisCompiler(lambda card, cat: {"outcome": "needs_data", "dataset": dataset, "reason": "x"},
                           CompilerStore(store_path)).compile({**_card(), "universe": universe}, tenant_id=tenant)

    other("another-tenant", "TWSE listed", "foreign_tenant_data")
    other("test", "US_EQUITY", "us_only_data")
    other("test", "somewhere", "unattributed_data")
    other("test", "TW and US equities", "mixed_data")
    needs, body, reasons = _read_and_open_demand(config)
    assert needs["by_market"]["TW"]["datasets"] == [{"dataset": "tw_tdcc_holders", "cards": 1}]
    assert body["missing_datasets"] == ["tw_tdcc_holders"]
    assert reasons == ["data_needs_excluded:market_ambiguous", "data_needs_excluded:universe_unrecognized"]


@pytest.mark.parametrize("declared,universe,reason", [
    ("", "台股與US股票", "market_ambiguous"), ("", "TW and CRYPTO_SPOT", "market_ambiguous"),
    ("", "TW and US equities", "market_ambiguous"), ("", "台股與美股", "market_ambiguous"),
    ("", "TW and USA equities", "market_ambiguous"), ("", "TW / us", "market_ambiguous"),
    ("", "tw_tdcc_holders", "universe_unrecognized"),
    ("TW", "USA equities", "market_conflict"),
    ("TW", "us stocks", "market_conflict"),
    ("", "us_equity_prices", "universe_unrecognized"),
    ("", "us_equity_prices_daily", "universe_unrecognized"),
    ("", "tw-margin-balance", "universe_unrecognized"),
    ("", "tw.tdcc_holders", "universe_unrecognized"),
    ("", "TWSE and S&P 500 constituents", "market_ambiguous"),
    ("TW", "US-only", "market_conflict"),
    ("TW", "non-TW", "market_ambiguous"),
    ("TW", "TW-US", "market_ambiguous"),
    ("", "Universe: tw-margin-balance", "universe_unrecognized"),
    ("", "dataset: tw.tdcc_holders", "universe_unrecognized"),
    ("", "TWSE and S&P500 constituents", "market_ambiguous"),
    ("TW", "No TW stocks", "market_ambiguous"),
    ("TW", "NASDAQ100 constituents", "market_conflict"),
    ("", "不包括台股", "market_ambiguous"),
    ("", "dataset: tw-stocks", "universe_unrecognized"),
    ("", "dataset: TW-market", "universe_unrecognized"),
    ("", "TWSE and NASDAQ100 constituents", "market_ambiguous"),
    ("", "TWSE and HKEX listed stocks", "market_ambiguous"),
    ("", "TW-listed", ""),
])
def test_market_attribution_through_worker_to_post(tmp_path, monkeypatch, declared, universe, reason):
    calls = _install_fake_client(
        monkeypatch, {"outcome": "needs_data", "dataset": "example_missing", "reason": "x"},
        "testable", universe=universe)
    monkeypatch.setenv(ENABLED, "1")
    _, config = _tick(tmp_path, monkeypatch, market=declared)
    assert calls.compile == 1
    needs, body, reasons = _read_and_open_demand(config, "US" if universe.startswith("us_") else "TW")
    if reason:
        assert needs["by_market"] == {}
        assert needs["market_unattributed"] == {reason: 1}
        assert body["missing_datasets"] == []
        assert "example_missing" not in json.dumps(body)
        assert reasons == [f"data_needs_excluded:{reason}"]
    else:
        assert needs["by_market"] == {
            "TW": {"datasets": [{"dataset": "example_missing", "cards": 1}], "truncated": False}}
        assert needs["market_unattributed"] == {}
        assert body["missing_datasets"] == ["example_missing"]
        assert body["evidence_ref"] == "ooda://pk1#data_need=example_missing"
        assert reasons == []


def test_ledger_counts_typed_abstentions_and_non_directional_separately(tmp_path, monkeypatch):
    """Acceptance 5 & 6: separate ledger event outcomes for typed abstentions,
    non-directional pre-compile closes, and existing outcomes; discovery probe passes."""
    import collections
    import datetime as dt
    import time

    from acceptance.discovery_pipeline_day import stage_hypothesis_cards
    from services.source_ingestion.discovery_summary import read_discovery_summary
    from services.source_ingestion.distillation_worker import DistillationJobQueue, DistillationWorker
    from services.source_ingestion.hypothesis_card import (
        ABSTENTION_NOT_A_TRADING_RULE,
        ABSTENTION_SINGLE_COMPANY_ONLY,
        ExtractionLedger,
        HypothesisExtractor,
    )
    from services.source_ingestion.hypothesis_compiler import (
        NON_DIRECTIONAL_CARD,
        CompilerStore,
        HypothesisCompiler,
        client_proposer,
    )
    from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore

    ledger_path = tmp_path / "l2_extraction_ledger.sqlite"
    queue_path = tmp_path / "q.sqlite"
    compiler_path = tmp_path / "hypothesis_compiler.sqlite"
    seeds_path = tmp_path / "seeds.jsonl"
    now = int(time.time())
    switch_iso = dt.datetime.fromtimestamp(now - 60, tz=dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    monkeypatch.setenv("PANTHEON_RELEASE_SWITCHED_AT", switch_iso)

    body = "TWSE stocks with rising monthly revenue yoy outperform over the next 20 trading days."
    span_text = "TWSE stocks with rising monthly revenue yoy outperform"

    def make_card(sid, *, direction="long", testability="testable", claim="Revenue momentum rule"):
        return {
            "claim": claim,
            "mechanism": "Investors under-react to rising monthly revenue yoy.",
            "signal_inputs": ["tw_monthly_revenue.yoy"],
            "rule_sketch": "long top revenue yoy growth for 20 days",
            "horizon": "20d",
            "universe": "TWSE listed",
            "direction": direction,
            "conditions": [],
            "cited_spans": [{"source_record_id": sid, "start": 0, "end": len(span_text), "exact_text": span_text}],
            "testability": testability,
            "predictions": [
                {
                    "statement": "Higher monthly revenue yoy leads to positive forward returns.",
                    "observable": {"dataset": "tw_monthly_revenue", "field": "yoy"},
                    "test_kind": "lead_lag",
                    "expected_sign": "+",
                    "window": {"before": 0, "after": 20},
                    "cited_spans": [{"source_record_id": sid, "start": 0, "end": len(span_text), "exact_text": span_text}],
                },
                {
                    "statement": "Close reacts positively after rising monthly revenue yoy.",
                    "observable": {"dataset": "tw_price_daily", "field": "close"},
                    "test_kind": "event_window",
                    "expected_sign": "+",
                    "window": {"before": 0, "after": 20},
                    "cited_spans": [{"source_record_id": sid, "start": 0, "end": len(span_text), "exact_text": span_text}],
                },
            ],
        }

    answers_by_sid = {
        "s-generic": ({"is_abstained": True, "abstention_reason": "no testable mechanism", "hypothesis_card": None}, None),
        "s-not-rule": ({"is_abstained": True, "abstention_reason": f"{ABSTENTION_NOT_A_TRADING_RULE}: historical group comparison", "hypothesis_card": None}, None),
        "s-single": ({"is_abstained": True, "abstention_reason": f"{ABSTENTION_SINGLE_COMPANY_ONLY}: named firm without filter", "hypothesis_card": None}, None),
        "s-neutral": ({"is_abstained": False, "abstention_reason": None, "hypothesis_card": make_card("s-neutral", direction="neutral", claim="Neutral observation")}, None),
        "s-unspec": ({"is_abstained": False, "abstention_reason": None, "hypothesis_card": make_card("s-unspec", direction="unspecified", claim="Unspecified direction")}, None),
        "s-not-expr": ({"is_abstained": False, "abstention_reason": None, "hypothesis_card": make_card("s-not-expr", claim="Not expressible rule")}, {"outcome": "not_expressible", "reason": "missing operator"}),
        "s-needs": ({"is_abstained": False, "abstention_reason": None, "hypothesis_card": make_card("s-needs", claim="Needs missing dataset")}, {"outcome": "needs_data", "dataset": "tw_missing_events", "reason": "missing"}),
        "s-compiled": ({"is_abstained": False, "abstention_reason": None, "hypothesis_card": make_card("s-compiled", claim="Tradeable revenue rule")}, _proposal()),
    }
    compile_prompts: list[str] = []

    def transport(payload):
        prompt = payload["prompt"]
        if prompt.startswith("Propose a factor_rule_v1"):
            compile_prompts.append(prompt)
            card_json = json.loads(prompt.split("\nCARD: ", 1)[1])
            for sid, (_, prop) in answers_by_sid.items():
                if prop is not None and (
                    (sid == "s-not-expr" and card_json["claim"] == "Not expressible rule")
                    or (sid == "s-needs" and card_json["claim"] == "Needs missing dataset")
                    or (sid == "s-compiled" and card_json["claim"] == "Tradeable revenue rule")
                ):
                    return {"output": {"structured_data": copy.deepcopy(prop), "usage": {"input_tokens": 10, "output_tokens": 10}}}
            raise AssertionError(f"unexpected compile call for {card_json['claim']}")
        for sid, (extract_ans, _) in answers_by_sid.items():
            if f"source_record_id={sid!r}" in prompt:
                return {"output": {"structured_data": copy.deepcopy(extract_ans), "usage": {"input_tokens": 10, "output_tokens": 10}}}
        raise AssertionError("unexpected extract prompt")

    ledger = ExtractionLedger(ledger_path, daily_cap=400)
    client = sec.SemanticExtractionClient(transport_fn=transport)
    queue = DistillationJobQueue(queue_path)
    compiler = HypothesisCompiler(client_proposer(client, ledger=ledger), CompilerStore(compiler_path), ledger=ledger)
    worker = DistillationWorker(
        queue,
        StrategySpecSeedStore(seeds_path),
        hypothesis_extractor=HypothesisExtractor(client, ledger),
        hypothesis_compiler=compiler,
    )
    for sid in answers_by_sid:
        src = _source(sid, body=body, tenant_id="test")
        queue.enqueue_source_record(src, enqueued_at=now)
    result = worker.run_pending(limit=20, now=dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).isoformat())
    assert result.created == 1
    assert result.skipped == 7
    assert len(compile_prompts) == 3  # neutral, unspecified, and all abstentions skipped before compile
    assert ledger.summary()["compile_calls"] == 3
    assert ledger.calls_today() == 8 + 3

    raw_counts = collections.Counter(e["outcome"] for e in ledger.events())
    assert raw_counts["no_hypothesis"] == 3
    assert raw_counts[NON_DIRECTIONAL_CARD] == 2
    assert raw_counts["not_expressible"] == 1
    assert raw_counts["needs_data"] == 1
    assert raw_counts["compiled"] == 1
    assert raw_counts["card"] == 5
    assert ABSTENTION_NOT_A_TRADING_RULE not in raw_counts
    assert ABSTENTION_SINGLE_COMPANY_ONLY not in raw_counts

    counts = ledger.outcome_counts()
    assert counts["no_hypothesis"] == 1
    assert counts[ABSTENTION_NOT_A_TRADING_RULE] == 1
    assert counts[ABSTENTION_SINGLE_COMPANY_ONLY] == 1
    assert counts[NON_DIRECTIONAL_CARD] == 2
    assert counts["not_expressible"] == 1
    assert counts["needs_data"] == 1
    assert counts["compiled"] == 1
    assert counts["card"] == 5

    assert queue.get("s-neutral").skip_reason == f"hypothesis_not_expressible: {NON_DIRECTIONAL_CARD}:neutral"
    assert queue.get("s-unspec").skip_reason == f"hypothesis_not_expressible: {NON_DIRECTIONAL_CARD}:unspecified"

    summary = read_discovery_summary(
        queue_path=queue_path,
        ledger_path=ledger_path,
        compiler_store_path=compiler_path,
        tenant_id="test",
        now=now + 1,
        release_switched_at=switch_iso,
    )
    llm_calls = summary["llm_calls"]
    board = {
        "meta": {"surfaces": {
            "alpha_factory_hypothesis_cards": {"status": "ok"},
            "alpha_factory_llm_calls": {"status": "ok"},
        }},
        "data": {
            "counts": {
                "llm_calls_today": {
                    "status": "ok",
                    "value": llm_calls["calls"],
                    "cap": llm_calls["daily_cap"],
                    "distinct_sources": llm_calls["distinct_sources"],
                },
                "hypothesis_cards_today": {"status": "ok", "value": summary["hypothesis_cards"]["today"]},
            },
            "discovery_summary": {
                "llm_calls": llm_calls,
                "closed_last_24h": summary["closed_text_records"]["last_24h"],
            },
            "discovered": [
                {
                    "kind": "hypothesis_card",
                    "source_id": c["source_id"],
                    "title": c["title"],
                    "claim": c["claim"],
                    "claim_status": c["claim_status"],
                    "since": c["carded_at"],
                }
                for c in summary["hypothesis_cards"]["newest"]
            ],
        },
    }
    stage = stage_hypothesis_cards(board, dt.datetime.fromtimestamp(now + 1, tz=dt.timezone.utc))
    assert stage["status"] == "passed", stage
    assert stage["values"]["verified_last_24h"] == 1
    assert stage["values"]["ritual_events_since_switch"] == 0
