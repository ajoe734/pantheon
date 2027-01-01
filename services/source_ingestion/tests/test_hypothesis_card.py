"""Replay the closure paths in discovery probe 52831551821 without model calls."""

from services.source_ingestion.hypothesis_card import (
    fixed_defect_for_skip_reason,
    is_model_answer_shape_failure,
)
from services.source_ingestion.hypothesis_compiler import NEEDS_DATA, CompilerStore, HypothesisCompiler


def test_catalogued_price_inputs_do_not_supply_missing_event_or_index_data():
    proposals = []

    def propose(card, catalogue):
        proposals.append(card)
        return {"outcome": NEEDS_DATA, "dataset": "tw_index_5m"}

    compiler = HypothesisCompiler(propose, CompilerStore())
    event = {
        "testability": "needs_data:news_publication_timestamps",
        "signal_inputs": ["tw_price_daily.close", "tw_price_daily.volume", "tw_index_daily.close"],
    }
    intraday = {
        "testability": "testable",
        "signal_inputs": [
            "tw_price_5m.close", "tw_price_daily.close", "tw_index_daily.open",
            "tw_index_daily.low", "tw_index_daily.high", "tw_index_daily.close",
        ],
    }
    first = compiler.compile(event)
    assert (first.status, first.dataset) == (NEEDS_DATA, "news_publication_timestamps")
    assert not proposals
    second = compiler.compile(intraday)
    assert (second.status, second.dataset) == (NEEDS_DATA, "tw_index_5m")
    assert proposals == [intraday]
    assert not compiler.store.drafts()


def test_invalid_json_is_an_answer_shape_failure_only():
    reason = (
        'hypothesis_extraction_failed: invalid_schema: {"status":"provider_error",'
        '"error_code":"OPENCLAW_TOOL_ARGS_INVALID_JSON","message":"model answer is not valid JSON"}'
    )
    assert is_model_answer_shape_failure(reason)
    assert fixed_defect_for_skip_reason(reason) is None


# --- HYPOTHESIS-CARD-TRADEABLE-RULE-20270101 --------------------------------


def test_typed_abstention_reason_parsing():
    from services.source_ingestion.hypothesis_card import (
        ABSTENTION_NOT_A_TRADING_RULE,
        ABSTENTION_SINGLE_COMPANY_ONLY,
        typed_abstention_reason,
    )

    assert typed_abstention_reason("not_a_trading_rule") == ABSTENTION_NOT_A_TRADING_RULE
    assert typed_abstention_reason("not_a_trading_rule: event study tied to one date") == ABSTENTION_NOT_A_TRADING_RULE
    assert typed_abstention_reason("NOT_A_TRADING_RULE - comparison of past periods") == ABSTENTION_NOT_A_TRADING_RULE
    assert typed_abstention_reason("not_a_trading_rule.") == ABSTENTION_NOT_A_TRADING_RULE
    assert typed_abstention_reason("not_a_trading_rule：事後比較") == ABSTENTION_NOT_A_TRADING_RULE
    assert typed_abstention_reason("not_a_trading_rule_extra") is None
    assert typed_abstention_reason("single_company_only") == ABSTENTION_SINGLE_COMPANY_ONLY
    assert typed_abstention_reason("single_company_only(one named issuer)") == ABSTENTION_SINGLE_COMPANY_ONLY
    assert typed_abstention_reason("no testable mechanism") is None
    assert typed_abstention_reason("") is None
    assert typed_abstention_reason(None) is None


