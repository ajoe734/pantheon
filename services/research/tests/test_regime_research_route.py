"""Regime classifier fit: the production entry point through the Research run path.

The integration test runs the route over real recorded governed index and breadth rows: the
unedited official TWSE responses committed under ``deploy/collector/tests/fixtures`` pushed
through the real collector spiders, the production pull entry point and the normalized store
writer. That recorded history is short (16 TAIEX sessions, one breadth day), so the correct
outcome is a fail-closed result with recorded reasons and nothing registered. A model fit over
long history needs the collector host's TAIEX backfill; no synthetic history is substituted.
"""
from __future__ import annotations

import importlib
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import numpy as np
import pandas as pd

from services.registry.service import (
    AdvanceRequest, RegistryEntryOrDraftRequest, _resolve_entry_or_draft_payload,
)
from services.registry.split_api import RegistryConflictError, RegistryError, RegistryService
from services.registry.storage import RegistryStore
from services.research.regime.features import TAIEX_ENTITY, RegimeConfig
from services.research.tests.test_persona_demand_routes_auth import (
    ISSUER, AUDIENCE, SECRET, TENANT, _cycle_headers, _headers,
)
from services.research.tests.test_research_orchestrator_http_service import _load_service_module

URL = "/api/research/regime-models/fit"


@pytest.fixture
def research(tmp_path, monkeypatch):
    for key, value in {"AUTH_MODE": "strict", "JWT_SECRET": SECRET, "JWT_ISSUER": ISSUER,
                       "JWT_AUDIENCE": AUDIENCE, "MFA_REQUIRED": "false"}.items():
        monkeypatch.setenv("PANTHEON_RESEARCH_" + key, value)
    module = _load_service_module(data_dir=str(tmp_path / "research"))
    return module, TestClient(module.app)


def _wait(module, run_id, timeout=240.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = module.store.get_run(run_id)
        # The run turns terminal before run_completed is appended to the event store.
        if run and run["status"] in ("completed", "failed") and any(
                e["event_type"] == "run_completed" for e in module.store.list_events(run_id)):
            return run
        time.sleep(0.2)
    raise AssertionError("regime fit run did not finish")


def _fail_if_registry_called(module, monkeypatch):
    def refuse(**kwargs):
        raise AssertionError(f"registry must not be called: {kwargs['url']}")
    monkeypatch.setattr(module, "_retrain_call", refuse)


def test_route_requires_the_cycle_principal(research):
    _, client = research
    assert client.post(URL, json={}).status_code in (401, 403)
    assert client.post(URL, headers=_headers(), json={}).status_code == 403  # an unrelated viewer
    assert client.post(URL, headers=_cycle_headers(), json={"market": "US"}).status_code == 422
    assert client.post(URL, headers=_cycle_headers(), json={"demand_id": "no-such-demand"}).status_code == 404


def test_missing_governed_store_fails_closed(research, monkeypatch, tmp_path):
    module, client = research
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(tmp_path / "absent"))
    _fail_if_registry_called(module, monkeypatch)
    response = client.post(URL, headers=_cycle_headers(), json={})
    assert response.status_code == 202 and response.json()["status"] == "queued"
    run = _wait(module, response.json()["run_id"])
    assert run["status"] == "completed" and run["outcome"] == "unavailable"
    assert run["outcome_reason"] == "governed_regime_data_missing:store_root_not_found"
    assert run["paper_only"] is True and "regime_fit" not in run


