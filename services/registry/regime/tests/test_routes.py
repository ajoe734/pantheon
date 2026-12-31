"""HTTP proof: evaluate and read against real stored rows, with the registry's own authentication."""
from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

# Shares fixtures with test_evaluator, which needs the fitted-model stack; skip where absent.
for _m in ("numpy", "pandas", "scipy", "statsmodels"):
    pytest.importorskip(_m)

from fastapi.testclient import TestClient

from services.governance.test_approval_authority import advance_registry_http
from services.registry import main as registry_service
from services.registry import service as registry_auth
from services.registry.regime import routes
from services.registry.regime.store import WRITE_METHODS, get_regime_store
from services.registry.regime.tests import test_evaluator as S
from services.registry.storage import reset_store
from services.runtime_auth_inbound import encode_jwt_hs256

SECRET = "regime-routes-test-secret"
PKG = Path(registry_auth.__file__).resolve().parent
_REAL_LOADER = routes._observations_loader


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("PANTHEON_REGISTRY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_ISSUER", "")
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_AUDIENCE", "")
    reset_store()
    yield
    reset_store()


def _jwt(tenant="tenant-a", roles=("operator",), sub="op-1"):
    return {"Authorization": "Bearer " + encode_jwt_hs256(
        {"sub": sub, "tenant": tenant, "roles": list(roles), "exp": time.time() + 3600}, secret=SECRET)}


@pytest.fixture
def client():
    return TestClient(registry_service.app)


def _register_models(client, headers, state="approved"):
    for entry in S.model_entries("draft"):
        meta = entry["metadata"]
        created = client.post("/api/registry/entries", headers=headers, json={
            "artifact_type": "model_artifact", "strategy_id": f"regime-tw-{meta['axis']}-{meta['horizon']}", "version": "1.0.0",
            "storage_ref": {"backend": "inline", "path": "inline:m"}, "checksum": "sha256:" + "a" * 64,
            "lineage": {"source_run_ids": ["run-1"]}, "metadata": meta})
        assert created.status_code == 200, created.text
        rid = created.json()["entry"]["registry_id"]
        for target, expected in (("candidate", "draft"), ("approved", "candidate")):
            if state == "candidate" and target == "approved":
                break
            # Governance approval transport double: the existing registry-test pattern (the real
            # decision reader needs a Governance service, which is not part of this task).
            r = advance_registry_http(client, f"/api/registry/entries/{rid}/advance", headers=headers, json={
                "target_state": target, "expected_artifact_state": expected, "command_key": f"{rid}-{target}"})
            assert r.status_code == 200, r.text


def _register_spec(client, headers, strategy_id, **meta):
    spec = {"spec_version": "1.0", "strategy_id": strategy_id, "title": "Regime route probe",
            "hypothesis": "Deterministic probe hypothesis for regime route tests.", "objective": "Probe.",
            "market_scope": {"symbols": ["TEST"], "frequency": "1d"}, "data_dependencies": [{"ref": "fx", "kind": "note"}],
            "execution_profile": {"signal_schema_version": "1.0", "quantity_type": "SHARES"},
            "evaluation_plan": {"metrics": ["sharpe"]}, "governance": {"approval_required": True},
            "provenance": {"source_kind": "manual", "created_at": "2026-01-01T00:00:00Z"}}
    if meta:
        spec["metadata"] = meta
    r = client.post("/api/registry/strategy-specs", headers=headers, json={
        "strategy_id": strategy_id, "version": "1.0.0", "lineage": {"source_run_ids": ["run-1"]}, "strategy_spec": spec})
    assert r.status_code == 200, r.text


@pytest.fixture
def seeded(client, monkeypatch):
    monkeypatch.setattr(routes, "_observations_loader", lambda: (lambda: S.observations()))
    a, b = _jwt("tenant-a"), _jwt("tenant-b", sub="op-2")
    _register_models(client, a)
    _register_spec(client, a, "strat-a", regime={"primary_axis": "volatility", "horizon": "short"})
    _register_spec(client, b, "strat-b")
    return a, b, S.sessions()[-1]


def test_evaluate_then_read_real_rows(client, seeded):
    a, b, session = seeded
    r = client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    assert r.status_code == 200, r.text
    body = r.json()["sets"][0]
    assert body["model_status"] == "approved" and body["computed"] is True and len(body["new_regime_ids"]) == 1
    # Stored rows are what GET serves.
    rows = get_regime_store().list_regimes(served_only=False)
    assert [x["record"]["state"] for x in rows] == ["active"]
    got = client.get("/api/registry/regime/states", headers=a, params={"strategy_id": "strat-a"}).json()["regime_states"]
    assert got == [rows[0]["record"]] and got[0]["feature_snapshot"]["profile"]["primary_axis"] == "volatility"
    active = client.get("/api/registry/regime/strategies/strat-a/active", headers=a)
    assert active.status_code == 200 and active.json()["regime_id"] == got[0]["regime_id"]
    ms = client.get(f"/api/registry/regime/market-state/TW/{session}", headers=a).json()["market_states"]
    assert ms[0]["axes"]["volatility"]["short"]["available"]


def test_second_evaluate_returns_stored_result_and_gets_never_write(client, seeded, monkeypatch):
    a, _, session = seeded
    client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    store = get_regime_store()
    before = (store.list_regimes(served_only=False), store.list_market_states("TW", served_only=False))
    again = client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    assert again.status_code == 200 and again.json()["sets"][0]["computed"] is False
    for path in ("/api/registry/regime/states", f"/api/registry/regime/market-state/TW/{session}",
                 "/api/registry/regime/strategies/strat-a/active"):
        assert client.get(path, headers=a).status_code == 200
    after = (store.list_regimes(served_only=False), store.list_market_states("TW", served_only=False))
    assert after == before


def test_get_before_evaluate_serves_nothing_and_does_not_compute(client, seeded):
    a, _, session = seeded
    assert client.get(f"/api/registry/regime/market-state/TW/{session}", headers=a).status_code == 404
    assert client.get("/api/registry/regime/strategies/strat-a/active", headers=a).status_code == 404
    assert client.get("/api/registry/regime/states", headers=a).json() == {"regime_states": []}
    assert get_regime_store().list_regimes(served_only=False) == []