def test_extraction_ledger_outcome_counts_splits_typed_abstentions_and_strips_retry_prefix():
    from datetime import datetime, timedelta, timezone

    from services.source_ingestion.connectors.base import SourceRecord, SourceRecordStatus, SourceType
    from services.source_ingestion.hypothesis_card import (
        ABSTENTION_NOT_A_TRADING_RULE,
        ABSTENTION_SINGLE_COMPANY_ONLY,
        ExtractionLedger,
        HypothesisExtractor,
    )
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient

    ledger = ExtractionLedger(":memory:", daily_cap=400)
    ledger.record("s-plain-1", "no_hypothesis", "no testable mechanism")
    ledger.record("s-plain-2", "no_hypothesis", "")
    ledger.record("s-not-rule", "no_hypothesis", "not_a_trading_rule: event study")
    ledger.record("s-single", "no_hypothesis", "single_company_only: named issuer")

    ev_r1 = ledger.record("s-retry-not-rule", "no_hypothesis", "not_a_trading_rule: past comparison")
    ev_r2 = ledger.record("s-retry-single", "no_hypothesis", "single_company_only: single stock")
    ev_r3 = ledger.record("s-retry-plain", "no_hypothesis", "no testable mechanism")
    assert ev_r1 is not None and ev_r2 is not None and ev_r3 is not None
    ledger.tag_model_answer_shape_retry(ev_r1, "distill-job-1")
    ledger.tag_model_answer_shape_retry(ev_r2, "distill-job-1")
    ledger.tag_model_answer_shape_retry(ev_r3, "distill-job-1")

    ledger.record("s-other", "card", "testable; reanchored_spans=0")
    ledger.record("s-other", "compiled", "sha256:abc")
    ledger.record("s-other", "failed", "invalid_schema: bad")
    ledger.record("s-other", "non_directional_card", "direction=neutral")

    raw_abstentions = [e for e in ledger.events() if e["source_id"] != "s-other"]
    assert len(raw_abstentions) == 7
    assert all(e["outcome"] == "no_hypothesis" for e in raw_abstentions)

    assert ledger.outcome_counts() == {
        "no_hypothesis": 3,
        ABSTENTION_NOT_A_TRADING_RULE: 2,
        ABSTENTION_SINGLE_COMPANY_ONLY: 2,
        "card": 1,
        "compiled": 1,
        "failed": 1,
        "non_directional_card": 1,
    }
    assert ledger.outcome_counts("s-retry-not-rule") == {ABSTENTION_NOT_A_TRADING_RULE: 1}
    assert ledger.outcome_counts("s-retry-plain") == {"no_hypothesis": 1}

    # Verify `since` filtering across ISO Z and +00:00 timestamps.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    cutoff_z = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert ledger._keeper is not None
    ledger._keeper.execute("UPDATE events SET ts=? WHERE source_id='s-plain-1'", (old_ts,))
    ledger._keeper.execute("UPDATE events SET ts=? WHERE source_id='s-not-rule'", (old_ts,))
    ledger._keeper.commit()
    assert ledger.outcome_counts(since=cutoff_z) == {
        "no_hypothesis": 2,
        ABSTENTION_NOT_A_TRADING_RULE: 1,
        ABSTENTION_SINGLE_COMPANY_ONLY: 2,
        "card": 1,
        "compiled": 1,
        "failed": 1,
        "non_directional_card": 1,
    }

    # Uppercase + leading spaces abstention is normalized at storage time while keeping outcome no_hypothesis.
    def transport(_payload):
        return {
            "output": {
                "structured_data": {
                    "is_abstained": True,
                    "abstention_reason": "  NOT_A_TRADING_RULE: past comparison",
                    "hypothesis_card": None,
                },
                "usage": {"input_tokens": 10, "output_tokens": 10},
            }
        }

    ext_ledger = ExtractionLedger(":memory:", daily_cap=400)
    extractor = HypothesisExtractor(SemanticExtractionClient(transport_fn=transport), ext_ledger)
    src = SourceRecord(
        source_id="s-upper",
        connector_id="test-news",
        source_type=SourceType.NEWS,
        title="Taiwan stock study",
        content_ref="urn:test:s-upper",
        status=SourceRecordStatus.NORMALIZED,
        metadata={
            "tenant_id": "test",
            "body": "Taiwan stock attention was compared across volatility regimes.",
            "language": "en",
            "market": "TW",
            "license_scope": "collector_public_web",
            "access_scope": ["research"],
        },
    )
    out = extractor.extract(src, digest="d1")
    assert out.status == "no_hypothesis"
    assert out.extra["abstention_code"] == ABSTENTION_NOT_A_TRADING_RULE
    ev = ext_ledger.events("s-upper")
    assert len(ev) == 1
    assert ev[0]["outcome"] == "no_hypothesis"
    assert ev[0]["detail"] == "not_a_trading_rule: past comparison"
    assert ext_ledger.outcome_counts("s-upper") == {ABSTENTION_NOT_A_TRADING_RULE: 1}