def test_real_recorded_index_and_breadth_rows_fail_closed_with_recorded_reasons(research, monkeypatch, tmp_path):
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "source_ingestion" / "tests"))
    try:
        bundle = importlib.import_module("test_collector_bundle_connector")
    finally:
        sys.path.pop(0)
    files = bundle.regime_collector_files(tmp_path / "real")
    store = tmp_path / "store"
    for source_id in bundle._REGIME_SOURCES:
        adapter, records = bundle.pull_regime_records(files, tmp_path, monkeypatch, source_id)
        MarketDataStorageWriter(store).write_run(
            result=SimpleNamespace(records=list(records), run=SimpleNamespace(ingest_run_id=f"run-{source_id}")),
            connector=adapter.connector())

    module, client = research
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(store))
    # The recorded rows are stamped with their acquisition time (the test run), so decide after it.
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("RESEARCH_REGIME_TRUSTED_NOW", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
    _fail_if_registry_called(module, monkeypatch)
    response = client.post(URL, headers=_cycle_headers(), json={})
    assert response.status_code == 202
    run = _wait(module, response.json()["run_id"])
    assert run["status"] == "completed" and run["outcome"] == "regime_fit_unavailable"
    result = run["regime_fit"]
    assert result["status"] == "unavailable" and result["approved"] == [] and result["paper_only"] is True
    # The real rows were read: 71 index rows (56 on 2026-11-10 + 15 TAIEX 2012-01 history) and one breadth day.
    assert result["data_notes"]["tw_index_daily"]["rows"] == 71
    assert result["data_notes"]["tw_market_breadth_daily"]["rows"] == 1
    by_axis = {(a["axis"], a.get("horizon")): a for a in result["axes"]}
    assert len(by_axis) == 7
    for horizon in ("short", "medium"):
        assert by_axis[("volatility", horizon)]["reason"] == "tw_index_daily.close_history_short:16<500"
        assert by_axis[("trend", horizon)]["reason"].startswith("tw_index_daily.close_history_short")
        assert by_axis[("risk_appetite", horizon)]["status"] == "unavailable"
    assert by_axis[("macro", None)]["status"] == "unavailable"
    # Idempotent per tenant, market and day while the run is active or after finishing does not double-fit silently.
    assert all("registration" not in a for a in result["axes"])


def _write_observations_store(root: Path, observations) -> None:
    """Persist governed observations in real normalized JSONL layout under ``root``."""
    import json

    by_dataset_day: dict[tuple[str, str], dict[str, dict]] = {}
    for obs in observations:
        dataset = obs["dataset"]
        day = obs["event_time"]
        entity = obs["entity"]
        bucket = by_dataset_day.setdefault((dataset, day), {})
        if dataset == "tw_index_daily":
            row = bucket.setdefault(entity, {
                "dataset": dataset, "date": day, "series_id": entity,
                "available_time": obs["available_time"], "ingest_time": obs["ingest_time"],
            })
            row[obs["field"]] = obs["value"]
        elif dataset == "tw_market_breadth_daily":
            row = bucket.setdefault("TW", {
                "dataset": dataset, "date": day,
                "available_time": obs["available_time"], "ingest_time": obs["ingest_time"],
            })
            row[obs["field"]] = obs["value"]
        else:
            raise ValueError(f"unsupported dataset in fixture writer: {dataset}")
    for (dataset, day), rows in sorted(by_dataset_day.items()):
        if dataset == "tw_market_breadth_daily":
            from services.source_ingestion.daily_bars_store import keyed_dataset_store

            keyed_dataset_store(root, dataset).write_records([
                {"source_id": "tw-twse-mi-index", "dataset": dataset,
                 "metadata": {"normalized_row": dict(row, market="TW")}} for row in rows.values()
            ])
            continue
        part = root / "normalized" / dataset / f"date={day}"
        part.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({
                "source_id": "tw-twse-mi-index",
                "dataset": dataset,
                "metadata": {
                    "dataset": dataset,
                    "normalized_dataset": dataset,
                    "available_time": row["available_time"],
                    "ingest_time": row["ingest_time"],
                    "normalized_row": row,
                },
            }, ensure_ascii=False)
            for row in rows.values()
        ]
        (part / "rows.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_fit_request_registers_models_through_the_registry_owner(research, monkeypatch, tmp_path):
    """Route -> run executor -> registry calls, over synthetic observations (protocol test only)."""
    module, client = research
    root = tmp_path / "store"
    root.mkdir()
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(root))
    monkeypatch.setenv("RESEARCH_REGIME_TRUSTED_NOW", "2030-01-01T00:00:00+00:00")
    observations, _, _ = synthetic_observations(1400, seed=9, with_chip=False, with_macro=False)
    _write_observations_store(root, observations)
    registry = FakeRegistry()
    seen = []

    def fake_call(**kw):
        seen.append((kw["method"], kw["url"], kw["token_variable"], kw["tenant_id"]))
        return _registry_call(module, registry, kw)

    monkeypatch.setattr(module, "_retrain_call", fake_call)
    first = client.post(URL, headers=_cycle_headers(), json={})
    assert first.status_code == 202
    run = _wait(module, first.json()["run_id"])
    assert run["status"] == "completed" and run["outcome"] == "regime_fit_completed", (
        run.get("rejection"), run.get("events", [])[-1:])
    result = run["regime_fit"]
    registered = [a for a in result["axes"] if a.get("registration")]
    assert registered and all(a["registration"]["status"] == "candidate" for a in registered)  # 1400 < 10 years
    assert result["approved"] == []
    assert all(call[2] == "RESEARCH_REGISTRY_SERVICE_TOKEN" and call[3] == TENANT for call in seen)
    assert {e["artifact_type"] for e in registry.entries.values()} == {"model_artifact"}
    assert all(e["lineage"]["source_run_ids"] == [first.json()["run_id"]] for e in registry.entries.values())

    # The next due run over unchanged data completes and leaves the registered entries as they were.
    before = registry.entries
    monkeypatch.setattr(module, "utc_now", lambda: "2031-01-01T00:00:00Z")
    second = client.post(URL, headers=_cycle_headers(), json={})
    assert second.status_code == 202 and second.json()["run_id"] != first.json()["run_id"]
    rerun = _wait(module, second.json()["run_id"])
    assert rerun["outcome"] == "regime_fit_completed", rerun.get("outcome_reason")
    assert registry.entries == before
    assert [a.get("registration") for a in rerun["regime_fit"]["axes"]] == [
        a.get("registration") for a in result["axes"]]


# ---------------------------------------------------------------------------
# Shared synthetic-shape fixtures for the regime unit tests (protocol tests only; never evidence of
# behaviour on Taiwan data). Imported by services/research/regime/tests/*.
# ---------------------------------------------------------------------------

DECISION_TIME = "2030-01-01T00:00:00Z"
ACQUIRED = "2029-12-31T00:00:00Z"


def small_config(**overrides) -> RegimeConfig:
    base = dict(min_training_years=4.0, sessions_per_year=245, refit_sessions=150, min_input_sessions=300,
                jump_penalty_grid=(30.0,), jump_n_init=2, min_refits=2)
    base.update(overrides)
    return RegimeConfig(**base)


def _obs(dataset, field, entity, day, value):
    return {"schema_version": "feature_observation.v1", "dataset": dataset, "field": field, "entity": entity,
            "event_time": day, "available_time": ACQUIRED, "ingest_time": ACQUIRED,
            "availability_lag_days": 0, "value": float(value)}


def regime_path(n: int, seed: int = 0, stay: float = 0.985):
    rng = np.random.default_rng(seed)
    state = np.zeros(n, int)
    for i in range(1, n):
        state[i] = state[i - 1] if rng.random() < stay else 1 - state[i - 1]
    ret = np.where(state == 0, rng.normal(0.0006, 0.007, n), rng.normal(-0.001, 0.02, n))
    return state, ret


def synthetic_observations(n: int = 1500, seed: int = 0, *, with_breadth=True, with_chip=True, with_macro=True):
    state, ret = regime_path(n, seed)
    days = pd.bdate_range("2018-01-01", periods=n)
    close = 10000 * np.exp(np.cumsum(ret))
    rng = np.random.default_rng(seed + 1)
    obs = [_obs("tw_index_daily", "close", TAIEX_ENTITY, d.date().isoformat(), c) for d, c in zip(days, close)]
    if with_breadth:
        adv = np.where(state == 0, 700, 400) + rng.integers(-60, 60, n)
        dec = 1500 - adv
        for d, a, b in zip(days, adv, dec):
            day = d.date().isoformat()
            obs.append(_obs("tw_market_breadth_daily", "whole_market_advancers", "TW", day, a))
            obs.append(_obs("tw_market_breadth_daily", "whole_market_decliners", "TW", day, b))
    if with_chip:
        for d, s in zip(days, state):
            day = d.date().isoformat()
            sign = 1 if s == 0 else -1
            for ds, f, v in (
                ("tw_market_institutional_flows", "foreign_net_shares", sign * 1e8 + rng.normal(0, 5e7)),
                ("tw_market_institutional_flows", "trust_net_shares", rng.normal(0, 1e7)),
                ("tw_market_institutional_flows", "dealer_net_shares", rng.normal(0, 1e7)),
                ("tw_market_margin_balances", "margin_balance", 1e9 + rng.normal(0, 1e7)),
                ("taifex_market_positions", "tx_foreign_net_open_interest", sign * 1e4 + rng.normal(0, 3e3)),
                ("taifex_market_put_call", "open_interest_ratio", 100 - sign * 10 + rng.normal(0, 4)),
            ):
                obs.append(_obs(ds, f, "TW", day, v))
    if with_macro:
        for i, month in enumerate(pd.period_range("2017-06", periods=96, freq="M")):
            day = (month.to_timestamp() + pd.offsets.MonthBegin(0)).date().isoformat()
            obs.append(_obs("tw_macro_ndc", "monitoring_score", "TW", day, 10 + (i * 7) % 28))
            obs.append(_obs("tw_macro_ndc", "leading_index", "TW", day, 100 + (i % 5) - 2))
    return obs, state, ret