def test_tenant_scoping_of_strategy_records(client, seeded):
    a, b, session = seeded
    client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    client.post("/api/registry/regime/evaluate", headers=b, json={"session": session})
    mine = [r["strategy_id"] for r in client.get("/api/registry/regime/states", headers=a).json()["regime_states"]]
    theirs = [r["strategy_id"] for r in client.get("/api/registry/regime/states", headers=b).json()["regime_states"]]
    assert mine == ["strat-a"] and theirs == ["strat-b"]
    assert client.get("/api/registry/regime/strategies/strat-b/active", headers=a).status_code == 404
    assert client.get("/api/registry/regime/states", headers={**a, "X-Tenant-Id": "tenant-b"}).status_code == 403


def test_candidate_models_store_proposed_and_serve_nothing(client, monkeypatch):
    monkeypatch.setattr(routes, "_observations_loader", lambda: (lambda: S.observations()))
    a = _jwt()
    _register_models(client, a, state="candidate")
    _register_spec(client, a, "strat-a")
    session = S.sessions()[-1]
    r = client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    assert r.status_code == 200 and r.json()["sets"][0]["model_status"] == "candidate"
    assert [x["record"]["state"] for x in get_regime_store().list_regimes(served_only=False)] == ["proposed"]
    assert client.get("/api/registry/regime/states", headers=a).json() == {"regime_states": []}
    assert client.get(f"/api/registry/regime/market-state/TW/{session}", headers=a).status_code == 404


def test_refusals_store_nothing(client, seeded, monkeypatch):
    a, _, session = seeded
    assert client.post("/api/registry/regime/evaluate", headers=a, json={"session": "not-a-date"}).status_code == 422
    assert client.post("/api/registry/regime/evaluate", headers=a, json={"session": session, "market": "US"}).status_code == 422
    empty = [o for o in S.observations() if o["dataset"] != "tw_index_daily"]
    monkeypatch.setattr(routes, "_observations_loader", lambda: (lambda: empty))
    r = client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "session_data_incomplete"
    assert get_regime_store().list_regimes(served_only=False) == []


def test_authentication_is_the_registrys_own(client, seeded):
    _, _, session = seeded
    assert client.post("/api/registry/regime/evaluate", json={"session": session}).status_code == 401
    assert client.get("/api/registry/regime/states").status_code == 401
    reader = _jwt(roles=("registry-reader",))
    assert client.post("/api/registry/regime/evaluate", headers=reader, json={"session": session}).status_code == 403
    assert client.get("/api/registry/regime/states", headers=reader).status_code == 200


