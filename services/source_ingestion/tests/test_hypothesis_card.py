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