class FakeRegistry:
    """Registry client over the real ``RegistryService`` rules (in-memory store), recording every write.

    Create and advance parse the same request models and reach the same service methods as the
    HTTP routes, so whatever the Registry owner refuses raises ``RegistryError`` here too.
    """

    ACTOR = {"id": "research-unit", "tenant": TENANT}

    def __init__(self):
        self.service = RegistryService(RegistryStore())
        self.registry_ids: list[str] = []
        self.calls: list[tuple] = []

    @property
    def entries(self) -> dict[str, dict]:
        return {i: self.service.get(i).entry.to_dict() for i in self.registry_ids}

    def create_entry(self, payload, *, idempotency_key):
        self.calls.append(("create", payload["artifact_state"], idempotency_key))
        request = RegistryEntryOrDraftRequest(**payload)
        view, replayed = self.service.register_with_idempotency(
            lambda: _resolve_entry_or_draft_payload(request), command_key=idempotency_key, actor=self.ACTOR,
            request_fingerprint=request.model_dump(mode="json"))
        if not replayed:
            self.registry_ids.append(view.entry.registry_id)
        return {"entry": view.entry.to_dict()}

    def list_entries(self, strategy_id):
        entries = [view.entry.to_dict() for view in self.service.list_by_strategy(strategy_id)]
        return [entry for entry in entries if entry["owner_tenant"] == self.ACTOR["tenant"]]

    def advance(self, registry_id, body):
        self.calls.append(("advance", body["target_state"], body.get("approver")))
        request = AdvanceRequest(**body)
        view = self.service.advance_artifact_state(
            registry_id, request.target_state, approver=request.approver,
            approval_decision_id=request.approval_decision_id, command_key=request.command_key, actor=self.ACTOR,
            expected_artifact_state=request.expected_artifact_state, expected_version=request.expected_version,
            expected_updated_at=request.expected_updated_at)
        return {"entry": view.entry.to_dict()}


def _registry_call(module, registry: FakeRegistry, kw):
    """``_retrain_call`` stand-in: a Registry refusal surfaces as the owner's HTTP 400 or 409."""
    try:
        if kw["method"] == "GET":
            strategy_id = kw["url"].split("/strategies/")[1].split("/entries")[0]
            return [{"entry": entry} for entry in registry.list_entries(strategy_id)]
        if kw["url"].endswith("/api/registry/entries"):
            return registry.create_entry(kw["body"], idempotency_key=kw["extra_headers"]["Idempotency-Key"])
        registry_id = kw["url"].split("/entries/")[1].split("/advance")[0]
        return registry.advance(registry_id, kw["body"])
    except RegistryError as exc:
        raise module._OwnerRejection(409 if isinstance(exc, RegistryConflictError) else 400, str(exc)) from exc


def test_rerun_over_the_real_registry_http_routes_reuses_entries(research, monkeypatch):
    """Research's own client and issued principal against the Registry app (in-memory store)."""
    import io
    from urllib.error import HTTPError
    from urllib.parse import urlparse

    import services.registry.service as registry_app
    from scripts.issue_dev_paper_principals import issue_environment
    from services.research.regime import features as F
    from services.research.regime import registration as R
    from services.research.regime import validation as V

    module, _ = research
    issued = issue_environment({
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": TENANT,
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true", "PANTHEON_DEV_BFF_JWT_SECRET": SECRET,
        "PANTHEON_DEV_BFF_JWT_ISSUER": ISSUER, "PANTHEON_DEV_BFF_JWT_AUDIENCE": AUDIENCE,
    })
    monkeypatch.setenv("RESEARCH_REGISTRY_SERVICE_TOKEN", issued["RESEARCH_REGISTRY_SERVICE_TOKEN"])
    monkeypatch.delenv("RESEARCH_REGISTRY_SERVICE_TOKEN_FILE", raising=False)
    for key, value in {"AUTH_MODE": "strict", "JWT_SECRET": SECRET, "JWT_ISSUER": ISSUER,
                       "JWT_AUDIENCE": AUDIENCE, "MFA_REQUIRED": "false"}.items():
        monkeypatch.setenv("PANTHEON_REGISTRY_" + key, value)
    owner = FakeRegistry().service
    monkeypatch.setattr(registry_app, "get_registry_service", lambda: owner)
    registry = TestClient(registry_app.app)

    def bridge(request, timeout=15):
        response = registry.request(request.get_method(), urlparse(request.full_url).path,
                                    content=request.data, headers=dict(request.header_items()))
        if response.status_code >= 400:
            raise HTTPError(request.full_url, response.status_code, response.text, {}, io.BytesIO(response.content))
        return io.BytesIO(response.content)

    monkeypatch.setattr(module.urllib.request, "urlopen", bridge)

    config = small_config(max_switches_per_year=40.0)
    observations, _, _ = synthetic_observations(1700, seed=7)
    inputs = F.build_volatility_inputs(observations, decision_time=DECISION_TIME, horizon="short", config=config)
    model, report = V.fit_and_validate(inputs, config)
    client = module._RegimeRegistryClient(TENANT)
    first, again = [R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config,
                                            source_run_id=run_id) for run_id in ("rrun-1", "rrun-2")]
    assert again == first and first.artifact_state == "candidate"
    stored = [view.entry for view in owner.list_by_strategy(R.strategy_family_for(model))]
    assert [(e.registry_id, e.lineage.source_run_ids) for e in stored] == [(first.registry_id, ["rrun-1"])]


