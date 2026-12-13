"""One admitted bar of one exact model is one decision, whatever rewrites the stored daily history."""
from copy import deepcopy
import hashlib
import json

import pytest

from services.execution.lean_runtime import paper_signal_producer as psp
from services.execution.lean_runtime.intraday_settlement import index_slot_id
from services.execution.lean_runtime.paper_signal_producer import CurrentArtifactStrategy
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.test_paper_signal_producer import PaperSignalProducer
from services.registry.candidate_pool import MARKET_FEATURE_KEY
from services.registry.portfolio_envelope import build_portfolio_envelope
from services.registry.test_candidate_pool import recorded_market, screen_artifact
from services.research.tests.test_candidate_pool_parity import paper_binding


SINGLE_ID = "dec-rb-daily-1a4fb3f34cba1f98291be644"
PORTFOLIO_IDS = {"2317.TW": "dec-rb-screen-recorded-38b2fee43da7f5463077f63f",
                 "2330.TW": "dec-rb-screen-recorded-9ad55b41072e229d26081ebb"}


def _day(market):
    return market["trading_sessions"][-1]


def _rewrite(binding, tag):
    """A later daily_bars manifest write: same bars, new source ref digest."""
    market = deepcopy(binding["features"][MARKET_FEATURE_KEY])
    market["source_refs"] = [f"daily_bars@sha256:{tag}"] + list(market["source_refs"][1:])
    out = deepcopy(binding)
    out["features"] = {MARKET_FEATURE_KEY: market}
    for row in out["market_inputs"].values():
        row["source_ref"] = market["source_refs"][0]
    return out


def _binding(kind, day=None):
    market = recorded_market()
    artifact = screen_artifact()
    if kind == "portfolio":
        artifact = build_portfolio_envelope(artifact_id="screen-env", strategy_id="screen-env",
            version="1.0.0", members=[{"member_id": "screen", "artifact": artifact, "risk_weight": 1}])
    return paper_binding(artifact, market, day or _day(market))


def _ids(binding, strategy=None):
    day = binding["market_inputs"][next(iter(binding["market_inputs"]))]["event_time"][:10]
    out = (strategy or CurrentArtifactStrategy())(binding, day + "T12:00:00Z")["portfolio_decisions"]
    return {o["symbol"]: o["decision_id"] for o in out}, out


@pytest.mark.parametrize("kind", ["single", "portfolio"])
def test_screened_decision_id_ignores_daily_bars_manifest_rewrite(kind):
    first = _binding(kind)
    ids_a, out_a = _ids(first)
    ids_b, out_b = _ids(_rewrite(first, "b" * 64))
    assert ids_a and ids_a == ids_b
    digests = lambda out: {o["metadata"].get("candidate_pool_digest") or json.dumps(
        o["metadata"].get("member_candidate_pool_digests"), sort_keys=True) for o in out}
    assert digests(out_a) != digests(out_b)  # the pool digest is still recorded, and did change


def _complete_all(store):
    done = []
    for signal in store.get_pending():
        fence = store.begin_execution(signal)
        assert fence.status == "acquired"
        assert store.complete_execution(signal["signal_id"], fence.token)
        store.ack(signal)
        done.append(signal["signal_id"])
    return done


@pytest.mark.parametrize("kind", ["single", "portfolio"])
def test_rewrite_between_polls_gives_one_slot_one_pending_one_enqueue(kind):
    first = _binding(kind)
    second = _rewrite(first, "c" * 64)
    store = InMemoryPendingSignalStore()
    producer = PaperSignalProducer(store_for=lambda _: store, strategy=CurrentArtifactStrategy())
    day = _day(recorded_market())
    executed, counts = [], []
    for binding, at in ((first, "12:00:00"), (second, "12:05:00"), (first, "12:10:00"), (second, "12:15:00")):
        counts.append(producer.produce(binding, f"{day}T{at}Z"))
        executed += _complete_all(store)
    assert producer.degraded_bindings == {}
    assert counts[0] >= 1 and counts[1:] == [0, 0, 0], counts
    assert len(executed) == len(set(executed)) == counts[0]
    keys = list(store._decision_records)
    assert len([k for k in keys if k.endswith("#intraday-pending")]) == 1
    assert [k for k in keys if k.startswith("intraday-pending-index-")] == [index_slot_id(first["binding_id"], day, 0)]
    assert len([k for k in keys if k.endswith("#intraday-enqueued")]) == 1
    # the pool snapshots of both manifests are still recorded; only identity ignores them
    assert len([k for k in keys if k.startswith("candidate-pool-")]) == 2


def test_new_bar_date_is_a_new_decision():
    market = recorded_market()
    a, b = market["trading_sessions"][-2:]
    ids_a, _ = _ids(_binding("single", a))
    ids_b, _ = _ids(_binding("single", b))
    assert ids_a.keys() == ids_b.keys() and all(ids_a[s] != ids_b[s] for s in ids_a)


def _unscreened_portfolio_binding():
    market = recorded_market()
    factor = screen_artifact()
    factor["strategy_logic"].pop("screen")
    factor["strategy_logic"]["inputs"] = [factor["strategy_logic"]["inputs"][0]]
    factor["parameters"].update(symbols=["2330.TW", "2317.TW"])
    for control in factor["mutation_surface"]["controls"]:
        if control["parameter_key"] in factor["parameters"]:
            control["current_value"] = factor["parameters"][control["parameter_key"]]
    portfolio = build_portfolio_envelope(artifact_id="plain-env", strategy_id="plain-env", version="1.0.0",
        members=[{"member_id": "a", "artifact": factor, "risk_weight": 1}])
    return paper_binding(portfolio, market, _day(market))


def test_unscreened_ids_are_unchanged_fixed_inputs():
    """Ids recorded by the code before this change; parked records on hosted must not be orphaned."""
    from services.execution.lean_runtime.test_paper_signal_producer import TestDailyBarDecisionIdentity as T
    single = CurrentArtifactStrategy()(T()._binding(), "2026-06-12T10:30:00Z")
    assert single["decision_id"] == SINGLE_ID
    ids, _ = _ids(_unscreened_portfolio_binding())
    assert ids == PORTFOLIO_IDS
    assert len(set(ids.values())) == len(ids) >= 2  # symbols of one portfolio bar keep separate ids


def test_grading_lookup_reproduces_earlier_screened_portfolio_decisions():
    """decision_id_for_bar is built from today's key: before, a screened member's pool digest made it miss."""
    market = recorded_market()
    earlier, today = market["trading_sessions"][-2:]
    earlier_ids, _ = _ids(_binding("portfolio", earlier))
    today_binding = _binding("portfolio", today)
    strategy = CurrentArtifactStrategy(expression_layer=True, candidates_builder=_candidates(),
        expression_inputs=lambda _: {"persona_book": {}, "risk_budget": {"available_cash": 1e5, "gross_limit": 2e5, "gross_used": 0.0}})
    outputs = strategy(today_binding, today + "T12:00:00Z")["portfolio_decisions"]
    looked_up = {}
    for output in outputs:
        grading = (output.get("expression") or {}).get("grading")
        assert grading is not None, output["symbol"]
        looked_up[output["symbol"]] = grading["decision_id_for_bar"](earlier)
    assert looked_up and looked_up == {s: i for s, i in earlier_ids.items() if s in looked_up}


def _candidates():
    from services.execution.lean_runtime.test_paper_signal_producer import _expression_candidates
    return _expression_candidates()