def test_only_the_evaluator_route_mutates_regime_tables():
    """No other route writes the two tables: one regime POST, no other mutating regime verb, and no
    caller of the store's write methods outside the evaluator module."""
    paths = registry_service.app.openapi()["paths"]
    mutating = {(m.upper(), p) for p, ops in paths.items() if "regime" in p for m in ops if m.lower() != "get"}
    assert mutating == {("POST", "/api/registry/regime/evaluate")}
    assert {p for p in paths if "regime" in p} == {
        "/api/registry/regime/evaluate", "/api/registry/regime/market-state/{market}/{session}",
        "/api/registry/regime/states", "/api/registry/regime/strategies/{strategy_id}/active"}
    callers = []
    for path in PKG.rglob("*.py"):
        if "tests" in path.parts or path.name in ("evaluator.py", "store.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in WRITE_METHODS:
                callers.append(f"{path.name}:{node.attr}")
    assert callers == []
    # The evaluator module is the one caller of the write methods.
    ev = ast.parse((PKG / "regime" / "evaluator.py").read_text(encoding="utf-8"))
    assert {n.attr for n in ast.walk(ev) if isinstance(n, ast.Attribute) and n.attr in WRITE_METHODS} == set(WRITE_METHODS)
    # Nothing outside the store touches the table owners directly.
    for path in PKG.rglob("*.py"):
        if path.name == "store.py" or "tests" in path.parts:
            continue
        assert "registry.market_state" not in path.read_text(encoding="utf-8") or path.name == "evaluator.py"


def test_regime_evaluator_role_is_accepted_on_evaluate_only(client, seeded):
    _, _, session = seeded
    evaluator = _jwt(roles=("registry-reader", "regime-evaluator"), sub="persona-eval")
    r = client.post("/api/registry/regime/evaluate", headers=evaluator, json={"session": session})
    assert r.status_code == 200, r.text
    # Idempotent per session+market: a second evaluate stores no new record.
    n = len(get_regime_store().list_regimes(served_only=False))
    assert client.post("/api/registry/regime/evaluate", headers=evaluator, json={"session": session}).status_code == 200
    assert len(get_regime_store().list_regimes(served_only=False)) == n
    # Refused on every other registry mutation route (role is in no write allowlist).
    only = _jwt(roles=("regime-evaluator",))
    assert "regime-evaluator" not in registry_auth._REGISTRY_WRITE_ROLES
    assert "regime-evaluator" not in registry_auth._REGISTRY_READ_ROLES
    for path, method in sorted({(p, m.upper()) for p, ops in registry_service.app.openapi()["paths"].items()
                                for m in ops if m.lower() in ("post", "put", "patch", "delete")}):
        if path == "/api/registry/regime/evaluate":
            continue
        resp = client.request(method, path.replace("{", "x").replace("}", ""), headers=evaluator, json={})
        assert resp.status_code in (401, 403, 404, 405, 422), (method, path, resp.status_code)
        assert resp.status_code != 200, (method, path)
    assert client.get("/api/registry/regime/states", headers=only).status_code == 403


# -- hosted inputs and memory (REGIME-EVALUATE-HOSTED-INPUTS-AND-MEMORY-20261119) ------------------------

HOSTED_ENTRY_COUNT = 7200  # registry.entries had 7162 rows on 2026-11-19
EVALUATE_PEAK_BOUND_BYTES = 24 * 1024 * 1024  # tracemalloc peak of one evaluate call at hosted entry count


def _inflate_registry(client, headers, count):
    """Add ``count`` unrelated registry entries (allocation-policy type, padded metadata) to the store."""
    from services.registry import service as svc
    from services.registry.models import ArtifactType, RegistryEntry

    store = svc.get_registry_service().store
    template = next(iter(store.list_all_entries())).to_dict()
    for i in range(count):
        raw = dict(template, registry_id=f"filler-{i}", strategy_id=f"filler-{i}",
                   artifact_type=ArtifactType.ALLOCATION_POLICY.value,
                   metadata={"pad": "x" * 2000, "n": i, "regime_classifier": False})
        entry = RegistryEntry.from_dict(raw)
        store._entries[entry.registry_id] = entry
        store._strategy_index.setdefault(entry.strategy_id, []).append(entry.registry_id)


def test_evaluate_never_materializes_every_registry_entry(client, seeded, monkeypatch):
    import tracemalloc

    a, _, session = seeded
    _inflate_registry(client, a, HOSTED_ENTRY_COUNT)
    from services.registry import service as svc

    def forbidden(self):
        raise AssertionError("evaluate must not call list_all_entries")

    monkeypatch.setattr(type(svc.get_registry_service()), "list_all_entries", forbidden)
    tracemalloc.start()
    try:
        r = client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert r.status_code == 200, r.text
    assert peak < EVALUATE_PEAK_BOUND_BYTES, f"peak {peak} bytes"


def test_missing_inputs_refuse_before_any_registry_read(client, seeded, monkeypatch, tmp_path):
    a, _, session = seeded
    from services.registry import service as svc

    root = tmp_path / "market_data_store"
    (root / "normalized" / "tw_index_daily").mkdir(parents=True)
    monkeypatch.setenv(routes.STORE_ROOT_ENV, str(root))
    monkeypatch.setattr(routes, "_observations_loader", _REAL_LOADER)  # the real store reader, not the seeded double

    def forbidden(*_a, **_k):
        raise AssertionError("registry entries read before inputs were checked")

    cls = type(svc.get_registry_service())
    for name in ("list_all_entries", "list_by_strategy"):
        monkeypatch.setattr(cls, name, forbidden)
    monkeypatch.setattr(cls.__mro__[0], "_to_view", forbidden)  # any entry view built means entries were read
    r = client.post("/api/registry/regime/evaluate", headers=a, json={"session": session})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "session_data_incomplete"
    expected = [d for d in routes_inputs() if d != "tw_index_daily"]
    assert detail["detail"] == "missing_datasets:" + ",".join(expected)


def routes_inputs():
    from services.research.regime.features import REGIME_INPUT_DATASETS

    return list(REGIME_INPUT_DATASETS)


def test_default_root_is_the_market_data_store_and_matches_compose_and_contract():
    import re

    repo = PKG.parents[1]
    assert routes.DEFAULT_STORE_ROOT == "/data/source-ingest/market_data_store"
    compose = (repo / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.search(r"REGISTRY_REGIME_STORE_ROOT: \$\{REGISTRY_REGIME_STORE_ROOT:-/data/source-ingest/market_data_store\}", compose)
    assert "/data/source-ingest/market_data_store" in (PKG / "contract.md").read_text(encoding="utf-8")


def _physical_dir(root, physical):
    return root / ("keyed" if physical == "tw_market_breadth_daily" else "normalized") / physical


def test_reader_follows_source_ingest_run_file_and_keyed_trees(tmp_path, monkeypatch):
    from services.research.regime.features import REGIME_INPUT_DATASETS, missing_input_datasets
    from services.source_ingestion.daily_bars_store import KEYED_DATASETS
    from services.source_ingestion.feature_catalogue import normalized_dataset_for

    root = tmp_path / "market_data_store"
    assert missing_input_datasets(root) == list(REGIME_INPUT_DATASETS)
    for d in REGIME_INPUT_DATASETS:
        _physical_dir(root, normalized_dataset_for(d)).mkdir(parents=True, exist_ok=True)
    assert missing_input_datasets(root) == []
    # Remove the one keyed directory already present before checking every absence.
    (root / "keyed" / "tw_market_breadth_daily").rmdir()
    monkeypatch.setenv("PANTHEON_KEYED_DATASET_READER", "keyed")
    keyed = [d for d in REGIME_INPUT_DATASETS if normalized_dataset_for(d) in KEYED_DATASETS]
    assert keyed and set(missing_input_datasets(root)) == set(keyed)
    for d in keyed:
        (root / "keyed" / normalized_dataset_for(d)).mkdir(parents=True, exist_ok=True)
    assert missing_input_datasets(root) == []


def test_evaluate_succeeds_over_hosted_physical_store_and_409s_on_absent_dir(client, seeded, monkeypatch, tmp_path):
    import json
    import shutil
    import tracemalloc
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.connectors.collector_bundle import macro_feature_rows
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    a, _, _ = seeded
    root = tmp_path / "market_data_store"
    for physical in ("tw_index_daily", "tw_market_breadth_daily", "tw_institutional_flow",
                     "tw_margin_short_balance", "taifex_futures_chip", "taifex_options_chip", "tw_macro_series"):
        _physical_dir(root, physical).mkdir(parents=True, exist_ok=True)

    # Poison flow and margin files: evaluate must never open them.
    for physical in ("tw_institutional_flow", "tw_margin_short_balance"):
        p = root / "normalized" / physical / "date=2026-12-23" / "poison.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{invalid json", encoding="utf-8")

    # Write real-shape hosted index observations from seeded fixture.
    hosted_obs = S.hosted_observations("2026-12-23")
    index_by_day: dict[str, list[dict]] = {}
    for o in hosted_obs:
        if o["dataset"] != "tw_index_daily":
            continue
        day = o["event_time"][:10]
        index_by_day.setdefault(day, []).append({
            "source_id": "tw-twse-mi-index",
            "connector_id": "c-idx",
            "dataset": "tw_index_daily",
            "metadata": {
                "dataset": "tw_index_daily",
                "available_time": o["available_time"],
                "ingest_time": o["ingest_time"],
                "normalized_row": {
                    "dataset": "tw_index_daily", "date": day, "series_id": o["entity"],
                    "close": o["value"], "available_time": o["available_time"], "ingest_time": o["ingest_time"],
                },
            },
        })
    for day, recs in index_by_day.items():
        p = root / "normalized" / "tw_index_daily" / f"date={day}" / "run-1.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")

    # Write real NDC macro series (plus CBC noise that must be filtered out).
    macro_src = [
        SourceRecord(
            source_id="collector-tw-macro-ndc", connector_id="c-ndc", source_type="macro", title="ndc",
            content_ref="r1", trace_id="t1",
            metadata={"series_id": "NDC:6099:MONITORING_SCORE", "period_end": "2026-08", "value": 33,
                      "metrics": {"leading_index": 100.5, "coincident_index": 99.0},
                      "available_time": "2026-09-28T08:00:00Z", "ingest_time": "2026-09-28T08:00:00Z"}),
        SourceRecord(
            source_id="collector-tw-macro-ndc", connector_id="c-ndc", source_type="macro", title="ndc",
            content_ref="r2", trace_id="t2",
            metadata={"series_id": "NDC:6099:MONITORING_SCORE", "period_end": "2026-09", "value": 35,
                      "metrics": {"leading_index": 101.2, "coincident_index": 99.8},
                      "available_time": "2026-10-29T08:00:00Z", "ingest_time": "2026-10-29T08:00:00Z"}),
        SourceRecord(
            source_id="collector-tw-macro-cbc", connector_id="c-cbc", source_type="macro", title="cbc",
            content_ref="r3", trace_id="t3",
            metadata={"series_id": "CBC:BP01D01:01", "period_end": "2026-09-30", "value": 31.8,
                      "available_time": "2026-10-01T08:00:00Z", "ingest_time": "2026-10-01T08:00:00Z"}),
    ]
    macro_rows, rejected = macro_feature_rows(macro_src)
    assert not rejected
    mp = root / "normalized" / "tw_macro_series" / "date=2026-10-29" / "run-1.jsonl"
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text("\n".join(json.dumps({
        "source_id": "c-macro", "connector_id": "c-macro", "dataset": "tw_macro_series",
        "metadata": {"dataset": "tw_macro_series", "available_time": r["available_time"],
                     "ingest_time": r["ingest_time"], "normalized_row": r},
    }) for r in macro_rows) + "\n", encoding="utf-8")

    # Write duplicated TAIFEX put/call rows for one session (newer wins).
    opt_old = TaifexDerivativesChipAdapter().normalized_rows_from_payload([{
        "Date": "20261222", "ContractCode": "TXO", "CallVolume": "10", "PutVolume": "9",
        "PutCallVolumeRatio%": "90.00", "CallOI": "10", "PutOI": "5", "PutCallOIRatio%": "50.00",
        "available_time": "2026-12-22T16:30:00Z", "ingest_time": "2026-12-22T16:30:00Z",
    }], dataset="taifex_options_chip", contracts=["TXO"])[0]
    opt_new = TaifexDerivativesChipAdapter().normalized_rows_from_payload([{
        "Date": "20261222", "ContractCode": "TXO", "CallVolume": "10", "PutVolume": "10",
        "PutCallVolumeRatio%": "98.66", "CallOI": "10", "PutOI": "6", "PutCallOIRatio%": "57.75",
        "available_time": "2026-12-22T17:00:00Z", "ingest_time": "2026-12-22T17:00:00Z",
    }], dataset="taifex_options_chip", contracts=["TXO"])[0]
    for idx, row in enumerate((opt_old, opt_new), start=1):
        op = root / "normalized" / "taifex_options_chip" / "date=2026-12-22" / f"run-{idx}.jsonl"
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps({
            "source_id": "taifex", "connector_id": "c-taifex", "dataset": "taifex_options_chip",
            "metadata": {"dataset": "taifex_options_chip", "available_time": row["available_time"],
                         "ingest_time": row["ingest_time"], "normalized_row": row},
        }) + "\n", encoding="utf-8")

    monkeypatch.setenv(routes.STORE_ROOT_ENV, str(root))
    monkeypatch.setattr(routes, "_observations_loader", _REAL_LOADER)
    monkeypatch.setattr(routes, "utc_now_iso", lambda: "2026-12-24T10:02:00Z")

    tracemalloc.start()
    try:
        resp = client.post("/api/registry/regime/evaluate", headers=a,
                           json={"session": "2026-12-24", "latest_complete_session": True})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert resp.status_code == 200, resp.text
    assert peak < 200 * 1024 * 1024, f"peak {peak} bytes"
    body = resp.json()
    assert body["evaluated_session"] == "2026-12-23"
    ms = client.get("/api/registry/regime/market-state/TW/2026-12-23", headers=a).json()["market_states"][0]
    assert ms["axes"]["volatility"]["short"]["available"] is True
    assert ms["axes"]["macro"]["available"] is True
    assert ms["axes"]["macro"]["as_of_session"] == "2026-09"
    assert ms["axes"]["macro"]["state"] == "expansion"
    assert ms["axes"]["risk_appetite"]["short"]["available"] is False

    # Removing a real physical directory refuses 409 listing only that absent catalogue dataset.
    shutil.rmtree(root / "normalized" / "tw_macro_series")
    refused = client.post("/api/registry/regime/evaluate", headers=a,
                          json={"session": "2026-12-24", "latest_complete_session": True})
    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "code": "session_data_incomplete",
        "detail": "missing_datasets:tw_macro_ndc",
    }