# ---------------------------------------------------------------------------
# Schedule, slot serialization, and real HttpPoolCyclePorts -> FastAPI tests
# (REGIME-FIT-CYCLE-CALLER-20261224)
# ---------------------------------------------------------------------------


def _store_snapshot(module) -> dict[str, bytes | None]:
    paths = [module.store.tasks_path, module.store.runs_path, module.store.events_path]
    return {p.name: p.read_bytes() if p.exists() else None for p in paths}


def _write_taiex_store(root: Path, n: int = 3650, *, seed: int = 0, stay: float = 0.992) -> tuple[str, str]:
    """Write ``n`` real-shape ``tw_index_daily`` normalized JSONL rows under ``root``."""
    import json

    _, ret = regime_path(n, seed=seed, stay=stay)
    days = pd.bdate_range("2012-01-02", periods=n)
    close = 8000.0 * np.exp(np.cumsum(ret))
    part = root / "normalized" / "tw_index_daily" / "date=2026-12-23"
    part.mkdir(parents=True, exist_ok=True)
    decision_time = (days[-1] + pd.Timedelta(days=2)).strftime("%Y-%m-%dT00:00:00Z")
    lines = []
    for d, c in zip(days, close):
        day = d.date().isoformat()
        acquired = f"{day}T10:00:00Z"
        lines.append(json.dumps({
            "source_id": "tw-twse-mi-index",
            "dataset": "tw_index_daily",
            "metadata": {
                "dataset": "tw_index_daily",
                "normalized_dataset": "tw_index_daily",
                "available_time": acquired,
                "ingest_time": acquired,
                "normalized_row": {
                    "dataset": "tw_index_daily",
                    "date": day,
                    "series_id": TAIEX_ENTITY,
                    "close": round(float(c), 4),
                    "available_time": acquired,
                    "ingest_time": acquired,
                },
            },
        }, ensure_ascii=False))
    (part / "taiex-history.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return days[-1].date().isoformat(), decision_time


def test_three_personas_create_one_run_and_not_due_writes_nothing(research, monkeypatch, tmp_path):
    module, client = research
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(tmp_path / "absent"))
    _fail_if_registry_called(module, monkeypatch)
    monkeypatch.setattr(module, "utc_now", lambda: "2026-12-24T10:00:00Z")
    # The run turns terminal before its event is appended; widen that window so a wait that
    # ignores the event fails every time instead of occasionally.
    append_event = module.store.append_event

    def delayed_append_event(event):
        if event["event_type"] == "run_completed":
            time.sleep(1.0)
        return append_event(event)

    monkeypatch.setattr(module.store, "append_event", delayed_append_event)

    first = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
    assert first.status_code == 202
    run_id = first.json()["run_id"]
    run = _wait(module, run_id)
    assert run["status"] == "completed" and run["outcome"] == "unavailable"

    assert "run_completed" in [e["event_type"] for e in module.store.list_events(run_id)]
    before = _store_snapshot(module)
    for _ in range(2):
        again = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
        assert again.status_code == 200
        body = again.json()
        assert body["status"] == "not_due"
        assert body["replayed"] is False
        assert body["reason"] == "recent_fit_unavailable"
        assert body["next_due_date"] == "2026-12-25"
        assert body["last_run_id"] == run_id
    # Let the executor finish all of its writes before comparing.
    for thread in threading.enumerate():
        if thread.name == f"retrain-executor-{run_id}":
            thread.join(timeout=30)
            assert not thread.is_alive()
    assert _store_snapshot(module) == before
    assert len(module.store.list_runs()) == 1


def test_active_run_replays_same_run_for_other_personas_and_shares_template_slot(research, monkeypatch, tmp_path):
    module, client = research
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(tmp_path / "absent"))
    _fail_if_registry_called(module, monkeypatch)
    monkeypatch.setattr(module, "utc_now", lambda: "2026-12-24T10:00:00Z")

    assert module._template_search_slot.acquire(blocking=False)
    try:
        first = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
        assert first.status_code == 202 and first.json()["status"] == "queued"
        run_id = first.json()["run_id"]
        # Second and third personas replay the same active run.
        for _ in range(2):
            replay = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
            assert replay.status_code == 202
            assert replay.json()["run_id"] == run_id
            assert replay.json()["replayed"] is True
        # While template search holds the slot, the regime fit stays queued and never overlaps.
        time.sleep(0.3)
        assert module.store.get_run(run_id)["status"] == "queued"
    finally:
        module._template_search_slot.release()

    finished = _wait(module, run_id)
    assert finished["status"] == "completed" and finished["outcome"] == "unavailable"
    assert len(module.store.list_runs()) == 1


