"""Offline exchange identity checks through the same entry point as hosted receipts."""
import json

import pytest

from acceptance.test_intraday_hosted import (
    D, T, LIVE_OBS, RECDIR_REL, SYMBOL, basis_record, build, edit, lineage, with_components, write,
)
from acceptance.test_intraday_hosted_native_records import _add_native_pcb_only_chain, _run_cli


@pytest.fixture
def root(tmp_path):
    return build(tmp_path)


def change(root, name, fn, chain="c1"):
    path = root / "chains" / chain / f"{name}.json"
    record = json.loads(path.read_text())
    fn(record)
    write(path, record)


def qualify(root, symbol, chain="c1"):
    def update(record):
        record["symbol"] = symbol
        if "decision_out" in record:
            record["decision_out"]["symbol"] = symbol

    for name in ("decision", "pending", "settlement"):
        change(root, name, update, chain)


def observe(root, symbol, **envelope):
    edit(root / "live_intraday.json", observation=dict(LIVE_OBS, symbol=symbol), **envelope)
    return _run_cli(root)


@pytest.mark.parametrize("decision,observed,expected", [
    ("2330.TWSE", "2330.TWSE", 0),
    ("2330.TWSE", "2330.TPEX", 1),
    ("2330.TWSE", "2317.TWSE", 1),
    ("2330.TWSE", "2330.twse", 0),
    ("2330.TWSE", "2330", 0),
    ("2330.TPEX", "2330.TWSE", 1),
    ("2330.TPEX", "2330.TWO", 0),
    ("2330.two", "2330.TPEx", 0),
    ("2330.TPEX", "2330", 0),
    ("2330", "2330", 0),
    ("2330", "2330.TWSE", 1),
    ("2330", "2330.TPEX", 1),
])
def test_observation_without_outer_symbol(root, decision, observed, expected):
    qualify(root, decision)
    code, report = observe(root, observed)
    assert "symbol" not in json.loads((root / "live_intraday.json").read_text())
    assert report["checks"]["chain:c1"]["status"] == "passed"
    assert code == expected
    if expected:
        assert report["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


@pytest.mark.parametrize("layer", ["envelope", "metadata", "observation_metadata"])
def test_live_layer_aliases_and_conflicts(root, layer):
    qualify(root, "2330.TPEX")
    for symbol, expected in (("2330.TWO", 0), ("2330.TWSE", 1)):
        live = {"observation": dict(LIVE_OBS, symbol="2330.TPEx")}
        if layer == "envelope":
            live.update(symbol=symbol)
        else:
            target = live if layer == "metadata" else live["observation"]
            target["metadata"] = {"symbol": symbol}
        edit(root / "live_intraday.json", **live)
        code, report = _run_cli(root)
        assert code == expected
        if expected:
            assert report["checks"]["live_intraday"]["reason"] == "identity_conflict"


@pytest.mark.parametrize("binding,tenant", [
    ("bind-1", "tenant-A"), ("bind-2", "tenant-A"), ("bind-1", "tenant-B"),
])
def test_bare_observation_needs_unique_market_within_tenant_and_binding(root, binding, tenant):
    qualify(root, "2330.TWSE")
    _add_native_pcb_only_chain(root, "c2", binding_id=binding, tenant_id=tenant)
    qualify(root, "2330.TPEX", "c2")
    shared = binding == "bind-1" and tenant == "tenant-A"
    for symbol, expected in [(SYMBOL, int(shared)), ("2330.TWSE", 0), ("2330.TWO", int(not shared))]:
        code, report = observe(root, symbol)
        for name in ("c1", "c2"):
            assert report["checks"][f"chain:{name}"]["status"] == "passed"
        assert code == expected


@pytest.mark.parametrize("part", [
    "pending", "settlement", "grade", "fill", "embedded", "decision_out", "raw_symbol",
    "metadata", "market_data", "lineage", "previous_day", "decision_day", "target_day",
])
def test_conflicting_exchange_breaks_chain(root, part):
    qualify(root, "2330.TWSE")
    other = "2330.TPEX"
    if part in ("pending", "settlement", "grade"):
        change(root, part, lambda r: r.update(symbol=other))
    elif part == "fill":
        change(root, "settlement", lambda r: r["fill"].update(symbol=other))
    elif part == "embedded":
        pending = json.loads((root / "chains/c1/pending.json").read_text())
        change(root, "decision", lambda r: r.update(intraday_settlement=dict(pending, symbol=other)))
    elif part == "decision_out":
        for name in ("pending", "settlement"):
            change(root, name, lambda r: r["decision_out"].update(symbol=other))
    elif part == "raw_symbol":
        change(root, "decision", lambda r: r["metadata"].update(raw_symbol=other))
    elif part == "metadata":
        change(root, "grade", lambda r: r.update(metadata={"symbol": other}))
    elif part == "market_data":
        change(root, "decision", lambda r: r["metadata"]["market_data"].update(venue="OTC"))
    elif part in ("lineage", "previous_day"):
        refs = lineage(symbol=other) if part == "lineage" else lineage()
        if part == "previous_day":
            day = "2026-11-05"
            rec = json.loads((root / RECDIR_REL / day / "2330.json").read_text())
            prior = lineage(other, day, rec["shard_sha256"])
            for key in ("content_refs", "ingest_run_ids"):
                refs[key].extend(prior[key])
        change(root, "decision", lambda r: r["metadata"].update(market_input_lineage=refs))
        for name in ("pending", "settlement"):
            change(root, name, lambda r: r["decision_out"]["metadata"].update(market_input_lineage=refs))
    else:
        day = D if part == "decision_day" else T

        def components(basis):
            with_components(basis, avail=f"{day}T08:00:00+00:00")
            for component in basis["components"]:
                component["market"] = "TPEX"

        basis_record(root, day, components)
    code, report = observe(root, "2330.TWSE")
    assert code == 1
    assert report["checks"]["chain:c1"]["status"] == "unproven"


def test_bare_decision_preserves_producer_market(root):
    change(root, "decision", lambda r: r["metadata"].update(raw_symbol="2330.TWO"))
    assert observe(root, "2330.TPEX")[0] == 0
    assert observe(root, "2330.TWSE")[0] == 1


@pytest.mark.parametrize("value", ["2330.TAIFEX", "2330.unknown", "2330.TWSE.TPEX", "2330.TPEX "])
def test_invalid_equity_cannot_borrow_native_shard(root, value):
    code, report = observe(root, value)
    assert code == 1
    assert report["checks"]["live_intraday"]["reason"] == "invalid_equity_symbol"


def test_optional_layers_cannot_select_market_for_ambiguous_observation(root):
    qualify(root, "2330.TWSE")
    _add_native_pcb_only_chain(root, "c2")
    qualify(root, "2330.TPEX", "c2")
    code, report = observe(root, SYMBOL, symbol_canonical="2330.TWSE", metadata={"symbol": "2330.TWSE"})
    assert code == 1
    assert report["checks"]["live_intraday"]["reason"] == "live_observation_not_traceable"


def test_native_only_proof_does_not_get_default_exchange(root):
    code, report = observe(root, SYMBOL)
    assert code == 0
    assert report["checks"]["chain:c1"]["market"] is None
    assert report["checks"]["live_intraday"]["market"] is None
    change(root, "decision", lambda r: r["metadata"].update(raw_symbol="2330.TW"))
    assert observe(root, "2330.TWSE")[0] == 1


def test_bare_decision_with_validated_components_binds_exchange(root):
    basis_record(root, T, with_components)
    code, report = observe(root, "2330.TWSE", metadata={"exchange": "TSE"})
    assert code == 0
    assert report["checks"]["chain:c1"]["market"] == "TWSE"
    assert observe(root, "2330.TPEX")[0] == 1


@pytest.mark.parametrize("day", [D, T])
def test_sidecar_cannot_relabel_bare_store_key(root, day):
    qualify(root, "2330.TWSE")
    edit(root / RECDIR_REL / day / "2330.json", symbol="2330.TPEX")
    code, report = observe(root, "2330.TWSE")
    assert code == 1
    assert report["checks"]["chain:c1"]["reason"] == "record_identity_mismatch"


def test_missing_inner_symbol_cannot_be_replaced_by_envelope(root):
    qualify(root, "2330.TWSE")
    code, report = observe(root, None, metadata={"symbol": "2330.TWSE"})
    assert code == 1
    assert "live_intraday.json:observation.symbol" in report["missing"]