def test_latest_complete_session_taifex_dedup_uses_evaluated_session_cutoff(monkeypatch, tmp_path):
    """With latest_complete_session=True, non-index datasets use min(now, evaluated end-of-day)."""
    import json
    from services.research.regime.features import TAIEX_ENTITY, read_series
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    root = tmp_path / "market_data_store"
    for physical in ("tw_index_daily", "tw_market_breadth_daily", "tw_institutional_flow",
                     "tw_margin_short_balance", "taifex_futures_chip", "taifex_options_chip", "tw_macro_series"):
        _physical_dir(root, physical).mkdir(parents=True, exist_ok=True)

    idx_path = root / "normalized" / "tw_index_daily" / "date=2026-12-23" / "run-1.jsonl"
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(json.dumps({
        "source_id": "tw-twse-mi-index", "connector_id": "c-idx", "dataset": "tw_index_daily",
        "metadata": {
            "dataset": "tw_index_daily",
            "available_time": "2026-12-23T12:20:00Z",
            "ingest_time": "2026-12-23T12:20:00Z",
            "normalized_row": {
                "dataset": "tw_index_daily", "date": "2026-12-23", "series_id": TAIEX_ENTITY,
                "close": 23000.0,
                "available_time": "2026-12-23T12:20:00Z",
                "ingest_time": "2026-12-23T12:20:00Z",
            },
        },
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    def _opt_row(ts: str, vol_ratio: str, oi_ratio: str) -> dict:
        return TaifexDerivativesChipAdapter().normalized_rows_from_payload([{
            "Date": "20261223", "ContractCode": "TXO", "CallVolume": "10", "PutVolume": "9",
            "PutCallVolumeRatio%": vol_ratio, "CallOI": "10", "PutOI": "5", "PutCallOIRatio%": oi_ratio,
            "available_time": ts, "ingest_time": ts,
        }], dataset="taifex_options_chip", contracts=["TXO"])[0]

    for fname, row in (
        ("run-1.jsonl", _opt_row("2026-12-23T16:30:00Z", "90.00", "50.00")),
        ("run-2.jsonl", _opt_row("2026-12-24T08:00:00Z", "98.66", "57.75")),
    ):
        op = root / "normalized" / "taifex_options_chip" / "date=2026-12-23" / fname
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps({
            "source_id": "taifex", "connector_id": "c-taifex", "dataset": "taifex_options_chip",
            "metadata": {"dataset": "taifex_options_chip", "available_time": row["available_time"],
                         "ingest_time": row["ingest_time"], "normalized_row": row},
        }) + "\n", encoding="utf-8")

    monkeypatch.setenv(routes.STORE_ROOT_ENV, str(root))
    monkeypatch.setattr(routes, "_observations_loader", _REAL_LOADER)

    # Next-day request evaluating 2026-12-23 must keep Copy 1 (50.0), not let Copy 2 replace/hide it.
    obs, evaluated = routes._preflight_observations(
        routes.EvaluateRequest(session="2026-12-24", latest_complete_session=True),
        now="2026-12-24T10:02:00Z",
    )
    assert evaluated == "2026-12-23"
    pc = read_series(obs, "taifex_market_put_call", "open_interest_ratio", decision_time="2026-12-23", entity="TW")
    assert len(pc) == 1 and float(pc.iloc[-1]) == 50.0

    # Same-day cutoff: Copy 3 at 20:00Z must be excluded when now=17:00Z (min(now, end_of_day) == now).
    copy3 = _opt_row("2026-12-23T20:00:00Z", "105.00", "65.00")
    op3 = root / "normalized" / "taifex_options_chip" / "date=2026-12-23" / "run-3.jsonl"
    op3.write_text(json.dumps({
        "source_id": "taifex", "connector_id": "c-taifex", "dataset": "taifex_options_chip",
        "metadata": {"dataset": "taifex_options_chip", "available_time": copy3["available_time"],
                     "ingest_time": copy3["ingest_time"], "normalized_row": copy3},
    }) + "\n", encoding="utf-8")

    obs_same, eval_same = routes._preflight_observations(
        routes.EvaluateRequest(session="2026-12-23", latest_complete_session=True),
        now="2026-12-23T17:00:00Z",
    )
    assert eval_same == "2026-12-23"
    pc_same = read_series(
        obs_same, "taifex_market_put_call", "open_interest_ratio", decision_time="2026-12-23", entity="TW"
    )
    assert len(pc_same) == 1 and float(pc_same.iloc[-1]) == 50.0


@pytest.mark.parametrize("use_latest", [False, True])
def test_verify_inputs_detects_late_revisions_after_session_day(client, seeded, monkeypatch, tmp_path, use_latest):
    """verify_inputs=true must invalidate and store revision N+1 when non-TAIFEX or TAIFEX inputs
    for the evaluated session are revised after the session day, on both latest_complete_session paths."""
    import json
    from services.research.regime.features import TAIEX_ENTITY, read_series
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.connectors.collector_bundle import macro_feature_rows
    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter

    a, _, _ = seeded
    now = "2026-12-24T10:00:00Z"
    req_session = "2026-12-24" if use_latest else "2026-12-23"
    root = tmp_path / "market_data_store"
    for physical in ("tw_index_daily", "tw_market_breadth_daily", "tw_institutional_flow",
                     "tw_margin_short_balance", "taifex_futures_chip", "taifex_options_chip", "tw_macro_series"):
        _physical_dir(root, physical).mkdir(parents=True, exist_ok=True)

    def _write_rec(rel_path: str, dataset: str, rows: list[dict]) -> None:
        if dataset == "tw_market_breadth_daily":
            from services.source_ingestion.daily_bars_store import keyed_dataset_store

            keyed_dataset_store(root, dataset).write_records([
                {"source_id": "test", "connector_id": "c-test", "dataset": dataset,
                 "metadata": {"normalized_row": dict(r, market="TW")}} for r in rows
            ])
            return
        p = root / "normalized" / dataset / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps({
            "source_id": "test", "connector_id": "c-test", "dataset": dataset,
            "metadata": {
                "dataset": dataset,
                "available_time": r["available_time"],
                "ingest_time": r["ingest_time"],
                "normalized_row": r,
            },
        }, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    def _fut_rows(ts: str, net_offset: int) -> list[dict]:
        payload = []
        for c_idx, contract in enumerate(("TX", "MTX")):
            for p_idx, part in enumerate(("外資及陸資", "投信", "自營商")):
                net = (c_idx + 1) * 1000 + (p_idx + 1) * 100 + net_offset
                payload.append({
                    "Date": "20261223", "ContractCode": contract, "Identity": part,
                    "TradingVolume(Long)": "10", "TradingVolume(Short)": "5", "TradingVolume(Net)": "5",
                    "OpenInterest(Long)": str(max(net, 0) + 1000),
                    "OpenInterest(Short)": str(max(-net, 0) + 1000),
                    "OpenInterest(Net)": str(net),
                    "available_time": ts, "ingest_time": ts,
                })
        return list(TaifexDerivativesChipAdapter().normalized_rows_from_payload(
            payload, dataset="taifex_futures_chip", contracts=["TX", "MTX"],
        ))

    def _opt_row(ts: str, vol_ratio: str, oi_ratio: str) -> dict:
        return TaifexDerivativesChipAdapter().normalized_rows_from_payload([{
            "Date": "20261223", "ContractCode": "TXO", "CallVolume": "10", "PutVolume": "9",
            "PutCallVolumeRatio%": vol_ratio, "CallOI": "10", "PutOI": "5", "PutCallOIRatio%": oi_ratio,
            "available_time": ts, "ingest_time": ts,
        }], dataset="taifex_options_chip", contracts=["TXO"])[0]

    def _breadth_row(ts: str, adv: float) -> dict:
        return {
            "dataset": "tw_market_breadth_daily", "date": "2026-12-23",
            "whole_market_advancers": adv, "whole_market_decliners": 400.0,
            "available_time": ts, "ingest_time": ts,
        }

    def _idx_row(ts: str, close: float) -> dict:
        return {
            "dataset": "tw_index_daily", "date": "2026-12-23", "series_id": TAIEX_ENTITY,
            "close": close, "available_time": ts, "ingest_time": ts,
        }

    # Initial store through 2026-12-23.
    hosted_obs = S.hosted_observations("2026-12-23")
    index_by_day: dict[str, list[dict]] = {}
    orig_close_23 = 0.0
    for o in hosted_obs:
        if o["dataset"] != "tw_index_daily":
            continue
        day = o["event_time"][:10]
        if day == "2026-12-23":
            orig_close_23 = float(o["value"])
        index_by_day.setdefault(day, []).append({
            "dataset": "tw_index_daily", "date": day, "series_id": o["entity"],
            "close": o["value"], "available_time": o["available_time"], "ingest_time": o["ingest_time"],
        })
    for day, recs in index_by_day.items():
        _write_rec(f"date={day}/run-1.jsonl", "tw_index_daily", recs)

    macro_rows, rejected = macro_feature_rows([
        SourceRecord(
            source_id="collector-tw-macro-ndc", connector_id="c-ndc", source_type="macro", title="ndc",
            content_ref="r1", trace_id="t1",
            metadata={"series_id": "NDC:6099:MONITORING_SCORE", "period_end": "2026-08", "value": 33,
                      "metrics": {"leading_index": 100.5, "coincident_index": 99.0},
                      "available_time": "2026-09-28T08:00:00Z", "ingest_time": "2026-09-28T08:00:00Z"}),
        SourceRecord(
            source_id="collector-tw-macro-ndc", connector_id="c-ndc", source_type="macro", title="ndc",
            content_ref="r2", trace_id="t2",
            metadata={"series_id": "NDC:6099:MONITORING_SCORE", "period_end": "2026-09", "value": 35,
                      "metrics": {"leading_index": 101.2, "coincident_index": 99.8},
                      "available_time": "2026-10-29T08:00:00Z", "ingest_time": "2026-10-29T08:00:00Z"}),
    ])
    assert not rejected
    _write_rec("date=2026-10-29/run-1.jsonl", "tw_macro_series", list(macro_rows))
    _write_rec("date=2026-12-23/run-1.jsonl", "tw_market_breadth_daily", [_breadth_row("2026-12-23T12:20:00Z", 500.0)])
    _write_rec("date=2026-12-23/run-1.jsonl", "taifex_options_chip", [_opt_row("2026-12-23T16:30:00Z", "90.00", "50.00")])
    _write_rec("date=2026-12-23/run-1.jsonl", "taifex_futures_chip", _fut_rows("2026-12-23T16:30:00Z", 0))

    monkeypatch.setenv(routes.STORE_ROOT_ENV, str(root))
    monkeypatch.setattr(routes, "_observations_loader", _REAL_LOADER)
    monkeypatch.setattr(routes, "utc_now_iso", lambda: now)

    def _eval(verify: bool = True):
        r = client.post(
            "/api/registry/regime/evaluate",
            headers=a,
            json={"session": req_session, "latest_complete_session": use_latest, "verify_inputs": verify},
        )
        assert r.status_code == 200, r.text
        ms = client.get("/api/registry/regime/market-state/TW/2026-12-23", headers=a).json()["market_states"][-1]
        assert ms["state"] == "current" and ms["revision"] == r.json()["sets"][0]["revision"]
        return r.json()["sets"][0], ms

    # 1. Initial evaluation -> revision 1.
    s1, ms1 = _eval(verify=False)
    assert s1["revision"] == 1 and s1["computed"] is True
    d1 = ms1["input_digest"]
    vol1 = ms1["axes"]["volatility"]["short"]["feature_values"]
    base_obs, _ = routes._preflight_observations(
        routes.EvaluateRequest(session=req_session, latest_complete_session=use_latest), now=now
    )

    # 2. Unchanged TAIFEX re-fetch after session day -> stays revision 1.
    _write_rec("date=2026-12-24/run-1b.jsonl", "taifex_options_chip", [_opt_row("2026-12-24T07:00:00Z", "90.00", "50.00")])
    _write_rec("date=2026-12-24/run-1b.jsonl", "taifex_futures_chip", _fut_rows("2026-12-24T07:00:00Z", 0))
    s1b, ms1b = _eval()
    assert s1b["revision"] == 1 and s1b["computed"] is False and s1b["invalidated"] == []
    assert ms1b["input_digest"] == d1

    # 3. Late breadth revision -> revision 2.
    _write_rec("date=2026-12-24/run-2.jsonl", "tw_market_breadth_daily", [_breadth_row("2026-12-24T08:00:00Z", 550.0)])
    s2, ms2 = _eval()
    assert s2["revision"] == 2 and s2["computed"] is True and s2["invalidated"]
    assert ms2["input_digest"] != d1

    # 4. Late TAIEX close revision -> revision 3, volatility feature_values still use 12-23 EOD close.
    _write_rec("date=2026-12-24/run-2.jsonl", "tw_index_daily", [_idx_row("2026-12-24T09:00:00Z", orig_close_23 * 1.05)])
    s3, ms3 = _eval()
    assert s3["revision"] == 3 and s3["computed"] is True and s3["invalidated"]
    assert ms3["input_digest"] != ms2["input_digest"]
    assert ms3["axes"]["volatility"]["short"]["feature_values"] == vol1

    # 5. Late TAIFEX put/call revision -> revision 4; session EOD kept for builders, new copy visible to digest.
    _write_rec("date=2026-12-24/run-2.jsonl", "taifex_options_chip", [_opt_row("2026-12-24T09:30:00Z", "98.66", "57.75")])
    s4, ms4 = _eval()
    assert s4["revision"] == 4 and s4["computed"] is True and s4["invalidated"]
    assert ms4["input_digest"] != ms3["input_digest"]
    obs4, _ = routes._preflight_observations(
        routes.EvaluateRequest(session=req_session, latest_complete_session=use_latest), now=now
    )
    pc_eod = read_series(obs4, "taifex_market_put_call", "open_interest_ratio", decision_time="2026-12-23", entity="TW")
    assert len(pc_eod) == 1 and float(pc_eod.iloc[-1]) == 50.0
    assert S.E.input_digest(obs4, "2026-12-23", now) == ms4["input_digest"]
    assert S.E.input_digest(obs4, "2026-12-23", now) != S.E.input_digest(base_obs, "2026-12-23", now)

    # 6. Late TAIFEX futures positions revision -> revision 5.
    _write_rec("date=2026-12-24/run-2.jsonl", "taifex_futures_chip", _fut_rows("2026-12-24T09:45:00Z", 50))
    s5, ms5 = _eval()
    assert s5["revision"] == 5 and s5["computed"] is True and s5["invalidated"]
    assert ms5["input_digest"] != ms4["input_digest"]

    # 7. Post-now revisions for breadth and TAIFEX put/call -> ignored, stays revision 5.
    _write_rec("date=2026-12-24/run-3.jsonl", "tw_market_breadth_daily", [_breadth_row("2026-12-24T15:00:00Z", 600.0)])
    _write_rec("date=2026-12-24/run-3.jsonl", "taifex_options_chip", [_opt_row("2026-12-24T15:00:00Z", "105.00", "65.00")])
    s5b, ms5b = _eval()
    assert s5b["revision"] == 5 and s5b["computed"] is False and s5b["invalidated"] == []
    assert ms5b["input_digest"] == ms5["input_digest"]


# -- latest complete session (REGIME-LATEST-COMPLETE-SESSION-20261224) ---------------------------


def _hosted(monkeypatch, now, rows=None):
    rows = S.hosted_observations() if rows is None else rows
    monkeypatch.setattr(routes, "_observations_loader", lambda: (lambda: rows))
    monkeypatch.setattr(routes, "utc_now_iso", lambda: now)


def _evaluate(client, headers, session, **extra):
    return client.post("/api/registry/regime/evaluate", headers=headers, json={"session": session, **extra})


def test_opt_in_stores_and_reads_under_the_evaluated_session_only(client, seeded, monkeypatch):
    a = seeded[0]
    _hosted(monkeypatch, "2026-12-23T10:02:00Z")
    body = _evaluate(client, a, "2026-12-23", latest_complete_session=True).json()
    assert (body["requested_session"], body["evaluated_session"], body["session"]) == (
        "2026-12-23", "2026-12-22", "2026-12-22")
    assert body["sets"][0]["computed"] is True
    store = get_regime_store()
    assert [m["session"] for m in store.list_market_states("TW", served_only=False)] == ["2026-12-22"]
    record = store.list_regimes(served_only=False)[0]["record"]
    assert record["window_end"] == "2026-12-22T23:59:59Z"
    assert client.get("/api/registry/regime/market-state/TW/2026-12-23", headers=a).status_code == 404
    # The next request on a day without new data returns the stored result.
    _hosted(monkeypatch, "2026-12-23T12:00:00Z")
    again = _evaluate(client, a, "2026-12-23", latest_complete_session=True).json()
    assert again["evaluated_session"] == "2026-12-22" and again["sets"][0]["computed"] is False
    assert len(store.list_market_states("TW", served_only=False)) == 1


def test_without_opt_in_the_response_and_refusal_are_unchanged(client, seeded, monkeypatch):
    a = seeded[0]
    now = "2026-12-23T10:02:00Z"
    _hosted(monkeypatch, now, rows=S.E.visible_at(S.hosted_observations(), now))
    refused = _evaluate(client, a, "2026-12-23")
    assert refused.status_code == 409 and refused.json()["detail"] == {
        "code": "session_data_incomplete", "detail": "tw_index_daily.close_not_visible_for_session"}
    ok = _evaluate(client, a, "2026-12-22")
    assert ok.status_code == 200 and set(ok.json()) == {"market", "session", "sets"}


def test_opt_in_never_reads_a_row_available_after_the_request(client, seeded, monkeypatch):
    a = seeded[0]
    rows = S.hosted_observations()
    close = next(o for o in rows if o["dataset"] == "tw_index_daily" and o["event_time"] == "2026-12-23")
    late = {**close, "value": close["value"] * 0.5, "available_time": "2026-12-23T20:00:00Z",
            "ingest_time": "2026-12-23T20:00:00Z"}  # same session day, so only the request time excludes it
    _hosted(monkeypatch, "2026-12-23T13:00:00Z", rows=rows + [late])
    assert _evaluate(client, a, "2026-12-23", latest_complete_session=True).json()["evaluated_session"] == "2026-12-23"
    stored = get_regime_store().list_market_states("TW", "2026-12-23", served_only=False)[0]
    visible = S.E.visible_at(rows, "2026-12-23T13:00:00Z")
    assert stored["input_digest"] == S.E.input_digest(visible, "2026-12-23", "2026-12-23T13:00:00Z")
    assert stored["input_digest"] != S.E.input_digest(visible + [late], "2026-12-23", "2026-12-23T23:00:00Z")


def test_opt_in_refuses_stale_data_and_keeps_no_regime_model(client, seeded, monkeypatch):
    a = seeded[0]
    _hosted(monkeypatch, "2026-12-28T10:02:00Z")
    stale = _evaluate(client, a, "2026-12-28", latest_complete_session=True)
    assert stale.status_code == 409 and stale.json()["detail"] == {
        "code": "session_data_incomplete",
        "detail": "tw_index_daily.close_stale:requested=2026-12-28,evaluated=2026-12-23"}
    assert get_regime_store().list_market_states("TW", served_only=False) == []
    assert _evaluate(client, a, "not-a-date", latest_complete_session=True).status_code == 422
    reset_store()
    fresh = _jwt()
    _register_spec(client, fresh, "strat-a")
    _hosted(monkeypatch, "2026-12-23T10:02:00Z")
    none = _evaluate(client, fresh, "2026-12-23", latest_complete_session=True)
    assert none.status_code == 409 and none.json()["detail"]["code"] == "no_regime_model"


def test_evaluate_reopens_only_changed_files(client, seeded, monkeypatch, tmp_path):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from services.research.regime import features as F
    from services.research.regime.tests import test_features as data

    headers = seeded[0]
    day, now = "2026-12-23", "2026-12-24T10:00:00Z"
    for name in data.HOSTED_PHYSICAL_DIRS:
        _physical_dir(tmp_path, name).mkdir(parents=True)
    monkeypatch.setenv(routes.STORE_ROOT_ENV, str(tmp_path))
    monkeypatch.setattr(routes, "_observations_loader", _REAL_LOADER)
    monkeypatch.setattr(routes, "utc_now_iso", lambda: now)

    def write(dataset, rows, name="initial"):
        path = tmp_path / "normalized" / dataset / f"date={day}" / f"{name}.jsonl"
        data._write_jsonl(path, [data._wrap(dataset, r) for r in rows])
        return path

    ts = day + "T16:30:00Z"
    index = dict(dataset="tw_index_daily", date=day, series_id=F.TAIEX_ENTITY, open=22950.0,
                 high=23050.0, low=22900.0, close=23000.0, available_time=ts, ingest_time=ts)
    idx = write("tw_index_daily", [index])
    macro = write("tw_macro_series", data._macro_series_records())
    fut = write("taifex_futures_chip", data._taifex_futures_session_rows(day, available_time=ts, ingest_time=ts))
    opt = write("taifex_options_chip", [data._taifex_options_session_row(day, available_time=ts, ingest_time=ts)])
    opened = []
    original = Path.open

    def count(path, mode="r", *args, **kwargs):
        if tmp_path / "normalized" in path.parents and "r" in mode:
            opened.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count)

    def evaluate():
        response = _evaluate(client, headers, day, latest_complete_session=True, verify_inputs=True)
        assert response.status_code == 200, response.text
        return response.json()["sets"][0]["revision"]

    assert evaluate() == 1
    assert sorted(opened) == sorted([idx, macro, fut, opt])
    opened.clear()
    assert evaluate() == 1
    assert opened == []

    reference = S.RegimeStore()

    def compare_streaming():
        args = dict(decision_time=day, digest_time=now)
        with monkeypatch.context() as scope:
            scope.setattr(Path, "open", original)
            expected, notes = F.load_governed_observations(tmp_path, **args)
        assert F.load_governed_observations(tmp_path, file_cache=F.REGISTRY_FILE_CACHE, **args) == (expected, notes)
        S.E.RegimeEvaluator(reference, lambda: expected, clock=lambda: now).evaluate(
            session=day, models=registry_auth.list_regime_evaluation_models(), strategies=[], verify_inputs=True)
        actual = get_regime_store().list_market_states("TW", day)[-1]
        assert actual["input_digest"] == S.E.input_digest(expected, day, now)
        assert actual == reference.list_market_states("TW", day)[-1]
        return expected, notes

    compare_streaming()
    old = idx.stat()
    write("tw_index_daily", [{**index, "close": 23001.0}])
    os.utime(idx, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert idx.stat().st_size == old.st_size
    opt.unlink()
    late = "2026-12-24T08:00:00Z"
    revision = write("taifex_futures_chip", data._taifex_futures_session_rows(
        day, available_time=late, ingest_time=late, net_offset=50), "revision")
    assert evaluate() == 2
    assert sorted(opened) == sorted([idx, revision])

    # Both HTTP handlers hold their preflight rows simultaneously.
    opened.clear()
    rows = []
    ready = Barrier(2, timeout=15)
    preflight = routes._preflight_observations

    def together(*args, **kwargs):
        result = preflight(*args, **kwargs)
        rows.append(result[0])
        ready.wait()
        return result

    monkeypatch.setattr(routes, "_preflight_observations", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(evaluate) for _ in range(2)]
        assert [job.result(timeout=30) for job in futures] == [2, 2]
    assert opened == []
    expected, notes = compare_streaming()
    assert rows[0] == rows[1] == expected
    assert notes["taifex_market_put_call"]["rows"] == 0
    assert rows[0][0]["value"] == 23001.0
    rows[0][0]["value"] = 0
    next(o for o in rows[0] if "constituent_entities" in o)["constituent_entities"].clear()
    assert rows[1] == expected
    assert preflight(routes.EvaluateRequest(session=day, latest_complete_session=True), now)[0] == expected


def measure_history_preflight():
    """Manual Linux benchmark in a fresh process. Keep 230 MB of fixture I/O out of routine CI."""
    import gc
    import json
    import tempfile
    from datetime import date, timedelta

    from services.research.regime import features as F
    from services.research.regime.tests import test_features as data
    from services.source_ingestion.tests.test_collector_bundle_connector import (
        pull_regime_records, regime_collector_files,
    )

    def rss_kib():
        return int(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                        if line.startswith("VmRSS:")))

    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patch:
        root = Path(directory)
        files = regime_collector_files(root / "collector")
        panel = [r for r in pull_regime_records(files, root, patch, "collector-tw-twse-index-breadth")[1]
                 if r.metadata["dataset"] == "tw_index_daily"]
        history = pull_regime_records(files, root, patch, "collector-tw-twse-taiex-history")[1]
        assert len(panel) == 56 and len(history) == 15
        for name in data.HOSTED_PHYSICAL_DIRS:
            _physical_dir(root, name).mkdir(parents=True)

        dates = []
        d = date(2026, 12, 28)
        while len(dates) < 3666:
            if d.weekday() < 5:
                dates.append(d.isoformat())
            d -= timedelta(days=1)
        # Replay duplicate runs of the same day. Only the run provenance changes.
        days = dates + ["2026-12-24"] * 4830 + ["2026-12-28"] * 992 + ["2026-12-23"] * 915
        count = size = 0
        for i, day in enumerate(days):
            folder = root / "normalized" / "tw_index_daily" / f"date={day}"
            folder.mkdir(exist_ok=True)
            path = folder / f"ingest-{i:06}.jsonl"
            # 1,259 complete panels, one partial panel and 9,143 single TAIEX history runs.
            records = panel if 3 <= i < 1262 else panel[:4] if i == 1262 else [history[0]]
            with path.open("w", encoding="utf-8") as handle:
                for record in records:
                    event = day + "T06:30:00Z"
                    row = {**record.metadata["normalized_row"], "trade_date": day, "date": day}
                    meta = {**record.metadata, "normalized_row": row, "trade_date": day, "event_time": event,
                            "available_time": event, "ingest_time": f"2026-12-29T00:00:{i % 60:02}.{i:06}Z",
                            "trace_id": f"replay-{i:06}"}
                    handle.write(json.dumps(dict(source_id=record.source_id, connector_id=record.connector_id,
                                                 content_ref=record.content_ref, dataset="tw_index_daily", metadata=meta),
                                            ensure_ascii=False, separators=(",", ":")) + "\n")
                    count += 1
            size += path.stat().st_size
        assert (len(days), len(set(days)), count) == (10403, 3666, 79651)
        patch.setenv(routes.STORE_ROOT_ENV, str(root))
        cache = F.NormalizedFileCache()
        patch.setattr(F, "REGISTRY_FILE_CACHE", cache)
        request = routes.EvaluateRequest(session=dates[0], latest_complete_session=True)
        original_open = Path.open
        opens = 0

        def count_open(path, *args, **kwargs):
            nonlocal opens
            if path.suffix == ".jsonl" and root / "normalized" in path.parents:
                opens += 1
            return original_open(path, *args, **kwargs)

        patch.setattr(Path, "open", count_open)
        times, resident, file_opens = [], [], []
        gc.collect()
        before = rss_kib()
        for _ in range(2):
            opens = 0
            start = time.perf_counter()
            result = routes._preflight_observations(request, "2026-12-31T10:00:00Z")
            times.append(time.perf_counter() - start)
            file_opens.append(opens)
            resident.append(rss_kib())
            assert result[1] == dates[0] and cache._count == 10403
            if len(times) == 1:
                first = result
            else:
                assert result == first
        assert file_opens == [10403, 0]
        delta = max(resident) - before
        print(json.dumps(dict(files=len(days), folders=len(set(days)), rows=count, bytes=size,
                              seconds=times, file_opens=file_opens, rss_before_kib=before, rss_after_kib=resident,
                              added_mib=delta / 1024, charged_bytes=cache._bytes, observations=len(result[0]))))
        # Check the two-second warm budget against the reported timings in the task evidence.
        assert delta < 64 * 1024