def test_route_cadence_windows_approved_candidates_and_canceled(research, monkeypatch, tmp_path):
    module, client = research
    clock = ["2026-12-24T10:00:00Z"]
    monkeypatch.setattr(module, "utc_now", lambda: clock[0])

    # Seed an approved run on 2026-12-24: due again after 182 days (2027-06-24).
    module.store.put_run({
        "id": "rrun-app-1", "run_id": "rrun-app-1", "task_id": "rtask-app-1",
        "adapter": "regime_classifier_fit", "status": "completed", "outcome": "regime_fit_completed",
        "tenant_id": TENANT, "idempotency_key": f"regime-fit:{TENANT}:TW:2026-12-24",
        "created_at": "2026-12-24T10:00:00Z", "updated_at": "2026-12-24T10:01:00Z",
        "completed_at": "2026-12-24T10:01:00Z",
        "parameters": {"action_type": "regime_classifier_fit", "tenant_id": TENANT, "market": "TW"},
        "regime_fit": {"status": "completed", "approved": ["markov_switching@0.15.0/regime-tw-volatility-medium-1"]},
    })
    before = _store_snapshot(module)
    r1 = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
    assert r1.status_code == 200 and r1.json()["next_due_date"] == "2027-06-24"
    assert r1.json()["reason"] == "recent_approved_fit"
    assert _store_snapshot(module) == before

    # Day 181: still not due.
    clock[0] = "2027-06-23T23:59:00Z"
    assert client.post(URL, headers=_cycle_headers(), json={"market": "TW"}).status_code == 200

    # Day 182: due again. Use absent store so it completes unavailable and records today.
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(tmp_path / "absent"))
    clock[0] = "2027-06-24T00:00:01Z"
    r2 = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
    assert r2.status_code == 202
    _wait(module, r2.json()["run_id"])

    # Candidates-only run on 2027-06-25: due again after 30 days (2027-07-25).
    clock[0] = "2027-06-25T10:00:00Z"
    module.store.put_run({
        "id": "rrun-cand-1", "run_id": "rrun-cand-1", "task_id": "rtask-cand-1",
        "adapter": "regime_classifier_fit", "status": "completed", "outcome": "regime_fit_completed",
        "tenant_id": TENANT, "idempotency_key": f"regime-fit:{TENANT}:TW:2027-06-25",
        "created_at": "2027-06-25T10:00:00Z", "updated_at": "2027-06-25T10:01:00Z",
        "completed_at": "2027-06-25T10:01:00Z",
        "parameters": {"action_type": "regime_classifier_fit", "tenant_id": TENANT, "market": "TW"},
        "regime_fit": {"status": "completed", "approved": []},
    })
    r3 = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
    assert r3.status_code == 200 and r3.json()["next_due_date"] == "2027-07-25"
    assert r3.json()["reason"] == "recent_fit_no_approved_models"

    # Canceled run on 2027-07-25 blocks a second run on the same UTC day.
    clock[0] = "2027-07-25T10:00:00Z"
    module.store.put_run({
        "id": "rrun-canc-1", "run_id": "rrun-canc-1", "task_id": "rtask-canc-1",
        "adapter": "regime_classifier_fit", "status": "canceled",
        "tenant_id": TENANT, "idempotency_key": f"regime-fit:{TENANT}:TW:2027-07-25",
        "created_at": "2027-07-25T09:00:00Z", "updated_at": "2027-07-25T09:05:00Z",
        "parameters": {"action_type": "regime_classifier_fit", "tenant_id": TENANT, "market": "TW"},
    })
    r4 = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
    assert r4.status_code == 200 and r4.json()["next_due_date"] == "2027-07-26"
    assert r4.json()["reason"] == "fit_run_already_recorded_today"


def test_real_pool_cycle_ports_drive_fastapi_route_to_candidate_pending_approval(research, monkeypatch, tmp_path):
    """Real HttpPoolCyclePorts._urllib -> real FastAPI route -> real normalized store -> FakeRegistry."""
    import io
    import json
    from urllib.error import HTTPError
    from urllib.parse import urlparse

    import services.persona.pool_autonomy_cycle as pac
    from scripts.issue_dev_paper_principals import issue_environment

    module, client = research
    store_root = tmp_path / "store"
    _, decision_time = _write_taiex_store(store_root, n=3650, seed=0, stay=0.992)
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(store_root))
    monkeypatch.setenv("RESEARCH_REGIME_TRUSTED_NOW", decision_time)
    monkeypatch.setattr(module, "utc_now", lambda: "2026-12-24T10:00:00Z")

    registry = FakeRegistry()
    seen_registry = []

    def fake_call(**kw):
        seen_registry.append((kw["method"], kw["url"], kw["token_variable"], kw["tenant_id"]))
        return _registry_call(module, registry, kw)

    monkeypatch.setattr(module, "_retrain_call", fake_call)

    class _Resp:
        def __init__(self, content: bytes):
            self._buf = io.BytesIO(content)

        def read(self, *a):
            return self._buf.read(*a)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _bridge_urlopen(request, timeout=15):
        parsed = urlparse(request.full_url)
        headers = dict(request.header_items())
        content = request.data
        resp = client.request(request.get_method(), parsed.path, content=content, headers=headers)
        if resp.status_code >= 400:
            raise HTTPError(request.full_url, resp.status_code, resp.text, {}, io.BytesIO(resp.content))
        return _Resp(resp.content)

    monkeypatch.setattr(pac, "urlopen", _bridge_urlopen)

    issued = issue_environment({
        "PANTHEON_ENV": "dev",
        "PANTHEON_DEV_BFF_TENANT_ID": TENANT,
        "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
        "PANTHEON_DEV_BFF_JWT_SECRET": SECRET,
        "PANTHEON_DEV_BFF_JWT_ISSUER": ISSUER,
        "PANTHEON_DEV_BFF_JWT_AUDIENCE": AUDIENCE,
    })
    env = {
        "RESEARCH_API_URL": "http://research.test",
        "PERSONA_RESEARCH_SERVICE_TOKEN": issued["PERSONA_RESEARCH_SERVICE_TOKEN"],
    }
    persona = {"persona_id": "persona-1", "tenant_id": TENANT, "name": "P1", "mandate": "TW"}

    # Missing credential fails closed and refuses unauthenticated requests.
    unauth_ports = pac.HttpPoolCyclePorts(env={"RESEARCH_API_URL": "http://research.test"})
    with pytest.raises(RuntimeError, match="owner_credential_unconfigured:research"):
        unauth_ports.request_regime_model_fit(persona)
    assert client.post(URL, json={"market": "TW"}).status_code in (401, 403)
    assert client.post(URL, headers=_headers(), json={"market": "TW"}).status_code == 403
    assert len(module.store.list_runs()) == 0

    class _CyclePorts(pac.HttpPoolCyclePorts):
        def current_pool(self, p):
            return {"persona_id": p["persona_id"], "tenant_id": p["tenant_id"], "pool_version": 1, "members": []}

        def reconcile_demands(self, p, members):
            return []

        def candidates(self, p, pool):
            return []

        def family(self, p, ref):
            return None

        def recall_tried_families(self, p):
            return set()

        def missing_datasets(self, p, pool):
            return []

        def open_demand(self, p, body):
            return {"demand_id": "rd-1", "created": True}

        def write_memory(self, p, entry):
            return {"created": True}

    ports = _CyclePorts(env=env)
    cycle = pac.PoolAutonomyCycle(ports, now=lambda: "2026-12-24T10:00:00Z")
    observe = {"pool": {"persona_id": "persona-1", "tenant_id": TENANT, "pool_version": 1, "members": []},
               "pool_health": {"demand_reasons": []}, "unavailable": []}
    result = cycle.run(persona, observe, "pk-1")
    packet = {"packet_id": "pk-1", "observe": {"telemetry_refs": []}, "orient": {"evidence_bundle_refs": []},
              "decide": {}, "act": {}, "learn": {"telemetry_refs": []}, "audit_refs": []}
    pac.apply_to_packet(packet, result)

    rf = packet["pool_autonomy"]["act"]["regime_fit"]
    assert rf["status"] == "queued" and rf["run_id"]
    run_id = rf["run_id"]

    run = _wait(module, run_id)
    assert run["status"] == "completed" and run["outcome"] == "regime_fit_completed", run.get("rejection")
    assert run["paper_only"] is True
    fit = run["regime_fit"]
    assert fit["data_notes"]["tw_index_daily"]["rows"] == 3650
    by_axis = {(a["axis"], a.get("horizon")): a for a in fit["axes"]}
    med_vol = by_axis[("volatility", "medium")]
    assert med_vol["status"] == "validated" and med_vol["validation"]["passed"] is True, med_vol
    assert med_vol["registration"]["status"] == "candidate"
    assert med_vol["registration"]["reason"] == "pending_governance_approval"
    assert fit["approved"] == [] and run["outcome_reason"] == "candidates_only"
    # Every axis and horizon is written to the run; a passing model does not abort the rest.
    assert [(a["axis"], a.get("horizon")) for a in fit["axes"]] == [
        *((axis, h) for axis in ("volatility", "trend", "risk_appetite") for h in ("short", "medium")),
        ("macro", None)]
    assert not [c for c in registry.calls if c[1] == "approved"]
    assert {e["artifact_state"] for e in registry.entries.values()} == {"candidate"}
    assert all(c[2] == "RESEARCH_REGISTRY_SERVICE_TOKEN" and c[3] == TENANT for c in seen_registry)
    assert all(e["metadata"]["scope"] == "paper" for e in registry.entries.values())

    # Second and third persona calls on the same day answer not_due and write nothing.
    before = _store_snapshot(module)
    for idx in (2, 3):
        p_other = {"persona_id": f"persona-{idx}", "tenant_id": TENANT, "name": f"P{idx}", "mandate": "TW"}
        res = cycle.run(p_other, {**observe, "pool": {**observe["pool"], "persona_id": f"persona-{idx}"}}, f"pk-{idx}")
        assert res["act"]["regime_fit"]["status"] == "not_due"
        assert res["act"]["regime_fit"]["reason"] == "recent_fit_no_approved_models"
        assert res["act"]["regime_fit"]["next_due_date"] == "2027-01-23"
        assert res["act"]["regime_fit"]["last_run_id"] == run_id
    assert _store_snapshot(module) == before
    assert len(module.store.list_runs()) == 1