def test_offline_replay_six_shapes_preserve_market_rule_fingerprint(tmp_path, monkeypatch):
    """Acceptance 7: offline replay of all six real row shapes with synthetic texts
    and recorded model answers validated against both jsonschema and the adapter."""
    import collections
    import copy
    import json
    from pathlib import Path

    import jsonschema

    from services.source_ingestion.connectors.base import SourceRecord, SourceRecordStatus, SourceType
    from services.source_ingestion.distillation_worker import DistillationJobQueue, DistillationWorker
    from services.source_ingestion.hypothesis_card import (
        ABSTENTION_NOT_A_TRADING_RULE,
        ABSTENTION_SINGLE_COMPANY_ONLY,
        ExtractionLedger,
        HypothesisExtractor,
        hypothesis_card_model_schema,
    )
    from services.source_ingestion.hypothesis_compiler import (
        COMPILED,
        CompilerStore,
        HypothesisCompiler,
        client_proposer,
    )
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore

    adapter_dir = Path(__file__).resolve().parents[2] / "openclaw-gateway-adapter"
    monkeypatch.syspath_prepend(str(adapter_dir))
    from assistant_openclaw_provider import _validate_extraction_arguments

    schema = hypothesis_card_model_schema()
    validator = jsonschema.Draft7Validator(schema)

    def span(sid: str, text: str, quote: str) -> dict:
        start = text.index(quote)
        return {"source_record_id": sid, "start": start, "end": start + len(quote), "exact_text": quote}

    # Shape 4: synthetic named company list with stated catalogue-expressible characteristic
    char_text = (
        "Taiwan listed semiconductor stocks BetaChip and GammaSemi saw strong demand. "
        "Screen Taiwan stocks whose monthly revenue yoy exceeds the threshold, "
        "then rank survivors by trading volume. Enter when close exceeds its moving average and exit after 10 days."
    )
    char_screen = "Screen Taiwan stocks whose monthly revenue yoy exceeds the threshold, then rank survivors by trading volume."
    char_entry = "Enter when close exceeds its moving average and exit after 10 days."
    char_card = {
        "claim": "High monthly revenue yoy and volume filter Taiwan stocks with moving-average entry",
        "mechanism": "Strong monthly revenue growth signals sustained earnings demand across the market.",
        "signal_inputs": ["tw_monthly_revenue.yoy", "tw_price_daily.volume", "tw_price_daily.close"],
        "rule_sketch": "screen monthly revenue yoy > threshold then rank by volume; enter close > ma; exit 10d",
        "horizon": "10d",
        "universe": "TWSE listed",
        "direction": "long",
        "conditions": [],
        "cited_spans": [span("shape-named-with-char", char_text, char_screen)],
        "testability": "testable",
        "screen_idea": {
            "statement": char_screen,
            "signal_inputs": [
                {"dataset": "tw_monthly_revenue", "field": "yoy"},
                {"dataset": "tw_price_daily", "field": "volume"},
            ],
            "cited_spans": [span("shape-named-with-char", char_text, char_screen)],
        },
        "entry_idea": {
            "statement": char_entry,
            "signal_inputs": [{"dataset": "tw_price_daily", "field": "close"}],
            "cited_spans": [span("shape-named-with-char", char_text, char_entry)],
        },
        "predictions": [
            {
                "statement": "Monthly revenue yoy predicts positive forward stock returns.",
                "observable": {"dataset": "tw_monthly_revenue", "field": "yoy"},
                "test_kind": "lead_lag",
                "expected_sign": "+",
                "window": {"before": 0, "after": 10},
                "cited_spans": [span("shape-named-with-char", char_text, char_screen)],
            },
            {
                "statement": "Close rises after breaking above its moving average.",
                "observable": {"dataset": "tw_price_daily", "field": "close"},
                "test_kind": "event_window",
                "expected_sign": "+",
                "window": {"before": 0, "after": 10},
                "cited_spans": [span("shape-named-with-char", char_text, char_entry)],
            },
        ],
    }
    char_proposal = {
        "outcome": "factor_rule",
        "strategy_logic": {
            "kind": "factor_rule_v1",
            "inputs": [
                {"name": "rev_yoy", "dataset": "tw_monthly_revenue", "field": "yoy", "availability_lag_days": 10},
                {"name": "vol", "dataset": "tw_price_daily", "field": "volume", "availability_lag_days": 0},
                {"name": "px", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0},
            ],
            "signal": {"op": "ts_mean", "args": [{"ref": "px"}, {"const_param": "ma_w"}]},
            "entry": {"long_when": {"op": "gt", "args": [{"ref": "px"}, {"ref": "signal"}]}, "short_when": None},
            "exit": {"max_holding_bars": {"const_param": "hold"}, "flat_when": None},
            "strength": {"op": "clip01", "args": [{"op": "abs", "args": [{"ref": "rev_yoy"}]}]},
            "screen": {
                "version": "candidate_screen.v1",
                "min_size": {"const_param": "min_sz"},
                "eligibility": {
                    "min_history_bars": {"const_param": "hist"},
                    "liquidity_window": {"const_param": "liq_w"},
                    "min_median_traded_value": {"const_param": "liq_v"},
                },
                "steps": [
                    {"kind": "filter", "expression": {"op": "gt", "args": [{"ref": "rev_yoy"}, {"const_param": "yoy_min"}]}, "refresh": "monthly"},
                    {"kind": "rank", "expression": {"ref": "vol"}, "side": "top", "count": {"const_param": "top_n"}, "refresh": "daily"},
                ],
            },
        },
        "parameters": {
            "market": "TW",
            "ma_w": 20, "hold": 10, "min_sz": 3, "hist": 60, "liq_w": 20,
            "liq_v": 10000000, "yoy_min": 0.1, "top_n": 10,
        },
        "mutation_surface": {
            "controls": [
                {"parameter_key": k, "value_type": "number", "current_value": v,
                 "allowed_range": {"min": v, "max": v}, "step": 1}
                for k, v in {
                    "ma_w": 20, "hold": 10, "min_sz": 3, "hist": 60, "liq_w": 20,
                    "liq_v": 10000000, "yoy_min": 0.1, "top_n": 10,
                }.items()
            ],
            "immutable_parameters": [],
        },
    }

    # Shape 6: market-wide rule from existing recorded fixture (must keep exact base fingerprint)
    fixture_path = Path(__file__).with_name("fixtures") / "hypothesis_screen_entry_recorded.json"
    market_rec = json.loads(fixture_path.read_text(encoding="utf-8"))
    market_answer = copy.deepcopy(market_rec["response"]["output"]["structured_data"])
    market_card = market_answer["hypothesis_card"]
    for s in [market_card, market_card["screen_idea"], market_card["entry_idea"]]:
        for sp in s["cited_spans"]:
            sp["source_record_id"] = "shape-market-wide"
    market_text = market_rec["stored_text"]

    cases = [
        (
            "shape-event-date",
            "On 2026-12-18 a Taiwan stock index rebalancing event shifted closing volume for one day.",
            {"is_abstained": True, "abstention_reason": f"{ABSTENTION_NOT_A_TRADING_RULE}: study tied to one calendar date", "hypothesis_card": None},
            None,
        ),
        (
            "shape-two-group-compare",
            "Taiwan stock market attention was compared between high volatility months and low volatility months in 2026.",
            {"is_abstained": True, "abstention_reason": f"{ABSTENTION_NOT_A_TRADING_RULE}: compares past volatility periods without an entry rule", "hypothesis_card": None},
            None,
        ),
        (
            "shape-revenue-forecast",
            "An analyst forecasts next-quarter Taiwan equity firm revenue to rise ten percent year over year.",
            {"is_abstained": True, "abstention_reason": f"{ABSTENTION_NOT_A_TRADING_RULE}: forecast of a company result without a trading rule", "hypothesis_card": None},
            None,
        ),
        (
            "shape-named-with-char",
            char_text,
            {"is_abstained": False, "abstention_reason": None, "hypothesis_card": char_card},
            char_proposal,
        ),
        (
            "shape-named-no-char",
            "Taiwan listed AlphaCorp announced a new factory opening in southern Taiwan with no market factor stated.",
            {"is_abstained": True, "abstention_reason": f"{ABSTENTION_SINGLE_COMPANY_ONLY}: names one company with no catalogue-expressible filter", "hypothesis_card": None},
            None,
        ),
        (
            "shape-market-wide",
            market_text,
            market_answer,
            copy.deepcopy(market_rec["proposal"]),
        ),
    ]

    answers_by_sid = {}
    proposals_by_claim = {}
    for sid, _text, ans, prop in cases:
        validator.validate(ans)
        _validate_extraction_arguments(ans, schema)
        answers_by_sid[sid] = ans
        if prop is not None:
            proposals_by_claim[ans["hypothesis_card"]["claim"]] = prop

    compile_calls = []

    def transport(payload):
        prompt = payload["prompt"]
        if prompt.startswith("Propose a factor_rule_v1"):
            card_json = json.loads(prompt.split("\nCARD: ", 1)[1])
            compile_calls.append(card_json["claim"])
            return {"output": {"structured_data": copy.deepcopy(proposals_by_claim[card_json["claim"]]),
                               "usage": {"input_tokens": 10, "output_tokens": 10}}}
        for sid in answers_by_sid:
            if f"source_record_id={sid!r}" in prompt:
                return {"output": {"structured_data": copy.deepcopy(answers_by_sid[sid]),
                                   "usage": {"input_tokens": 10, "output_tokens": 10}}}
        raise AssertionError("unexpected extract prompt")

    ledger = ExtractionLedger(tmp_path / "l2_extraction_ledger.sqlite", daily_cap=400)
    client = SemanticExtractionClient(transport_fn=transport)
    compiler_store = CompilerStore(tmp_path / "hypothesis_compiler.sqlite")
    compiler = HypothesisCompiler(client_proposer(client, ledger=ledger), compiler_store, ledger=ledger)
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    worker = DistillationWorker(
        queue,
        StrategySpecSeedStore(tmp_path / "seeds.jsonl"),
        hypothesis_extractor=HypothesisExtractor(client, ledger),
        hypothesis_compiler=compiler,
    )

    for idx, (sid, text, _ans, _prop) in enumerate(cases):
        rec = SourceRecord(
            source_id=sid,
            connector_id="test-news",
            source_type=SourceType.NEWS,
            title=f"Taiwan stock {sid}",
            content_ref=f"urn:test:{sid}",
            status=SourceRecordStatus.NORMALIZED,
            metadata={
                "tenant_id": "test",
                "body": text,
                "language": "en",
                "market": "TW",
                "license_scope": "collector_public_web",
                "access_scope": ["research"],
            },
        )
        queue.enqueue_source_record(rec, enqueued_at=1000 + idx)

    result = worker.run_pending(limit=20, now="2027-01-01T08:00:00Z")
    assert result.created == 2
    assert result.skipped == 4
    assert len(compile_calls) == 2  # only the two tradeable cards reached compilation
    assert ledger.summary()["compile_calls"] == 2

    raw_counts = collections.Counter(e["outcome"] for e in ledger.events())
    assert raw_counts["no_hypothesis"] == 4
    assert raw_counts["card"] == 2
    assert raw_counts[COMPILED] == 2
    assert ABSTENTION_NOT_A_TRADING_RULE not in raw_counts
    assert ABSTENTION_SINGLE_COMPANY_ONLY not in raw_counts

    outcome_counts = ledger.outcome_counts()
    assert outcome_counts[ABSTENTION_NOT_A_TRADING_RULE] == 3
    assert outcome_counts[ABSTENTION_SINGLE_COMPANY_ONLY] == 1
    assert outcome_counts["card"] == 2
    assert outcome_counts[COMPILED] == 2
    assert "no_hypothesis" not in outcome_counts

    for sid in ("shape-event-date", "shape-two-group-compare", "shape-revenue-forecast"):
        assert queue.get(sid).skip_reason.startswith(f"no_hypothesis: {ABSTENTION_NOT_A_TRADING_RULE}:")
        sid_events = ledger.events(sid)
        assert len(sid_events) == 1
        assert sid_events[0]["outcome"] == "no_hypothesis"
        assert sid_events[0]["detail"].startswith(f"{ABSTENTION_NOT_A_TRADING_RULE}:")
    assert queue.get("shape-named-no-char").skip_reason.startswith(f"no_hypothesis: {ABSTENTION_SINGLE_COMPANY_ONLY}:")
    named_events = ledger.events("shape-named-no-char")
    assert len(named_events) == 1
    assert named_events[0]["outcome"] == "no_hypothesis"
    assert named_events[0]["detail"].startswith(f"{ABSTENTION_SINGLE_COMPANY_ONLY}:")
    assert queue.get("shape-named-with-char").status == "done"
    assert queue.get("shape-market-wide").status == "done"

    # Base rule fingerprint for the recorded market-wide rule must remain identical.
    base_market_card = market_rec["response"]["output"]["structured_data"]["hypothesis_card"]
    base_compiled = HypothesisCompiler(lambda *_: copy.deepcopy(market_rec["proposal"]), CompilerStore()).compile(base_market_card)
    assert base_compiled.status == COMPILED
    assert base_compiled.fingerprint == "sha256:af4118a7243aadfaa9cb2dc46c9d573e5075a99285aab42caa5b58ea61beeb4c"
    market_card_saved = ledger.get_card("shape-market-wide", queue.get("shape-market-wide").source_digest)
    assert market_card_saved is not None
    replayed_market_out = compiler_store.get_outcome(
        __import__("services.source_ingestion.hypothesis_compiler", fromlist=["card_key"]).card_key(market_card_saved)
    )
    assert replayed_market_out["fingerprint"] == base_compiled.fingerprint
    draft = compiler_store.get_draft(replayed_market_out["fingerprint"])
    assert draft["artifact"]["screen_fingerprint"] == base_compiled.artifact["screen_fingerprint"]
    assert draft["artifact"]["entry_fingerprint"] == base_compiled.artifact["entry_fingerprint"]
