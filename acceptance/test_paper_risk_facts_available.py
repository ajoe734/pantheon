"""Controls for the read-only paper-risk-facts-available probe."""
import importlib.machinery
import importlib.util
from pathlib import Path

from services.execution.lean_runtime.expression_inputs import ExpressionInputsUnavailable

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("paper_risk_facts_probe", str(ROOT / "acceptance" / "probes" / "paper-risk-facts-available"))
spec = importlib.util.spec_from_loader(loader.name, loader)
probe = importlib.util.module_from_spec(spec)
loader.exec_module(probe)

BUDGET = {"turnover_limit": 0.3, "turnover_used": 0.0, "turnover_unavailable": False,
          "max_sector_exposure": {"24": 0.15}, "sector_by_underlying": {"2330": "24"}, "missing_sector_underlyings": [],
          "liquidity_constraints": {"max_order_pct_adv": 0.0001}, "avg_daily_volume_by_underlying": {"2330": 5e6}}
BINDING = {"binding_id": "rb-1", "persona_id": "p-2330", "symbol": "2330.TW"}


def test_passes_when_every_set_limit_has_its_used_value():
    assert probe.judge([BINDING], lambda b: {"risk_budget": BUDGET}) == ([], 1)


def test_names_the_persona_and_each_limit_without_a_used_value():
    budget = {**BUDGET, "turnover_used": None, "turnover_unavailable": True, "sector_by_underlying": {},
              "avg_daily_volume_by_underlying": {}}
    failures, _ = probe.judge([BINDING], lambda b: {"risk_budget": budget})
    assert failures == [{"persona": "p-2330", "limit": limit}
                        for limit in ("turnover_limit", "max_sector_exposure", "liquidity_constraints")]


def test_a_limit_that_is_not_set_is_not_judged_and_the_provider_gets_the_decided_symbol():
    seen = []
    budget = {"turnover_limit": None, "max_sector_exposure": None, "liquidity_constraints": {}}
    assert probe.judge([BINDING], lambda b: seen.append(b["decision_symbols"]) or {"risk_budget": budget})[0] == []
    assert seen == [["2330.TW"]]


def test_unreadable_inputs_and_unknown_symbol_fail_naming_the_persona():
    def raises(_b):
        raise ExpressionInputsUnavailable("ledger", "x")
    assert probe.judge([BINDING], raises)[0] == [{"persona": "p-2330", "limit": "inputs_unavailable:ledger"}]
    assert probe.judge([{"persona_id": "p-x"}], raises)[0] == [{"persona": "p-x", "limit": "decided_symbol_unknown"}]


def test_main_without_read_configuration_is_unverifiable(monkeypatch, capsys):
    monkeypatch.delenv("PANTHEON_RUNTIME_MANAGER_URL", raising=False)
    assert probe.main() == 77
    assert "token" not in capsys.readouterr().out


HYDRATED = {  # RuntimeBinding.to_dict(): the persona id lives under metadata
    "binding_id": "rb-9", "status": "active", "deployment_mode": "paper",
    "metadata": {"persona_id": "p-hydrated", "symbols": ["2330"]},
}


def test_a_hydrated_binding_names_its_persona_from_metadata():
    seen = []
    budget = {"turnover_limit": 0.3, "turnover_used": None, "turnover_unavailable": True}
    failures, checked = probe.judge([HYDRATED], lambda b: seen.append(b["decision_symbols"]) or {"risk_budget": budget})
    assert failures == [{"persona": "p-hydrated", "limit": "turnover_limit"}]
    assert (checked, seen) == (1, [["2330"]])


def test_main_skips_trader_servant_paper_books(monkeypatch, capsys):
    import services.execution.lean_runtime.paper_signal_producer as producer
    import services.execution.lean_runtime.expression_inputs as inputs

    servant = {**HYDRATED, "binding_id": "rb-servant", "metadata": {"persona_id": "p-s", "book_kind": producer.TRADER_SERVANT_PAPER_BOOK_KIND, "symbols": ["2330"]}}
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime-manager")
    monkeypatch.setattr(producer, "fetch_eligible_paper_bindings", lambda url, raise_on_error=False: [servant, HYDRATED])
    judged = []
    monkeypatch.setattr(probe, "judge", lambda bindings, provider: judged.extend(b["binding_id"] for b in bindings) or ([], len(bindings)))
    monkeypatch.setattr(inputs, "build_production_expression_inputs", lambda: None)
    assert probe.main() == 0
    assert judged == ["rb-9"]