# ---------------------------------------------------------------------------
# Child-process isolation, failure handling, serialization, and cancellation
# (REGIME-FIT-CHILD-PROCESS-20261224)
# ---------------------------------------------------------------------------


def _join_worker(run_id: str, timeout: float = 120.0) -> None:
    for worker in threading.enumerate():
        if worker.name == f"retrain-executor-{run_id}":
            worker.join(timeout)
            assert not worker.is_alive(), f"worker for {run_id} did not terminate"


def _seed_regime_fit_run(module, run_id: str = "rrun-fit-1", tenant_id: str = TENANT, market: str = "TW"):
    params = {"action_type": "regime_classifier_fit", "tenant_id": tenant_id, "market": market}
    module.store.put_task({"task_id": run_id, "status": "running", "tenant_id": tenant_id})
    module.store.put_run({
        "id": run_id, "run_id": run_id, "task_id": run_id, "tenant_id": tenant_id,
        "adapter": "regime_classifier_fit", "status": "queued", "paper_only": True,
        "created_at": "2026-12-24T10:00:00Z", "updated_at": "2026-12-24T10:00:00Z",
        "parameters": params, "events": [],
    })
    return run_id, params


def test_regime_fit_runs_in_child_process_without_importing_training_libraries(tmp_path):
    """Run _execute_regime_fit in a fresh parent interpreter with zero pre-loaded training libs."""
    import json
    import subprocess

    store_root = tmp_path / "store"
    _, decision_time = _write_taiex_store(store_root, n=3650, seed=0, stay=0.992)
    repo_root = str(Path(__file__).resolve().parents[3])
    script = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"os.environ['RESEARCH_ORCHESTRATOR_EVENT_STORE_BOOTSTRAP'] = '0'\n"
        f"os.environ['RESEARCH_ORCHESTRATOR_DATA_DIR'] = {str(tmp_path / 'research')!r}\n"
        f"os.environ['RESEARCH_REGIME_STORE_ROOT'] = {str(store_root)!r}\n"
        f"os.environ['RESEARCH_REGIME_TRUSTED_NOW'] = {decision_time!r}\n"
        f"os.environ['REGISTRY_STORE_BACKEND'] = 'memory'\n"
        "def rss_bytes():\n"
        "    pages = int(Path('/proc/self/statm').read_text().split()[1])\n"
        "    return pages * os.sysconf('SC_PAGE_SIZE')\n"
        "import services.research.main as m\n"
        "from services.research import template_search_process as launcher\n"
        "launched = []\n"
        "orig_launch = launcher.launch_module\n"
        "def watch(module, request, *, timeout=None):\n"
        "    launched.append(module)\n"
        "    return orig_launch(module, request, timeout=timeout)\n"
        "launcher.launch_module = watch\n"
        "reg_entries = {}\n"
        "reg_seq = [0]\n"
        "def fake_call(**kw):\n"
        "    if kw['method'] == 'GET':\n"
        "        sid = kw['url'].split('/strategies/')[1].split('/entries')[0]\n"
        "        return [{'entry': e} for e in reg_entries.values() if e['strategy_id'] == sid]\n"
        "    if kw['url'].endswith('/api/registry/entries'):\n"
        "        reg_seq[0] += 1\n"
        "        rid = f'reg-{reg_seq[0]}'\n"
        "        e = {**kw['body'], 'registry_id': rid, 'owner_tenant': kw['tenant_id']}\n"
        "        reg_entries[rid] = e\n"
        "        return {'entry': e}\n"
        "    rid = kw['url'].split('/entries/')[1].split('/advance')[0]\n"
        "    reg_entries[rid]['artifact_state'] = kw['body']['target_state']\n"
        "    return {'entry': reg_entries[rid]}\n"
        "m._retrain_call = fake_call\n"
        "m.store.put_task({'task_id': 'rrun-iso', 'status': 'running', 'tenant_id': 'tenant-a'})\n"
        "m.store.put_run({\n"
        "    'id': 'rrun-iso', 'run_id': 'rrun-iso', 'task_id': 'rrun-iso', 'tenant_id': 'tenant-a',\n"
        "    'adapter': 'regime_classifier_fit', 'status': 'queued', 'paper_only': True,\n"
        "    'created_at': '2026-12-24T10:00:00Z', 'updated_at': '2026-12-24T10:00:00Z',\n"
        "    'parameters': {'action_type': 'regime_classifier_fit', 'tenant_id': 'tenant-a', 'market': 'TW'},\n"
        "    'events': [],\n"
        "})\n"
        "before = rss_bytes()\n"
        "outcome = None\n"
        "try:\n"
        "    m._execute_regime_fit('rrun-iso', m.store.get_run('rrun-iso')['parameters'])\n"
        "except m._RetrainFinished as done:\n"
        "    outcome = (done.outcome, done.reason)\n"
        "after = rss_bytes()\n"
        "forbidden = {\n"
        "    'numpy', 'pandas', 'scipy', 'statsmodels', 'sklearn', 'ruptures',\n"
        "    'pantheon_vendor_jumpmodels', 'vectorbt',\n"
        "    'services.research.regime.features', 'services.research.regime.models',\n"
        "    'services.research.regime.validation',\n"
        "}\n"
        "found = sorted(mod for mod in sys.modules if mod in forbidden or mod.split('.')[0] in forbidden)\n"
        "run = m.store.get_run('rrun-iso')\n"
        "print(json.dumps({\n"
        "    'outcome': outcome,\n"
        "    'rss_before': before,\n"
        "    'rss_after': after,\n"
        "    'rss_delta': after - before,\n"
        "    'child_peak_rss_bytes': run['regime_fit'].get('child_peak_rss_bytes'),\n"
        "    'forbidden': found,\n"
        "    'launched': launched,\n"
        "    'registered': len(reg_entries),\n"
        "    'status': run['regime_fit']['status'],\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=180,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["outcome"] == ["regime_fit_completed", "candidates_only"], data
    assert data["status"] == "completed" and data["registered"] == 2
    assert data["child_peak_rss_bytes"] and data["child_peak_rss_bytes"] > 0
    assert data["forbidden"] == [], data["forbidden"]
    assert data["launched"] == ["services.research.regime.fit_process"]
    assert data["rss_delta"] <= 32 * 1024**2, data


