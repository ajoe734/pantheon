"""RC2: a repeated bounded FinMind fundamentals refresh must re-register without a contract conflict.

Real runtime, real persona source reconciler, real PREPARE_DATASET_PY payload; the reconciler is the
only writer of the persona_source_reconciliation marker, and the contract check stays strict.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.source_ingestion.api_models import ConfigureConnectorRequest, PersonaSourceProvisioningRequest
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
from services.source_ingestion.connectors.base import ConnectorStatus, SourceConnector, SourceEvidenceError
from services.source_ingestion.persona_source_reconciler import (
    RECONCILIATION_METADATA_KEY,
    chip_profile_provider,
)
from services.source_ingestion.routers.catalog_controller import create_catalog_controller_router
from services.source_ingestion.runtime import SourceIngestionRuntime
from services.source_ingestion.routers.ingest_operations import create_ingest_operations_router

ROOT = Path(__file__).resolve().parents[3]
FUNDAMENTALS = {
    "tw-finmind-monthly-revenue": "tw_monthly_revenue",
    "tw-finmind-quarterly-statements": "tw_financial_statement",
    "tw-finmind-valuation": "tw_valuation_bwibbu",
}
TAIFEX_AND_BROKER = {
    "tw-taifex-futures-options-chip": "taifex_ssf_contracts",
    "tw-finmind-broker-daily-report": "tw_broker_top",
}
CHIP_PROFILES = {
    cid: profile["dataset"]
    for cid, profile in TW_CHIP_REFRESH_PROFILES.items()
    if profile["base"] != "tw-finmind-fundamentals"
}


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "local-test-token")


def _prepare(connector_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    import sys

    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("_deploy_prepare_helper", ROOT / "scripts/test_deploy_nonprod_vm.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    desired, posted = module._prepare_finmind_dataset(3, connector_id=connector_id, dataset=FUNDAMENTALS[connector_id])
    registration = next(item for item in posted if item["path"].endswith("/connectors"))
    return desired, {"connector": registration["connector"], "fetch": registration["fetch"]}


@pytest.fixture(scope="module")
def prepared() -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    import os

    os.environ["FINMIND_API_TOKEN"] = "local-test-token"
    try:
        return {cid: _prepare(cid) for cid in FUNDAMENTALS}
    finally:
        os.environ.pop("FINMIND_API_TOKEN", None)


def _register(rt: SourceIngestionRuntime, payload: dict[str, Any]) -> dict[str, Any]:
    return rt._configure_connector(ConfigureConnectorRequest.model_validate(payload))


def _reconcile(rt: SourceIngestionRuntime, desired: dict[str, Any], connector_id: str) -> None:
    for persona in desired["personas"]:
        result = rt._source_provisioning_reconciler().reconcile_persona(persona)
        for action in result.actions:
            if action.connector_id == connector_id:
                assert action.status != "conflict", action
                assert not getattr(action, "failed_policy_gates", None)


def _stored(rt: SourceIngestionRuntime, connector_id: str) -> dict[str, Any]:
    return rt.connector_store.get_config(connector_id).connector.to_dict()


def test_prepare_payload_no_longer_carries_reconciler_marker_or_approval(prepared) -> None:
    for connector_id, (_, payload) in prepared.items():
        metadata = payload["connector"]["metadata"]
        assert RECONCILIATION_METADATA_KEY not in metadata, connector_id
        assert "approval_status" not in metadata and "approval_authority" not in metadata, connector_id


@pytest.mark.parametrize("connector_id", sorted(FUNDAMENTALS))
@pytest.mark.parametrize("order", ["register_reconcile_register", "reconcile_register_register"])
def test_two_consecutive_refresh_runs_register_in_both_orders(tmp_path, prepared, connector_id, order) -> None:
    desired, payload = prepared[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    if order == "register_reconcile_register":
        _register(rt, payload)
        _reconcile(rt, desired, connector_id)
    else:
        _reconcile(rt, desired, connector_id)
    _register(rt, payload)
    after_first = _stored(rt, connector_id)
    _register(rt, payload)  # second consecutive run
    _reconcile(rt, desired, connector_id)  # and a reconciler pass afterwards
    _register(rt, payload)
    final = _stored(rt, connector_id)
    assert final == after_first
    marker = final["metadata"][RECONCILIATION_METADATA_KEY]
    assert marker["managed_by"] == "persona_source_provisioning_reconciler"
    assert marker["desired_state_sha256"]  # written by the reconciler, not the deploy script
    assert final["metadata"] == rt.manager.get_connector(connector_id).to_dict()["metadata"]


@pytest.mark.parametrize("connector_id", sorted(FUNDAMENTALS))
def test_policy_gates_keep_their_result_across_refresh_and_reconcile(tmp_path, prepared, connector_id) -> None:
    desired, payload = prepared[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    gates: list[dict[str, Any]] = []
    for step in ("register", "reconcile", "register", "reconcile"):
        _register(rt, payload) if step == "register" else _reconcile(rt, desired, connector_id)
        marker = _stored(rt, connector_id)["metadata"].get(RECONCILIATION_METADATA_KEY) or {}
        results = (marker.get("desired_state") or {}).get("policy_gate_results")
        if results:
            gates.append(results)
    assert gates and all(g == gates[0] for g in gates)
    assert gates[0]["require_connector_approved"]["passed"] is True
    assert "approval_status" not in _stored(rt, connector_id)["metadata"]  # nothing forged


def _client(rt: SourceIngestionRuntime) -> TestClient:
    app = FastAPI()
    app.include_router(create_ingest_operations_router(rt))
    return TestClient(app)


def _config_rows(rt: SourceIngestionRuntime, connector_id: str) -> list[dict[str, Any]]:
    return [
        row for line in rt.CONNECTOR_STORE_PATH.read_text().splitlines()
        if (row := json.loads(line)).get("record_id") == connector_id
        and row.get("record_type") == "connector_config"
    ]


@pytest.mark.parametrize("connector_id", sorted(FUNDAMENTALS))
@pytest.mark.parametrize("manager_state", ["warm", "cold", "stale"])
def test_refresh_api_preserves_persisted_marker_without_reconciler(
    tmp_path, prepared, connector_id, manager_state,
) -> None:
    desired, payload = prepared[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _reconcile(rt, desired, connector_id)
    stored = _stored(rt, connector_id)
    assert stored["metadata"]["source_class"] == payload["connector"]["metadata"]["source_class"]
    assert not stored["metadata"].get("tenant_id")
    for run in range(2):
        if manager_state != "warm":
            # The bounded runtime starts from the volume with its steady reconciler stopped.
            rt = SourceIngestionRuntime(data_dir=tmp_path)
            assert rt.manager.get_connector(connector_id) is None
            if manager_state == "stale":
                rt.manager.register_connector(ConfigureConnectorRequest.model_validate(payload).connector.to_domain())
        before = len(_config_rows(rt, connector_id))
        with _client(rt) as client:
            headers = {"Authorization": f"Bearer {rt.controller_token}"}
            response = client.post("/api/source-ingest/connectors", json=payload, headers=headers)
            assert response.status_code == 201, response.text
            assert response.json()["connector"] == stored
            response = client.put(
                f"/api/source-ingest/connectors/{connector_id}/schedule",
                json={"interval_seconds": 86400, "enabled": True}, headers=headers,
            )
            assert response.status_code == 200, response.text
        assert _stored(rt, connector_id) == stored
        assert rt.manager.get_connector(connector_id).to_dict() == stored
        # Only the first bounded fetch differs from the reconciler's fetch; retries are no-ops.
        assert len(_config_rows(rt, connector_id)) - before == (1 if run == 0 else 0)
        assert all(
            RECONCILIATION_METADATA_KEY in row["payload"]["connector"]["metadata"]
            for row in _config_rows(rt, connector_id)
        )


def test_unmanaged_connector_schedule_still_requires_bound_tenant(tmp_path, prepared) -> None:
    _, payload = prepared["tw-finmind-valuation"]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _register(rt, payload)
    with _client(rt) as client:
        response = client.put(
            "/api/source-ingest/connectors/tw-finmind-valuation/schedule",
            json={"interval_seconds": 86400, "enabled": True},
            headers={"Authorization": f"Bearer {rt.controller_token}"},
        )
    assert response.status_code == 403
    assert response.json()["detail"] == {"code": "TENANT_SCOPE_DENIED", "message": "Connector has no bound tenant"}


@pytest.mark.parametrize("connector_id", sorted(FUNDAMENTALS))
def test_historical_contract_without_source_class_is_refused_without_overwrite(tmp_path, prepared, connector_id) -> None:
    from services.source_ingestion.connectors.base import SourceConnector

    desired, payload = prepared[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _reconcile(rt, desired, connector_id)
    config = rt.connector_store.get_config(connector_id)
    historical = config.connector.to_dict()
    historical["metadata"].pop("source_class")
    rt.connector_store.upsert_config(SourceConnector.from_dict(historical), config.fetch)
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    before = rt.CONNECTOR_STORE_PATH.read_bytes()
    with _client(rt) as client:
        headers = {"Authorization": f"Bearer {rt.controller_token}"}
        response = client.post("/api/source-ingest/connectors", json=payload, headers=headers)
        assert response.status_code == 400
        assert "different contract" in response.text
        assert rt.CONNECTOR_STORE_PATH.read_bytes() == before
        assert _stored(rt, connector_id) == historical
        response = client.put(
            f"/api/source-ingest/connectors/{connector_id}/schedule",
            json={"interval_seconds": 86400, "enabled": True}, headers=headers,
        )
        assert response.status_code == 200, response.text


def test_cold_controller_owned_registration_still_requires_controller_authorization(tmp_path, prepared) -> None:
    desired, payload = prepared["tw-finmind-valuation"]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _reconcile(rt, desired, "tw-finmind-valuation")
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    before = rt.CONNECTOR_STORE_PATH.read_bytes()
    with _client(rt) as client:
        response = client.post("/api/source-ingest/connectors", json=payload)
        assert response.status_code == 401
        response = client.put(
            "/api/source-ingest/connectors/tw-finmind-valuation/schedule",
            json={"interval_seconds": 86400, "enabled": True},
        )
        assert response.status_code == 401
    assert rt.CONNECTOR_STORE_PATH.read_bytes() == before


def _set(connector: dict[str, Any], path: str, value: Any) -> None:
    node = connector
    *parents, leaf = path.split(".")
    for part in parents:
        node = node[part]
    node[leaf] = value


# provider, auth, secret reference, licence, rate limit, source metadata and the dataset/endpoint
# facts carried in connector metadata. Each is a real contract difference the check must refuse.
CONTRACT_DIFFERENCES = {
    "provider": "Other Provider",
    "secret_ref_id": "env://OTHER_TOKEN",
    "rate_limit_policy.policy_ref": "source-ingest://policy/other",
    "rate_limit_policy.requests_per_minute": 7,
    "rate_limit_policy.concurrency": 9,
    "auth_policy.auth_scope": ["other:scope"],
    "license_policy.license_scope": "internal",
    "license_policy.redistribution_allowed": True,
    "license_policy.allowed_use": ["research"],
    "source_metadata.owner": "Someone Else",
    "metadata.refresh_profile": {"dataset": "other"},
    "metadata.entitlement_tier": "free",
    "metadata.dataset_catalog": [],
    "metadata.source_class": "other",
}


@pytest.mark.parametrize("with_marker", [False, True])
@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("path", sorted(CONTRACT_DIFFERENCES))
def test_contract_check_still_refuses_real_differences(tmp_path, prepared, path, with_marker, cold) -> None:
    from services.source_ingestion.connectors.base import SourceConnector

    desired, payload = prepared["tw-finmind-valuation"]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _register(rt, payload)
    _reconcile(rt, desired, "tw-finmind-valuation")
    stored = _stored(rt, "tw-finmind-valuation")
    mutated = json.loads(json.dumps(_incoming(payload)))
    _set(mutated, path, CONTRACT_DIFFERENCES[path])
    if with_marker:
        mutated["metadata"][RECONCILIATION_METADATA_KEY] = stored["metadata"][RECONCILIATION_METADATA_KEY]
    if cold:
        rt = SourceIngestionRuntime(data_dir=tmp_path)
        assert rt.manager.get_connector("tw-finmind-valuation") is None
    with pytest.raises(SourceEvidenceError):
        rt._register_or_validate_connector(SourceConnector.from_dict(mutated))
    assert _stored(rt, "tw-finmind-valuation") == stored


def _incoming(payload: dict[str, Any]) -> dict[str, Any]:
    return ConfigureConnectorRequest.model_validate(payload).connector.to_domain().to_dict()


@pytest.mark.parametrize("key", ["definition_id", "refresh_profile", "dataset_catalog"])
def test_contract_check_still_refuses_metadata_differences_through_the_api_payload(tmp_path, prepared, key) -> None:
    desired, payload = prepared["tw-finmind-valuation"]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _register(rt, payload)
    _reconcile(rt, desired, "tw-finmind-valuation")
    mutated = json.loads(json.dumps(payload["connector"]))
    mutated["metadata"][key] = {"changed": True}
    with pytest.raises(SourceEvidenceError, match="different contract"):
        _register(rt, {"connector": mutated, "fetch": payload["fetch"]})


def test_bare_registration_with_extra_metadata_is_still_refused(tmp_path, prepared) -> None:
    desired, payload = prepared["tw-finmind-valuation"]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _register(rt, payload)
    _reconcile(rt, desired, "tw-finmind-valuation")
    forged = json.loads(json.dumps(payload["connector"]))
    forged["metadata"]["approval_status"] = "approved"
    with pytest.raises(SourceEvidenceError, match="different contract"):
        _register(rt, {"connector": forged, "fetch": payload["fetch"]})


# --- TW-REFRESH-TAIFEX-BROKER-PREPARE-PAYLOAD-MARKER-20261203 ---


def _prepare_with_requests(
    connector_id: str, dataset: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    import sys

    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("_deploy_prepare_helper", ROOT / "scripts/test_deploy_nonprod_vm.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    desired, posted = module._prepare_finmind_dataset(3, connector_id=connector_id, dataset=dataset)
    registration = next(item for item in posted if item["path"].endswith("/connectors"))
    return desired, posted, {"connector": registration["connector"], "fetch": registration["fetch"]}


@pytest.fixture(scope="module")
def prepared_taifex_and_broker() -> dict[str, tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]]:
    import os

    os.environ["FINMIND_API_TOKEN"] = "local-test-token"
    try:
        return {cid: _prepare_with_requests(cid, ds) for cid, ds in TAIFEX_AND_BROKER.items()}
    finally:
        os.environ.pop("FINMIND_API_TOKEN", None)


def _full_client(rt: SourceIngestionRuntime) -> TestClient:
    app = FastAPI()
    app.include_router(create_ingest_operations_router(rt))
    app.include_router(create_catalog_controller_router(rt))
    return TestClient(app)


def _run_real_prepare_against_runtime(
    rt: SourceIngestionRuntime,
    connector_id: str,
    dataset: str,
    symbols: str = "2330.TW,2317.TW,0050.TW",
) -> tuple[dict[str, Any], list[tuple[str, str, int]]]:
    """Execute the real PREPARE_DATASET_PY block against a live FastAPI app backed by ``rt``."""
    import contextlib
    import io
    import os
    import sys
    import urllib.error
    import urllib.request

    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    body = script.split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    calls: list[tuple[str, str, int]] = []
    api_base = "http://127.0.0.1:18097"

    class _Resp:
        def __init__(self, status: int, content: bytes) -> None:
            self.status = status
            self._buf = io.BytesIO(content)

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with _full_client(rt) as client:
        real_urlopen = urllib.request.urlopen

        def fake_urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if not url.startswith(api_base):
                return real_urlopen(req, timeout=timeout)
            path = url[len(api_base):]
            method = getattr(req, "get_method", lambda: "GET")()
            headers = dict(req.header_items()) if hasattr(req, "header_items") else {}
            data = req.data if hasattr(req, "data") else None
            resp = client.request(method, path, headers=headers, content=data)
            calls.append((method, path, resp.status_code))
            if resp.status_code >= 400:
                raise urllib.error.HTTPError(
                    url, resp.status_code, resp.reason_phrase, resp.headers, io.BytesIO(resp.content)
                )
            return _Resp(resp.status_code, resp.content)

        old_argv = list(sys.argv)
        old_env = {
            k: os.environ.get(k)
            for k in ("SOURCE_INGEST_API_URL", "SOURCE_INGEST_CONTROLLER_TOKEN", "PANTHEON_REMOTE_DIR")
        }
        buf = io.StringIO()
        urllib.request.urlopen = fake_urlopen
        try:
            os.environ["SOURCE_INGEST_API_URL"] = api_base
            os.environ["SOURCE_INGEST_CONTROLLER_TOKEN"] = rt.controller_token
            os.environ["PANTHEON_REMOTE_DIR"] = str(ROOT)
            sys.argv = ["prepare_dataset.py", connector_id, dataset, symbols]
            with contextlib.redirect_stdout(buf):
                exec(compile(body, "prepare_dataset.py", "exec"), {"__name__": "__main__"})
        finally:
            urllib.request.urlopen = real_urlopen
            sys.argv = old_argv
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    return json.loads(buf.getvalue()), calls


def test_taifex_and_broker_prepare_payloads_carry_no_marker_and_reconcile_first(
    prepared_taifex_and_broker,
) -> None:
    for connector_id, (_, posted, payload) in prepared_taifex_and_broker.items():
        paths = [item["path"] for item in posted]
        assert paths[0].endswith("/persona-source-provisioning/reconcile"), (connector_id, paths)
        assert paths[1].endswith("/connectors"), (connector_id, paths)
        reconcile_req = posted[0]
        assert reconcile_req["dry_run"] is False
        assert reconcile_req["authoritative_snapshot"] is False
        reqs = reconcile_req["persona"]["required_data_sources"]
        assert len(reqs) == 1 and reqs[0]["connector_candidates"] == [connector_id]

        metadata = payload["connector"]["metadata"]
        assert RECONCILIATION_METADATA_KEY not in metadata, connector_id
        if connector_id == "tw-finmind-broker-daily-report":
            assert "approval_status" not in metadata and "approval_authority" not in metadata


@pytest.mark.parametrize("connector_id", sorted(TAIFEX_AND_BROKER))
@pytest.mark.parametrize("order", ["register_reconcile_register", "reconcile_register_register"])
def test_taifex_and_broker_reregister_in_both_orders_without_conflict(
    tmp_path, prepared_taifex_and_broker, connector_id, order,
) -> None:
    desired, _, payload = prepared_taifex_and_broker[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    if order == "register_reconcile_register":
        _register(rt, payload)
        _reconcile(rt, desired, connector_id)
    else:
        _reconcile(rt, desired, connector_id)
    _register(rt, payload)
    after_first = _stored(rt, connector_id)
    _register(rt, payload)
    _reconcile(rt, desired, connector_id)
    _register(rt, payload)
    final = _stored(rt, connector_id)
    assert final == after_first
    marker = final["metadata"][RECONCILIATION_METADATA_KEY]
    assert marker["managed_by"] == "persona_source_provisioning_reconciler"
    assert marker["desired_state_sha256"]
    assert marker["desired_state"]["policy_gate_results"]["require_connector_approved"]["passed"] is True
    if connector_id == "tw-finmind-broker-daily-report":
        assert "approval_status" not in final["metadata"]
        assert "approval_authority" not in final["metadata"]
    assert final["metadata"] == rt.manager.get_connector(connector_id).to_dict()["metadata"]


@pytest.mark.parametrize("connector_id,dataset", sorted(TAIFEX_AND_BROKER.items()))
def test_taifex_and_broker_recover_from_hosted_retired_config_across_two_nightly_cycles(
    tmp_path, prepared_taifex_and_broker, connector_id, dataset,
) -> None:
    """Reproduces hosted run 46995182052 (12/2 23:30Z): persisted config carries the retired
    reconciler marker (status=disabled + retired_by_authoritative_snapshot=True, plus legacy
    deploy-script approval metadata on broker). Two consecutive cold nightly refreshes with
    steady authoritative retirement between them must succeed with zero contract conflict and
    keep the reconciler as sole writer of persona_source_reconciliation."""
    _, _, bare_payload = prepared_taifex_and_broker[connector_id]
    default_desired = json.loads((ROOT / "services/source_ingestion/default_desired_state.json").read_text())

    # Seed the exact pre-fix hosted persisted record (retired by steady authoritative snapshot).
    seed_rt = SourceIngestionRuntime(data_dir=tmp_path)
    legacy_conn = json.loads(json.dumps(bare_payload["connector"]))
    legacy_conn["status"] = ConnectorStatus.DISABLED.value
    legacy_meta = dict(legacy_conn["metadata"])
    if connector_id == "tw-finmind-broker-daily-report":
        legacy_meta["approval_status"] = "approved"
        legacy_meta["approval_authority"] = "code_reviewed_finmind_sponsorpro_connector"
    legacy_meta[RECONCILIATION_METADATA_KEY] = {
        "managed_by": "persona_source_provisioning_reconciler",
        "desired_state": {
            "connector_id": connector_id,
            "provider": "FinMind" if connector_id.startswith("tw-finmind-") else "TAIFEX",
            "dataset": dataset,
            "source_class": "taiwan_chip" if connector_id.startswith("tw-finmind-") else "derivatives_chip",
            "cadence": "daily",
            "schedule_interval_seconds": 86400,
            "priority": 100,
            "enabled": True,
        },
        "retired_by_authoritative_snapshot": True,
    }
    legacy_conn["metadata"] = legacy_meta
    seed_rt.connector_store.upsert_config(SourceConnector.from_dict(legacy_conn), bare_payload["fetch"])
    seed_rt.schedule_config_store.upsert_schedule(connector_id, interval_seconds=86400, enabled=False)

    for night in range(2):
        # Cold bounded runtime (empty process-local manager).
        bounded_rt = SourceIngestionRuntime(data_dir=tmp_path)
        assert bounded_rt.manager.get_connector(connector_id) is None

        desired_out, calls = _run_real_prepare_against_runtime(bounded_rt, connector_id, dataset)
        assert calls == [
            ("POST", "/api/source-ingest/persona-source-provisioning/reconcile", 200),
            ("POST", "/api/source-ingest/connectors", 201),
            ("POST", f"/api/source-ingest/connectors/{connector_id}/schedule", 200),
            ("GET", "/api/source-ingest/frontier", 200),
            ("POST", "/api/source-ingest/active-universe/schedule", 200),
        ], (night, calls)

        stored = _stored(bounded_rt, connector_id)
        assert stored["status"] == ConnectorStatus.ENABLED.value
        marker = stored["metadata"][RECONCILIATION_METADATA_KEY]
        assert marker["managed_by"] == "persona_source_provisioning_reconciler"
        assert marker["desired_state_sha256"]
        assert "retired_by_authoritative_snapshot" not in marker
        assert marker["desired_state"]["policy_gate_results"]["require_connector_approved"]["passed"] is True
        if connector_id == "tw-finmind-broker-daily-report":
            assert "approval_status" not in stored["metadata"]
            assert "approval_authority" not in stored["metadata"]
        assert bounded_rt.schedule_config_store.get_schedule(connector_id).enabled is True
        frontier = [f for f in bounded_rt.store.list_frontier() if f.connector_id == connector_id]
        assert frontier, f"expected enqueued frontier item on night {night}"

        # Bounded scheduler authoritative reconcile with emitted desired_state.json succeeds cleanly.
        bounded_reconcile = bounded_rt.reconcile_persona_source_provisioning(
            PersonaSourceProvisioningRequest(
                personas=desired_out["personas"],
                dry_run=False,
                authoritative_snapshot=True,
                desired_state_sha256=bounded_rt._desired_state_digest(desired_out["personas"]),
            ),
            authorization=f"Bearer {bounded_rt.controller_token}",
        )
        assert bounded_reconcile["summary"]["conflicts"] == 0
        assert bounded_reconcile["summary"]["unsupported"] == 0
        if connector_id == "tw-finmind-broker-daily-report":
            assert bounded_rt.connector_store.get_config(connector_id).fetch["max_records"] == 1000

        # Steady restore: authoritative snapshot without TAIFEX SSF / broker retires the connector.
        steady_rt = SourceIngestionRuntime(data_dir=tmp_path)
        steady_reconcile = steady_rt.reconcile_persona_source_provisioning(
            PersonaSourceProvisioningRequest(
                personas=default_desired["personas"],
                dry_run=False,
                authoritative_snapshot=True,
                desired_state_sha256=steady_rt._desired_state_digest(default_desired["personas"]),
            ),
            authorization=f"Bearer {steady_rt.controller_token}",
        )
        assert steady_reconcile["summary"]["conflicts"] == 0
        retired = _stored(steady_rt, connector_id)
        assert retired["status"] == ConnectorStatus.DISABLED.value
        assert retired["metadata"][RECONCILIATION_METADATA_KEY]["retired_by_authoritative_snapshot"] is True

    # Zero unmarked connector_config writes across both nights.
    final_rt = SourceIngestionRuntime(data_dir=tmp_path)
    assert all(
        RECONCILIATION_METADATA_KEY in row["payload"]["connector"]["metadata"]
        for row in _config_rows(final_rt, connector_id)
    )


@pytest.mark.parametrize("connector_id", sorted(CHIP_PROFILES))
@pytest.mark.parametrize("cold", [False, True])
def test_all_taifex_and_official_chip_profiles_reregister_bare_against_persisted_reconciler_config(
    tmp_path, connector_id, cold,
) -> None:
    default_desired = json.loads((ROOT / "services/source_ingestion/default_desired_state.json").read_text())
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _reconcile(rt, default_desired, connector_id)
    stored = _stored(rt, connector_id)
    assert RECONCILIATION_METADATA_KEY in stored["metadata"]

    provider = chip_profile_provider(connector_id)
    bare_conn = provider.connector().to_dict()
    bare_conn.pop("schema_version", None)
    assert RECONCILIATION_METADATA_KEY not in bare_conn["metadata"]
    bare_payload = {"connector": bare_conn, "fetch": dict(provider.fetch_config())}

    if cold:
        rt = SourceIngestionRuntime(data_dir=tmp_path)
        assert rt.manager.get_connector(connector_id) is None

    with _client(rt) as client:
        headers = {"Authorization": f"Bearer {rt.controller_token}"}
        response = client.post("/api/source-ingest/connectors", json=bare_payload, headers=headers)
        assert response.status_code == 201, response.text
        assert response.json()["connector"] == stored

        mutated = json.loads(json.dumps(bare_conn))
        mutated["provider"] = "Other Provider"
        rejected = client.post(
            "/api/source-ingest/connectors",
            json={"connector": mutated, "fetch": bare_payload["fetch"]},
            headers=headers,
        )
        assert rejected.status_code == 400
        assert "different contract" in rejected.text
    assert _stored(rt, connector_id) == stored


@pytest.mark.parametrize("connector_id", sorted(TAIFEX_AND_BROKER))
@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize(
    "path,value",
    [
        ("provider", "Other Provider"),
        ("license_policy.redistribution_allowed", True),
        ("rate_limit_policy.requests_per_minute", 7),
        ("metadata.source_class", "other"),
    ],
)
def test_taifex_and_broker_contract_check_still_refuses_real_differences(
    tmp_path, prepared_taifex_and_broker, connector_id, cold, path, value,
) -> None:
    desired, _, payload = prepared_taifex_and_broker[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _reconcile(rt, desired, connector_id)
    stored = _stored(rt, connector_id)
    mutated = json.loads(json.dumps(_incoming(payload)))
    _set(mutated, path, value)
    if cold:
        rt = SourceIngestionRuntime(data_dir=tmp_path)
        assert rt.manager.get_connector(connector_id) is None
    with pytest.raises(SourceEvidenceError, match="different contract"):
        rt._register_or_validate_connector(SourceConnector.from_dict(mutated))
    assert _stored(rt, connector_id) == stored


def test_broker_bare_registration_with_forged_approval_metadata_is_refused(
    tmp_path, prepared_taifex_and_broker,
) -> None:
    desired, _, payload = prepared_taifex_and_broker["tw-finmind-broker-daily-report"]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    _reconcile(rt, desired, "tw-finmind-broker-daily-report")
    forged = json.loads(json.dumps(payload["connector"]))
    forged["metadata"]["approval_status"] = "approved"
    with pytest.raises(SourceEvidenceError, match="different contract"):
        _register(rt, {"connector": forged, "fetch": payload["fetch"]})


@pytest.mark.parametrize("connector_id,dataset", sorted(TAIFEX_AND_BROKER.items()))
def test_prepare_fails_closed_when_operator_owned_connector_has_different_contract(
    tmp_path, prepared_taifex_and_broker, connector_id, dataset,
) -> None:
    _, _, payload = prepared_taifex_and_broker[connector_id]
    rt = SourceIngestionRuntime(data_dir=tmp_path)
    operator_conn = json.loads(json.dumps(payload["connector"]))
    operator_conn["metadata"]["operator_override"] = "retain"
    rt.connector_store.upsert_config(SourceConnector.from_dict(operator_conn), payload["fetch"])
    before = _stored(rt, connector_id)
    with pytest.raises(SystemExit, match="did not converge"):
        _run_real_prepare_against_runtime(rt, connector_id, dataset)
    assert _stored(rt, connector_id) == before