def test_regime_fit_registry_rejection_preserves_outcome_and_reason(research, monkeypatch, tmp_path):
    module, client = research
    store_root = tmp_path / "store"
    _, decision_time = _write_taiex_store(store_root, n=3650, seed=0, stay=0.992)
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(store_root))
    monkeypatch.setenv("RESEARCH_REGIME_TRUSTED_NOW", decision_time)

    def reject(**kw):
        if kw["method"] == "GET":
            return []
        raise module._OwnerRejection(400, "duplicate_model_artifact")

    monkeypatch.setattr(module, "_retrain_call", reject)
    resp = client.post(URL, headers=_cycle_headers(), json={"market": "TW"})
    assert resp.status_code == 202
    run = _wait(module, resp.json()["run_id"])
    assert run["status"] == "completed"
    assert run["outcome"] == "registry_rejected"
    assert run["outcome_reason"] == "HTTP 400: duplicate_model_artifact"
    assert "regime_fit" not in run


def install_regime_fit_child_fixtures():
    """Loaded by sitecustomize.py only inside disposable child-failure test interpreters."""
    import json as _json
    import os
    import signal

    mode = os.environ["REGIME_FIT_TEST_MODE"]
    if mode == "timeout":
        time.sleep(60)
    if mode == "crash":
        print(os.environ.get("REGIME_FIT_TEST_SECRET", ""), file=sys.stderr, flush=True)
        os._exit(7)
    if mode == "signal":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "no_result":
        os._exit(0)
    if mode == "invalid_result":
        req = _json.load(sys.stdin)
        Path(req["result_path"]).write_text("{not-valid-json", encoding="utf-8")
        os._exit(0)
    if mode == "body_error":
        import services.research.regime.features as features

        def boom(_store_root):
            raise RuntimeError("corrupt_partition")

        features.load_governed_observations = boom


@pytest.mark.parametrize("mode,expected_code", [
    ("crash", "child_exit:7"),
    ("signal", "child_signal:9"),
    ("timeout", "child_timeout"),
    ("no_result", "child_result_missing"),
    ("invalid_result", "child_result_invalid"),
    ("body_error", "RuntimeError:corrupt_partition"),
    ("start_failed", "child_start_failed"),
])
def test_regime_fit_child_failures_end_run_failed_with_readable_reason(
        research, monkeypatch, tmp_path, capfd, mode, expected_code):
    import os
    import signal
    import subprocess
    from services.research.regime import fit_process

    module, _ = research
    store_root = tmp_path / "store"
    store_root.mkdir()
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(store_root))
    monkeypatch.setenv("REGIME_FIT_TEST_MODE", mode)
    monkeypatch.setenv("REGIME_FIT_TEST_SECRET", "super-secret-fit-token")
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "try:\n"
        "    from services.research.tests.test_regime_research_route import install_regime_fit_child_fixtures\n"
        "    install_regime_fit_child_fixtures()\n"
        "except BaseException:\n"
        "    import os\n"
        "    os._exit(79)\n",
        encoding="utf-8",
    )
    repo_root = str(Path(__file__).resolve().parents[3])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(site_dir), repo_root]))
    if mode == "timeout":
        monkeypatch.setattr(fit_process, "TIMEOUT_SECONDS", 0.2)
    if mode == "start_failed":
        def fail_spawn(*args, **kwargs):
            raise OSError("cannot exec python")

        monkeypatch.setattr(subprocess, "run", fail_spawn)

    spawned = []
    real_popen = subprocess.Popen

    def watch_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    if mode != "start_failed":
        monkeypatch.setattr(subprocess, "Popen", watch_popen)

    run_id, params = _seed_regime_fit_run(module, run_id=f"rrun-fail-{mode}")
    module._trigger_retrain_execution(run_id, params)
    _join_worker(run_id, timeout=30.0)

    run = module.store.get_run(run_id)
    assert run["status"] == "failed"
    assert module.store.get_task(run_id)["status"] == "failed"
    assert run["failed_step"] == "regime_fit"
    assert run["rejection"]["detail"] == f"regime_fit_unavailable:{expected_code}"
    assert "super-secret-fit-token" not in capfd.readouterr().err + str(run)
    if mode != "start_failed":
        assert len(spawned) == 1 and spawned[0].returncode is not None
        if mode == "timeout":
            assert spawned[0].returncode == -signal.SIGKILL


def test_regime_fit_and_template_search_never_overlap_and_cancellation_stays_canceled(
        research, monkeypatch, tmp_path):
    module, _ = research
    store_root = tmp_path / "store"
    store_root.mkdir()
    monkeypatch.setenv("RESEARCH_REGIME_STORE_ROOT", str(store_root))
    _fail_if_registry_called(module, monkeypatch)

    # 1. Fit and template search never overlap on _template_search_slot.
    events = []
    lock = threading.Lock()
    active = [0]
    overlap = [False]
    fit_entered = threading.Event()
    fit_release = threading.Event()

    def fake_launch_fit(request):
        with lock:
            active[0] += 1
            if active[0] > 1:
                overlap[0] = True
            events.append("fit_start")
        fit_entered.set()
        assert fit_release.wait(10.0)
        with lock:
            events.append("fit_end")
            active[0] -= 1
        return {
            "status": "ok",
            "summary": {
                "market": "TW", "decision_time": "2026-12-24T10:00:00Z",
                "paper_only": True, "no_language_model": True,
                "status": "unavailable", "axes": [], "approved": [],
                "config": {}, "proposals": [],
            },
            "prepared": [],
            "data_notes": {},
            "child_peak_rss_bytes": 1024,
        }, None

    def fake_launch_search(request):
        with lock:
            active[0] += 1
            if active[0] > 1:
                overlap[0] = True
            events.append("search_start")
            time.sleep(0.05)
            events.append("search_end")
            active[0] -= 1
        return "child_exit:1"

    monkeypatch.setattr(module, "_launch_regime_fit", fake_launch_fit)
    monkeypatch.setattr(module, "_launch_template_search", fake_launch_search)

    demand = module.research_demand_store.open(TENANT, {
        "persona_id": "p-slot", "mandate": "TW equity", "missing_datasets": [],
        "tried_families": [], "short_measure": "effective_bets", "pool_version": 0,
    })
    s_params = {"action_type": "template_search", "tenant_id": TENANT,
                "persona_id": "p-slot", "demand_id": demand["demand_id"]}
    module.store.put_task({"task_id": "rrun-search-slot", "status": "running", "tenant_id": TENANT})
    module.store.put_run({
        "id": "rrun-search-slot", "run_id": "rrun-search-slot", "task_id": "rrun-search-slot",
        "tenant_id": TENANT, "adapter": "template_demand_gate", "status": "queued",
        "created_at": "2026-12-24T10:00:00Z", "parameters": s_params, "events": [],
    })
    fit_id, fit_params = _seed_regime_fit_run(module, run_id="rrun-fit-slot")
    module._trigger_retrain_execution(fit_id, fit_params)
    assert fit_entered.wait(5.0)
    module._trigger_retrain_execution("rrun-search-slot", s_params)
    time.sleep(0.2)
    assert module.store.get_run("rrun-search-slot")["status"] == "queued"
    fit_release.set()
    _join_worker(fit_id, 30.0)
    _join_worker("rrun-search-slot", 30.0)
    assert not overlap[0]
    assert events == ["fit_start", "fit_end", "search_start", "search_end"]

    # 2. Cancelling a queued fit while the slot is held starts no child and stays canceled.
    spawned = []
    monkeypatch.setattr(module, "_launch_regime_fit", lambda req: spawned.append(req) or (None, "child_exit:1"))
    queued_id, queued_params = _seed_regime_fit_run(module, run_id="rrun-fit-wait-cancel")
    assert module._template_search_slot.acquire(blocking=False)
    try:
        module._trigger_retrain_execution(queued_id, queued_params)
        time.sleep(0.15)
        module.cancel_run(queued_id)
    finally:
        module._template_search_slot.release()
    _join_worker(queued_id, 30.0)
    assert spawned == []
    assert module.store.get_run(queued_id)["status"] == "canceled"

    # 3. Cancelling an in-flight fit leaves the run canceled with zero registry writes.
    inflight_entered = threading.Event()
    inflight_release = threading.Event()

    def slow_fit(req):
        inflight_entered.set()
        assert inflight_release.wait(10.0)
        return {
            "status": "ok",
            "summary": {
                "market": "TW", "decision_time": "2026-12-24T10:00:00Z",
                "paper_only": True, "no_language_model": True,
                "status": "unavailable", "axes": [], "approved": [],
                "config": {}, "proposals": [],
            },
            "prepared": [{"axis_index": 0, "prepared": {"payload": {"strategy_id": "x"}}}],
            "data_notes": {},
            "child_peak_rss_bytes": 1024,
        }, None

    monkeypatch.setattr(module, "_launch_regime_fit", slow_fit)
    inflight_id, inflight_params = _seed_regime_fit_run(module, run_id="rrun-fit-inflight-cancel")
    module._trigger_retrain_execution(inflight_id, inflight_params)
    assert inflight_entered.wait(5.0)
    module.cancel_run(inflight_id)
    inflight_release.set()
    _join_worker(inflight_id, 30.0)
    canceled_run = module.store.get_run(inflight_id)
    assert canceled_run["status"] == "canceled"
    assert "regime_fit" not in canceled_run
