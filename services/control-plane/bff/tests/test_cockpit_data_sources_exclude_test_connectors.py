"""Tests for BFF-COCKPIT-DATA-SOURCES-EXCLUDE-TEST-CONNECTORS-20261202.

Verifies that GET /bff/management/data-sources/summary and
GET /bff/management/data-sources?view=summary exclude connectors marked in stored
connector metadata with `is_real: false` or a non-empty `fixture` value, while:
- reporting `excluded_test_items` in `data.summary`;
- excluding them from `items`, `total_items`, `returned_items`, `degraded_items`, and `page_info`;
- reading only stored connector metadata markers (never provider names or connector IDs);
- reusing the existing single per-source read when v2 list rows omit metadata (zero extra network calls);
- leaving full GET /bff/management/data-sources, /catalog, /{id}, /{id}/runs, and /{id}/receipts unchanged;
- preserving the 30 s summary cache and write-command invalidation;
- verifying the executable read-only acceptance probe fail/pass behavior.
"""
from __future__ import annotations

from collections import Counter
import importlib.util
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from services.control_plane.bff.console_gap import datasources as ds_mod
from services.control_plane.bff.console_gap.datasources import (
    clear_data_sources_summary_cache,
    create_datasources_router,
)
from services.control_plane.bff.core.errors import register_error_handlers
from services.control_plane.bff.management_read_models.router import (
    _default_bff_error,
    _default_extract_identity,
    _default_require_read_role,
    _default_snapshot_meta,
    _utc_now_rfc3339,
)
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.control_plane.bff.source_management_client import SourceManagementClient


OPERATOR_HEADERS = {"Authorization": "Bearer op-cockpit-ds-test:operator,reviewer"}
REPO_ROOT = Path(__file__).resolve().parents[4]
PROBE_PATH = (
    REPO_ROOT
    / "docs"
    / "deployment"
    / "evidence"
    / "BFF-COCKPIT-DATA-SOURCES-EXCLUDE-TEST-CONNECTORS-20261202"
    / "probe_summary_exclusion.py"
)

HOSTED_FIVE_TEST_CONNECTOR_IDS = (
    "conn-dev-product-20260913T040439Z-7935481ca72f49629606e01098c3a54e",
    "dev-paper-us-equity-simulation",
    "hosted-all12-h12-01a11-20261023-9aeb-conn",
    "hosted-all12-h12-01a11-20261026-d834-conn",
    "hosted-all12-h12-claude-20261027-4923-conn",
)


def _load_probe_module() -> Any:
    assert PROBE_PATH.is_file(), f"Missing acceptance probe at {PROBE_PATH}"
    spec = importlib.util.spec_from_file_location("probe_summary_exclusion_under_test", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_v2_source_entry(
    source_id: str,
    *,
    provider: str = "TWSE",
    health_state: str = "healthy",
    lifecycle_state: str = "enabled",
    observed_at: str = "2026-12-02T15:00:00Z",
    connector_metadata: Optional[Mapping[str, Any]] = None,
    embed_observed: bool = False,
    embed_desired: bool = False,
) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Build a realistic v2 (instance, desired, observed) triple matching source_management_import.py."""
    def_id = f"def-{provider.lower().replace(' ', '-')}"
    public_cfg: Dict[str, Any] = {"mode": "external_feed"}
    if connector_metadata is not None:
        public_cfg["connector_metadata"] = dict(connector_metadata)

    # List instance intentionally mirrors DataSourceEntryV2.to_dict(): no connector_metadata on inst.
    inst: Dict[str, Any] = {
        "schema_version": "data_source_entry.v2",
        "data_source_id": source_id,
        "source_instance_id": source_id,
        "connector_id": source_id,
        "definition_id": def_id,
        "display_name": f"{provider} ({source_id})",
        "provider": provider,
        "source_kind": "data_source",
        "source_class": "market_data",
        "lifecycle_state": lifecycle_state,
        "status": health_state,
        "revision": 1,
        "datasets": [{"dataset_id": f"{source_id}_ds", "dataset_class": "market_data"}],
        "markets": ["TW"],
        "updated_at": observed_at,
        "metadata": {
            "source": "legacy_projection",
            "definition_resolution": "exact",
        },
    }
    desired: Dict[str, Any] = {
        "schema_version": "source_desired_state.v1",
        "source_instance_id": source_id,
        "revision": 1,
        "desired_lifecycle": lifecycle_state,
        "definition_id": def_id,
        "definition_deployment_sha": "sha256-test",
        "connector_config": {
            "public": public_cfg,
            "secret_ref_id": None,
        },
        "schedule": {"enabled": lifecycle_state == "enabled", "cadence": "5m", "timezone": "UTC"},
        "limits": {"max_records": 1000, "max_bytes": 10485760, "timeout_seconds": 30},
        "allowed_hosts": [],
        "metadata": {"source": "legacy_projection", "legacy_connector_id": source_id},
    }
    observed: Dict[str, Any] = {
        "schema_version": "source_observed_state.v1",
        "source_instance_id": source_id,
        "desired_revision": 1,
        "observed_revision": 1,
        "reconciliation_status": "converged",
        "effective_lifecycle": lifecycle_state,
        "definition": {"definition_id": def_id, "deployment_sha": "sha256-test", "state": "supported"},
        "credential_state": "not_required",
        "validation_state": "passed",
        "canary_state": "passed",
        "health_state": health_state,
        "freshness": {"status": "stale" if health_state in ("degraded", "stale", "failing") else "fresh"},
        "observed_at": observed_at,
        "reasons": ["stale_feed"] if health_state in ("degraded", "stale", "failing") else [],
    }
    if embed_observed:
        inst["observed"] = dict(observed)
    if embed_desired:
        inst["desired"] = dict(desired)
    return inst, desired, observed


class _FakeV2SourceManagementClient(SourceManagementClient):
    """In-memory v2 SourceManagementClient with deterministic call counters."""

    def __init__(self, entries: List[tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]]) -> None:
        super().__init__(base_url="http://source-ingest.test:8000", service_token="svc-test-token")
        self.calls: Counter[str] = Counter()
        self._sources: List[Dict[str, Any]] = []
        self._details: Dict[str, Dict[str, Any]] = {}
        self._definitions: Dict[str, Dict[str, Any]] = {}
        for inst, desired, observed in entries:
            sid = str(inst["data_source_id"])
            self._sources.append(inst)
            self._details[sid] = {"source": inst, "desired": desired, "observed": observed}
            def_id = str(inst["definition_id"])
            self._definitions.setdefault(
                def_id,
                {
                    "definition_id": def_id,
                    "provider": inst["provider"],
                    "definition_state": "supported",
                    "deployment_sha": "sha256-test",
                },
            )

    def list_sources(
        self,
        *,
        source_kind: Optional[str] = None,
        lifecycle_state: Optional[str] = None,
        include_state: bool = False,
    ) -> Dict[str, Any]:
        self.calls["list_sources"] += 1
        rows = list(self._sources)
        if source_kind:
            rows = [r for r in rows if r.get("source_kind") == source_kind]
        if lifecycle_state:
            rows = [r for r in rows if r.get("lifecycle_state") == lifecycle_state]
        return {"sources": rows, "count": len(rows)}

    def get_source(self, source_instance_id: str) -> Dict[str, Any]:
        self.calls["get_source"] += 1
        return self._details[source_instance_id]

    def list_connector_definitions(self) -> Dict[str, Any]:
        self.calls["list_connector_definitions"] += 1
        defs = list(self._definitions.values())
        return {"definitions": defs, "count": len(defs)}

    def get_connector_definition(self, definition_id: str) -> Dict[str, Any]:
        self.calls["get_connector_definition"] += 1
        return {"definition": self._definitions[definition_id]}

    def list_source_observations(self, source_instance_id: str, *, limit: int = 100) -> Dict[str, Any]:
        self.calls["list_source_observations"] += 1
        return {"observations": [self._details[source_instance_id]["observed"]], "count": 1}

    def list_source_canaries(self, source_instance_id: str, *, limit: int = 100) -> Dict[str, Any]:
        self.calls["list_source_canaries"] += 1
        return {"canaries": [], "count": 0}

    def list_source_receipts(self, source_instance_id: str, *, limit: int = 100) -> Dict[str, Any]:
        self.calls["list_source_receipts"] += 1
        return {"receipts": [], "count": 0}

    def execute_command(self, command_payload: Dict[str, Any], *, idempotency_key: str) -> Dict[str, Any]:
        self.calls["execute_command"] += 1
        return {
            "receipt": {
                "receipt_id": f"rcp-{idempotency_key}",
                "status": "accepted",
                "command_type": command_payload.get("command_type"),
                "source_instance_id": command_payload.get("source_instance_id"),
            }
        }


def _mount_datasources_app(
    *,
    client: Optional[SourceManagementClient] = None,
    legacy_registry: Optional[Dict[str, Any]] = None,
) -> TestClient:
    clear_data_sources_summary_cache()
    store = create_in_memory_read_surface_ports()
    if legacy_registry is not None:
        store.get_source_connector_registry = lambda: legacy_registry
    else:
        store.get_source_connector_registry = lambda: {"source": "missing", "connectors": []}
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(
        create_datasources_router(
            read_surface=store,
            extract_identity=_default_extract_identity,
            require_read_role=_default_require_read_role,
            snapshot_meta=_default_snapshot_meta,
            utc_now=_utc_now_rfc3339,
            get_source_management_client=(lambda: client) if client is not None else None,
            bff_error=_default_bff_error,
        )
    )
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# AC1, AC2, AC3, AC4: v2 registry exclusion + full routes unchanged + zero extra reads
# ---------------------------------------------------------------------------


def test_v2_summary_excludes_is_real_false_and_fixture_while_full_routes_keep_all() -> None:
    """Real connectors plus one is_real=false and one fixture connector:
    summary omits both from items/totals/degraded and reports excluded_test_items=2;
    full list, catalog, detail, runs, and receipts remain unchanged and retain all.
    """
    entries = [
        _make_v2_source_entry("tw-twse-price-history", provider="TWSE", health_state="healthy"),
        _make_v2_source_entry("tw-taifex-chip", provider="TAIFEX", health_state="degraded"),
        _make_v2_source_entry(
            "dev-paper-us-equity-simulation",
            provider="Explicit controlled simulation",
            health_state="stale",
            connector_metadata={"is_real": False, "dev_only": True},
        ),
        _make_v2_source_entry(
            "hosted-all12-h12-01a11-20261023-9aeb-conn",
            provider="L12 deployed E2E controlled source",
            health_state="failing",
            connector_metadata={"fixture": "hosted_all12", "paper_only": True},
        ),
    ]
    fake_client = _FakeV2SourceManagementClient(entries)
    http = _mount_datasources_app(client=fake_client)

    summary_resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert summary_resp.status_code == 200, summary_resp.text
    summary_payload = summary_resp.json()

    items = summary_payload["data"]["items"]
    item_ids = [row["id"] for row in items]
    assert item_ids == ["tw-twse-price-history", "tw-taifex-chip"]
    for row in items:
        assert set(row.keys()) == {"id", "name", "status", "observed_at", "freshness", "reason"}

    summary = summary_payload["data"]["summary"]
    assert summary["total_items"] == 2
    assert summary["returned_items"] == 2
    assert summary["degraded_items"] == 1
    assert summary["excluded_test_items"] == 2
    assert summary["status"] == "ok"
    assert summary["source"] == "service_client"
    assert summary_payload["page_info"]["total"] == 2
    assert summary_payload["page_info"]["returned"] == 2

    # AC3: Zero extra per-source reads beyond the 1 list_sources + 4 get_source already needed.
    assert fake_client.calls["list_sources"] == 1
    assert fake_client.calls["get_source"] == 4
    assert fake_client.calls["list_connector_definitions"] == 0

    # ?view=summary matches /summary and hits the 30 s cache with 0 additional upstream reads.
    view_resp = http.get("/bff/management/data-sources?view=summary", headers=OPERATOR_HEADERS)
    assert view_resp.status_code == 200, view_resp.text
    view_payload = view_resp.json()
    assert view_payload["data"]["items"] == items
    assert view_payload["data"]["summary"] == summary
    assert fake_client.calls["list_sources"] == 1
    assert fake_client.calls["get_source"] == 4

    # AC2: Full GET /bff/management/data-sources still returns all 4 connectors unchanged.
    full_resp = http.get("/bff/management/data-sources", headers=OPERATOR_HEADERS)
    assert full_resp.status_code == 200, full_resp.text
    full_payload = full_resp.json()
    full_items = full_payload["data"]["items"]
    assert len(full_items) == 4
    assert [row["source_instance_id"] for row in full_items] == [
        "tw-twse-price-history",
        "tw-taifex-chip",
        "dev-paper-us-equity-simulation",
        "hosted-all12-h12-01a11-20261023-9aeb-conn",
    ]
    assert full_payload["data"]["summary"] == {
        "total_items": 4,
        "returned_items": 4,
        "status": "ok",
        "source": "service_client",
    }
    assert full_payload["page_info"]["total"] == 4

    # Catalog, detail, runs, and receipts remain accessible for the marked test connectors.
    assert http.get("/bff/management/data-sources/catalog", headers=OPERATOR_HEADERS).status_code == 200
    for marked_id in ("dev-paper-us-equity-simulation", "hosted-all12-h12-01a11-20261023-9aeb-conn"):
        detail_resp = http.get(f"/bff/management/data-sources/{marked_id}", headers=OPERATOR_HEADERS)
        assert detail_resp.status_code == 200, detail_resp.text
        assert detail_resp.json()["data"]["source_instance_id"] == marked_id
        assert http.get(f"/bff/management/data-sources/{marked_id}/runs", headers=OPERATOR_HEADERS).status_code == 200
        assert http.get(f"/bff/management/data-sources/{marked_id}/receipts", headers=OPERATOR_HEADERS).status_code == 200


def test_hosted_39_connector_shape_excludes_exact_five_marked_connectors() -> None:
    """Reproduces the 2026-12-02 hosted dev 39-connector registry (34 real + 5 marked test)."""
    entries: List[tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = [
        _make_v2_source_entry(
            f"real-source-{i:02d}",
            provider="TWSE" if i % 2 == 0 else "FINMIND",
            health_state="stale" if i < 15 else "healthy",
        )
        for i in range(34)
    ]
    entries.extend(
        [
            _make_v2_source_entry(
                "conn-dev-product-20260913T040439Z-7935481ca72f49629606e01098c3a54e",
                provider="Explicit controlled simulation",
                health_state="stale",
                connector_metadata={"is_real": False, "provenance": "simulation"},
            ),
            _make_v2_source_entry(
                "dev-paper-us-equity-simulation",
                provider="Explicit controlled simulation",
                health_state="stale",
                connector_metadata={"is_real": False, "dev_only": True},
            ),
            _make_v2_source_entry(
                "hosted-all12-h12-01a11-20261023-9aeb-conn",
                provider="L12 deployed E2E controlled source",
                health_state="degraded",
                connector_metadata={"fixture": "hosted_all12", "paper_only": True},
            ),
            _make_v2_source_entry(
                "hosted-all12-h12-01a11-20261026-d834-conn",
                provider="L12 deployed E2E controlled source",
                health_state="degraded",
                connector_metadata={"fixture": "hosted_all12", "paper_only": True},
            ),
            _make_v2_source_entry(
                "hosted-all12-h12-claude-20261027-4923-conn",
                provider="L12 deployed E2E controlled source",
                health_state="failing",
                connector_metadata={"fixture": "hosted_all12", "paper_only": True},
            ),
        ]
    )
    fake_client = _FakeV2SourceManagementClient(entries)
    http = _mount_datasources_app(client=fake_client)

    summary_resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert summary_resp.status_code == 200, summary_resp.text
    summary_body = summary_resp.json()
    summary_ids = {row["id"] for row in summary_body["data"]["items"]}

    assert summary_body["data"]["summary"]["total_items"] == 34
    assert summary_body["data"]["summary"]["returned_items"] == 34
    assert summary_body["data"]["summary"]["degraded_items"] == 15
    assert summary_body["data"]["summary"]["excluded_test_items"] == 5
    for test_id in HOSTED_FIVE_TEST_CONNECTOR_IDS:
        assert test_id not in summary_ids

    full_resp = http.get("/bff/management/data-sources", headers=OPERATOR_HEADERS)
    assert full_resp.status_code == 200, full_resp.text
    full_ids = {row["source_instance_id"] for row in full_resp.json()["data"]["items"]}
    assert len(full_ids) == 39
    for test_id in HOSTED_FIVE_TEST_CONNECTOR_IDS:
        assert test_id in full_ids


def test_exclusion_rule_uses_markers_only_never_provider_name_or_id() -> None:
    """AC1/AC4: Connectors with test-like provider names or IDs but NO markers stay included;
    real connectors with is_real=True or empty/null/false fixture are never excluded;
    connectors with ordinary names/IDs that DO carry markers are excluded.
    """
    entries = [
        # Test-like ID and provider, NO markers -> MUST NOT be excluded
        _make_v2_source_entry(
            "hosted-all12-lookalike-without-markers",
            provider="Explicit controlled simulation",
            connector_metadata={"market": "US"},
        ),
        _make_v2_source_entry(
            "dev-paper-lookalike-empty-fixture",
            provider="L12 deployed E2E controlled source",
            connector_metadata={"is_real": True, "fixture": "   "},
        ),
        _make_v2_source_entry(
            "real-explicit-false-fixture",
            provider="TWSE",
            connector_metadata={"is_real": True, "fixture": False},
        ),
        _make_v2_source_entry(
            "real-none-markers",
            provider="TWSE",
            connector_metadata={"is_real": None, "fixture": None},
        ),
        _make_v2_source_entry(
            "real-no-metadata-at-all",
            provider="Yahoo Finance",
            connector_metadata=None,
        ),
        # Ordinary ID and provider, WITH markers -> MUST be excluded
        _make_v2_source_entry(
            "tw-twse-marked-not-real",
            provider="TWSE",
            connector_metadata={"is_real": False},
        ),
        _make_v2_source_entry(
            "tw-mops-marked-fixture",
            provider="MOPS",
            connector_metadata={"fixture": "canary_smoke"},
        ),
    ]
    fake_client = _FakeV2SourceManagementClient(entries)
    http = _mount_datasources_app(client=fake_client)

    resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    kept_ids = [row["id"] for row in body["data"]["items"]]

    assert kept_ids == [
        "hosted-all12-lookalike-without-markers",
        "dev-paper-lookalike-empty-fixture",
        "real-explicit-false-fixture",
        "real-none-markers",
        "real-no-metadata-at-all",
    ]
    assert body["data"]["summary"]["total_items"] == 5
    assert body["data"]["summary"]["excluded_test_items"] == 2


def test_legacy_registry_summary_excludes_marked_connectors_and_full_list_keeps_all() -> None:
    """When serving the legacy connector registry, summary excludes rows whose metadata
    carries is_real=false or a non-empty fixture, while full GET /bff/management/data-sources
    retains every row field for field.
    """
    legacy_rows = [
        {
            "connector_id": "tw-twse-official",
            "provider": "TWSE",
            "status": "enabled",
            "health": "ok",
            "metadata": {"market": "TW"},
            "last_heartbeat_at": "2026-12-02T14:00:00Z",
        },
        {
            "connector_id": "dev-paper-us-equity-simulation",
            "provider": "Explicit controlled simulation",
            "status": "disabled",
            "health": "stale",
            "metadata": {"is_real": False, "dev_only": True},
            "last_heartbeat_at": "2026-11-20T08:00:00Z",
        },
        {
            "connector_id": "hosted-all12-h12-01a11-20261023-9aeb-conn",
            "provider": "L12 deployed E2E controlled source",
            "status": "enabled",
            "health": "degraded",
            "metadata": {"fixture": "hosted_all12", "paper_only": True},
            "last_heartbeat_at": "2026-10-23T08:00:00Z",
        },
    ]
    http = _mount_datasources_app(
        legacy_registry={"source": "service_client", "connectors": legacy_rows},
    )

    summary_resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert summary_resp.status_code == 200, summary_resp.text
    summary_body = summary_resp.json()
    assert [row["id"] for row in summary_body["data"]["items"]] == ["tw-twse-official"]
    assert summary_body["data"]["summary"]["total_items"] == 1
    assert summary_body["data"]["summary"]["returned_items"] == 1
    assert summary_body["data"]["summary"]["degraded_items"] == 0
    assert summary_body["data"]["summary"]["excluded_test_items"] == 2
    assert summary_body["data"]["summary"]["status"] == "ok"

    view_resp = http.get("/bff/management/data-sources?view=summary", headers=OPERATOR_HEADERS)
    assert view_resp.status_code == 200, view_resp.text
    assert view_resp.json()["data"]["summary"] == summary_body["data"]["summary"]

    full_resp = http.get("/bff/management/data-sources", headers=OPERATOR_HEADERS)
    assert full_resp.status_code == 200, full_resp.text
    full_body = full_resp.json()
    assert len(full_body["data"]["items"]) == 3
    assert full_body["data"]["summary"]["total_items"] == 3
    assert "excluded_test_items" not in full_body["data"]["summary"]


def test_summary_pagination_and_cache_invalidation_preserve_excluded_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pagination totals reflect non-excluded connectors, and 30 s cache + write invalidation work."""
    now = [2000.0]
    monkeypatch.setattr(ds_mod._DATA_SOURCES_SUMMARY_CACHE, "clock", lambda: now[0])
    monkeypatch.setenv("PANTHEON_BFF_SOURCE_MANAGEMENT_COMMANDS_ENABLED", "1")

    entries = [
        _make_v2_source_entry("real-a", provider="TWSE", health_state="healthy"),
        _make_v2_source_entry("real-b", provider="TPEX", health_state="degraded"),
        _make_v2_source_entry("real-c", provider="MOPS", health_state="healthy"),
        _make_v2_source_entry(
            "test-sim",
            provider="Explicit controlled simulation",
            health_state="stale",
            connector_metadata={"is_real": False},
        ),
    ]
    fake_client = _FakeV2SourceManagementClient(entries)
    http = _mount_datasources_app(client=fake_client)

    page1 = http.get("/bff/management/data-sources/summary?page_size=2", headers=OPERATOR_HEADERS)
    assert page1.status_code == 200, page1.text
    p1 = page1.json()
    assert [row["id"] for row in p1["data"]["items"]] == ["real-a", "real-b"]
    assert p1["data"]["summary"]["total_items"] == 3
    assert p1["data"]["summary"]["returned_items"] == 2
    assert p1["data"]["summary"]["degraded_items"] == 1
    assert p1["data"]["summary"]["excluded_test_items"] == 1
    assert p1["page_info"]["next_page_token"] == "2"
    assert p1["page_info"]["has_more"] is True

    # Second page hits the same 30 s cache -> zero extra upstream reads
    page2 = http.get("/bff/management/data-sources/summary?page_size=2&page_token=2", headers=OPERATOR_HEADERS)
    assert page2.status_code == 200, page2.text
    p2 = page2.json()
    assert [row["id"] for row in p2["data"]["items"]] == ["real-c"]
    assert p2["data"]["summary"]["total_items"] == 3
    assert p2["data"]["summary"]["returned_items"] == 1
    assert p2["data"]["summary"]["excluded_test_items"] == 1
    assert p2["page_info"]["next_page_token"] is None
    assert fake_client.calls["list_sources"] == 1

    # Cache invalidation via write command forces a fresh read inside the 30 s window
    create_resp = http.post(
        "/bff/management/data-sources",
        headers={**OPERATOR_HEADERS, "Idempotency-Key": "idem-invalidate-summary-1"},
        json={
            "definitionId": "def-twse",
            "sourceInstanceId": "real-d",
            "reason": "test cache invalidation",
        },
    )
    assert create_resp.status_code == 202, create_resp.text
    refreshed = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert refreshed.status_code == 200, refreshed.text
    assert fake_client.calls["list_sources"] == 2


# ---------------------------------------------------------------------------
# AC5: Executable read-only acceptance probe verification
# ---------------------------------------------------------------------------


def test_acceptance_probe_passes_against_fixed_summary_and_fails_on_violations() -> None:
    """Exercises probe_summary_exclusion.py end-to-end over the mounted router and verifies
    every AC5 failure mode exits non-zero / reports passed=False.
    """
    probe = _load_probe_module()
    entries = [
        _make_v2_source_entry("tw-twse-real", provider="TWSE", health_state="healthy"),
        _make_v2_source_entry("tw-mops-real", provider="MOPS", health_state="degraded"),
        _make_v2_source_entry(
            "dev-paper-us-equity-simulation",
            provider="Explicit controlled simulation",
            health_state="stale",
            connector_metadata={"is_real": False, "dev_only": True},
        ),
        _make_v2_source_entry(
            "hosted-all12-h12-01a11-20261023-9aeb-conn",
            provider="L12 deployed E2E controlled source",
            health_state="failing",
            connector_metadata={"fixture": "hosted_all12", "paper_only": True},
        ),
    ]
    fake_client = _FakeV2SourceManagementClient(entries)
    http = _mount_datasources_app(client=fake_client)

    def _fetch(path: str, query: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        resp = http.get(path, params=dict(query or {}), headers=OPERATOR_HEADERS)
        assert resp.status_code == 200, resp.text
        return resp.json()

    report = probe.run_probe(
        base_url="http://bff.local",
        auth_header=OPERATOR_HEADERS["Authorization"],
        page_size=2,
        expect_excluded_ids=[
            "dev-paper-us-equity-simulation",
            "hosted-all12-h12-01a11-20261023-9aeb-conn",
        ],
        fetch=_fetch,
    )
    assert report["passed"] is True, report
    assert report["read_only"] is True
    assert report["full_total"] == 4
    assert report["summary_total"] == 2
    assert report["excluded_test_items"] == 2
    assert report["marked_full_ids"] == [
        "dev-paper-us-equity-simulation",
        "hosted-all12-h12-01a11-20261023-9aeb-conn",
    ]
    assert report["errors"] == []

    # Collect payloads to test the three AC5 failure conditions directly
    full_payload = _fetch("/bff/management/data-sources", {"page_size": 50})
    summary_payload = _fetch("/bff/management/data-sources/summary", {"page_size": 50})
    full_items = full_payload["data"]["items"]
    full_summary = full_payload["data"]["summary"]
    summary_items = summary_payload["data"]["items"]
    summary_obj = summary_payload["data"]["summary"]

    # Failure 1: a marked connector leaks into the summary
    leaked_report = probe.verify_summary_exclusion(
        full_items=full_items,
        full_summary=full_summary,
        summary_items=[*summary_items, {"id": "dev-paper-us-equity-simulation", "name": "sim", "status": "stale"}],
        summary_obj={**summary_obj, "total_items": 3, "excluded_test_items": 1},
    )
    assert leaked_report["passed"] is False
    assert any("marked_connectors_present_in_summary" in e for e in leaked_report["errors"])

    # Failure 2: a marked connector is missing from the full list
    missing_full_items = [row for row in full_items if row["source_instance_id"] != "dev-paper-us-equity-simulation"]
    missing_report = probe.verify_summary_exclusion(
        full_items=missing_full_items,
        full_summary={**full_summary, "total_items": 3},
        summary_items=summary_items,
        summary_obj=summary_obj,
        expect_excluded_ids=["dev-paper-us-equity-simulation", "hosted-all12-h12-01a11-20261023-9aeb-conn"],
    )
    assert missing_report["passed"] is False
    assert any("expected_marked_connectors_missing_from_full" in e for e in missing_report["errors"])

    # Failure 3: summary total + excluded count differs from full list count
    mismatch_report = probe.verify_summary_exclusion(
        full_items=full_items,
        full_summary=full_summary,
        summary_items=summary_items,
        summary_obj={**summary_obj, "excluded_test_items": 1},
    )
    assert mismatch_report["passed"] is False
    assert any("summary_plus_excluded_differs_from_full" in e for e in mismatch_report["errors"])


def test_v2_embedded_observed_and_desired_respects_markers_and_read_budget() -> None:
    """When v2 list instances embed both observed and desired, summary reads zero get_source calls
    and still excludes marked connectors. When observed is embedded without desired, summary reads
    get_source once per source to inspect desired.connector_config.public.connector_metadata.
    """
    embedded_entries = [
        _make_v2_source_entry("real-embedded", embed_observed=True, embed_desired=True),
        _make_v2_source_entry(
            "sim-embedded",
            connector_metadata={"is_real": False},
            embed_observed=True,
            embed_desired=True,
        ),
    ]
    client_embedded = _FakeV2SourceManagementClient(embedded_entries)
    http_embedded = _mount_datasources_app(client=client_embedded)
    resp = http_embedded.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [row["id"] for row in body["data"]["items"]] == ["real-embedded"]
    assert body["data"]["summary"]["excluded_test_items"] == 1
    assert client_embedded.calls["get_source"] == 0

    obs_only_entries = [
        _make_v2_source_entry("real-obs-only", embed_observed=True, embed_desired=False),
        _make_v2_source_entry(
            "fixture-obs-only",
            connector_metadata={"fixture": "hosted_all12"},
            embed_observed=True,
            embed_desired=False,
        ),
    ]
    client_obs_only = _FakeV2SourceManagementClient(obs_only_entries)
    http_obs_only = _mount_datasources_app(client=client_obs_only)
    resp2 = http_obs_only.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert [row["id"] for row in body2["data"]["items"]] == ["real-obs-only"]
    assert body2["data"]["summary"]["excluded_test_items"] == 1
    assert client_obs_only.calls["get_source"] == 2


def test_probe_cli_reads_env_token_and_returns_expected_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verifies probe_summary_exclusion.py CLI resolves operator token from env,
    exits 0 on a passing summary/full pair, and exits non-zero when a marked connector leaks.
    """
    import json

    probe = _load_probe_module()
    monkeypatch.setenv("PANTHEON_OPERATOR_TOKEN", "op-probe-cli:operator")

    entries = [
        _make_v2_source_entry("tw-twse-real", provider="TWSE", health_state="healthy"),
        _make_v2_source_entry(
            "dev-paper-us-equity-simulation",
            provider="Explicit controlled simulation",
            health_state="stale",
            connector_metadata={"is_real": False},
        ),
    ]
    fake_client = _FakeV2SourceManagementClient(entries)
    http = _mount_datasources_app(client=fake_client)

    def _fake_http_get(
        base_url: str,
        path: str,
        query: Optional[Mapping[str, Any]],
        auth_header: str,
        *,
        tenant: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        assert auth_header == "Bearer op-probe-cli:operator"
        resp = http.get(path, params=dict(query or {}), headers={"Authorization": auth_header})
        assert resp.status_code == 200, resp.text
        return resp.json()

    monkeypatch.setattr(probe, "_http_get_json", _fake_http_get)
    exit_code = probe.main(["--base-url", "http://bff.local", "--expect-excluded-ids", "dev-paper-us-equity-simulation"])
    captured = capsys.readouterr()
    assert exit_code == 0, captured.out
    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["full_total"] == 2
    assert payload["summary_total"] == 1
    assert payload["excluded_test_items"] == 1
    assert "op-probe-cli" not in captured.out

    # Now simulate a broken BFF that leaks the marked connector into summary -> must exit non-zero
    def _leaking_http_get(
        base_url: str,
        path: str,
        query: Optional[Mapping[str, Any]],
        auth_header: str,
        *,
        tenant: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        body = _fake_http_get(base_url, path, query, auth_header, tenant=tenant, timeout=timeout)
        if path.endswith("/summary") or (query or {}).get("view") == "summary":
            body["data"]["items"].append({"id": "dev-paper-us-equity-simulation", "name": "sim", "status": "stale"})
            body["data"]["summary"]["total_items"] = 2
            body["data"]["summary"]["excluded_test_items"] = 0
        return body

    monkeypatch.setattr(probe, "_http_get_json", _leaking_http_get)
    fail_exit = probe.main(["--base-url", "http://bff.local"])
    fail_out = capsys.readouterr().out
    assert fail_exit == 1
    assert json.loads(fail_out)["passed"] is False


def test_summary_burst_failure_and_recovery_across_cache_window_never_caches_fabricated_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3 (BFF-DATA-SOURCE-OBSERVATION-AUTHORITY-20261203):
    Exercises a synchronized concurrent summary burst during a single-source 503 failure,
    an explicit failure-not-cached retry inside the 30 s cache window, recovery inside
    the window, a warm burst hit, and post-TTL refresh.
    Verifies fabricated health is never cached, bounded single-flight owner reads and
    existing cap/TTL are preserved, and test-connector exclusion stays intact.
    """
    from concurrent.futures import ThreadPoolExecutor
    import sys
    import threading

    from services.control_plane.bff.source_management_client import SourceManagementClientError

    now = [5000.0]
    monkeypatch.setattr(ds_mod._DATA_SOURCES_SUMMARY_CACHE, "clock", lambda: now[0])

    stale_entry = _make_v2_source_entry("one-stale-source", provider="TWSE", health_state="stale")
    stale_entry[0].pop("status", None)  # Mirror real DataSourceEntryV2.to_dict() without list status
    healthy_entry = _make_v2_source_entry("healthy-sibling", provider="TAIFEX", health_state="healthy")
    test_entry = _make_v2_source_entry(
        "dev-paper-us-equity-simulation",
        provider="Explicit controlled simulation",
        health_state="stale",
        connector_metadata={"is_real": False, "dev_only": True},
    )

    fake_client = _FakeV2SourceManagementClient([stale_entry, healthy_entry, test_entry])

    burst_size = 4
    expected_followers = burst_size - 1
    fail_stale = {"active": True}
    wait_for_followers = {"active": True}
    orig_get_source = fake_client.get_source
    leader_entered = threading.Event()
    all_followers_joined = threading.Event()
    sync_lock = threading.Lock()
    sync_state = {"followers_joined": 0, "leader_waited_ok": False}

    def _controlled_get_source(source_instance_id: str) -> Dict[str, Any]:
        if source_instance_id == "one-stale-source" and fail_stale["active"]:
            fake_client.calls["get_source"] += 1
            if wait_for_followers["active"]:
                leader_entered.set()
                sync_state["leader_waited_ok"] = all_followers_joined.wait(timeout=5.0)
            raise SourceManagementClientError(
                "source detail 503",
                status_code=503,
                error_code="DEPENDENCY_UNAVAILABLE",
            )
        return orig_get_source(source_instance_id)

    fake_client.get_source = _controlled_get_source  # type: ignore[method-assign]

    owner_reads_mod = sys.modules[ds_mod._DATA_SOURCES_SUMMARY_CACHE.__class__.__module__]
    orig_remaining_budget = owner_reads_mod.remaining_management_read_budget

    def _track_follower_join(*args: Any, **kwargs: Any) -> Any:
        # ReadSnapshots.read calls remaining_management_read_budget(30.0) only after a
        # follower has already bound to the leader's in-flight slot (if not leader:).
        if wait_for_followers["active"] and ds_mod._DATA_SOURCES_SUMMARY_CACHE.inflight:
            with sync_lock:
                sync_state["followers_joined"] += 1
                if sync_state["followers_joined"] >= expected_followers:
                    all_followers_joined.set()
        return orig_remaining_budget(*args, **kwargs)

    with _mount_datasources_app(client=fake_client) as http:
        # 1. Fault + 4-request synchronized concurrent burst: hold leader in-flight until
        #    all 3 followers join the same ReadSnapshots flight, then fail with 503.
        #    Single-flights to 1 list_sources + 3 get_source and never caches degraded state.
        with monkeypatch.context() as burst_mp:
            burst_mp.setattr(owner_reads_mod, "remaining_management_read_budget", _track_follower_join)
            with ThreadPoolExecutor(max_workers=burst_size) as pool:
                fault_resps = list(
                    pool.map(
                        lambda _: http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS),
                        range(burst_size),
                    )
                )

        assert leader_entered.is_set(), "leader never entered controlled get_source"
        assert all_followers_joined.is_set(), (
            f"expected {expected_followers} followers to join in-flight read, got {sync_state['followers_joined']}"
        )
        assert sync_state["followers_joined"] == expected_followers
        assert sync_state["leader_waited_ok"] is True

        assert [r.status_code for r in fault_resps] == [200] * burst_size
        for resp in fault_resps:
            body = resp.json()
            assert body["meta"]["status"] == "degraded"
            assert body["data"]["status"] == "degraded"
            assert body["data"]["summary"]["total_items"] == 2
            assert body["data"]["summary"]["degraded_items"] == 1
            assert body["data"]["summary"]["excluded_test_items"] == 1
            by_id = {row["id"]: row for row in body["data"]["items"]}
            assert by_id["one-stale-source"]["status"] == "unavailable"
            assert by_id["one-stale-source"]["freshness"] is None
            assert by_id["one-stale-source"]["reason"] == "source_observation_unavailable"
            assert by_id["healthy-sibling"]["status"] == "healthy"
            assert by_id["healthy-sibling"]["freshness"] == "fresh"
            assert by_id["healthy-sibling"]["reason"] is None

        assert fake_client.calls["list_sources"] == 1
        assert fake_client.calls["get_source"] == 3
        assert fake_client.calls["list_connector_definitions"] == 0
        assert len(ds_mod._DATA_SOURCES_SUMMARY_CACHE.entries) == 0

        # 2. Explicit failure-not-cached retry inside the 30 s window (+1 s, fault still active):
        #    because unavailable observations are never cached, a new request hits the owner again.
        wait_for_followers["active"] = False
        now[0] += 1.0
        retry_resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
        assert retry_resp.status_code == 200, retry_resp.text
        retry_body = retry_resp.json()
        assert retry_body["meta"]["status"] == "degraded"
        assert retry_body["data"]["status"] == "degraded"
        retry_by_id = {row["id"]: row for row in retry_body["data"]["items"]}
        assert retry_by_id["one-stale-source"]["status"] == "unavailable"
        assert retry_by_id["one-stale-source"]["reason"] == "source_observation_unavailable"
        assert retry_by_id["healthy-sibling"]["status"] == "healthy"
        assert retry_by_id["healthy-sibling"]["freshness"] == "fresh"
        assert fake_client.calls["list_sources"] == 2
        assert fake_client.calls["get_source"] == 6
        assert len(ds_mod._DATA_SOURCES_SUMMARY_CACHE.entries) == 0

        # 3. Recovery INSIDE the 30 s cache window (+4 s => +5 s): misses cache and reads actual stale state
        fail_stale["active"] = False
        now[0] += 4.0
        recovered_resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
        assert recovered_resp.status_code == 200, recovered_resp.text
        rec_body = recovered_resp.json()
        assert rec_body["meta"]["status"] == "ok"
        assert rec_body["data"]["summary"]["total_items"] == 2
        assert rec_body["data"]["summary"]["degraded_items"] == 1
        assert rec_body["data"]["summary"]["excluded_test_items"] == 1
        rec_by_id = {row["id"]: row for row in rec_body["data"]["items"]}
        assert rec_by_id["one-stale-source"]["status"] == "stale"
        assert rec_by_id["one-stale-source"]["freshness"] == "stale"
        assert rec_by_id["one-stale-source"]["reason"] == "stale_feed"
        assert rec_by_id["healthy-sibling"]["status"] == "healthy"
        assert rec_by_id["healthy-sibling"]["freshness"] == "fresh"
        assert fake_client.calls["list_sources"] == 3
        assert fake_client.calls["get_source"] == 9

        # Verify existing bounded cache cap/TTL are preserved (zero new cache)
        assert ds_mod._DATA_SOURCES_SUMMARY_CACHE.limit == 16
        assert ds_mod._DATA_SOURCES_SUMMARY_CACHE.bytes_limit == 2 * 1024 * 1024
        assert ds_mod._DATA_SOURCES_SUMMARY_CACHE.ttl == 30.0
        assert len(ds_mod._DATA_SOURCES_SUMMARY_CACHE.entries) == 1

        # 4. Warm burst inside the 30 s window (+10 s): 0 extra owner calls
        now[0] += 10.0
        with ThreadPoolExecutor(max_workers=burst_size) as pool:
            warm_resps = list(
                pool.map(
                    lambda _: http.get("/bff/management/data-sources?view=summary", headers=OPERATOR_HEADERS),
                    range(burst_size),
                )
            )
        assert [r.status_code for r in warm_resps] == [200] * burst_size
        for warm_resp in warm_resps:
            warm_by_id = {row["id"]: row for row in warm_resp.json()["data"]["items"]}
            assert warm_by_id["one-stale-source"]["status"] == "stale"
            assert warm_by_id["healthy-sibling"]["status"] == "healthy"
        assert fake_client.calls["list_sources"] == 3
        assert fake_client.calls["get_source"] == 9

        # 5. After 30 s TTL expiry (+21 s => 31 s since recovery): refreshes from owner
        now[0] += 21.0
        expired_resp = http.get("/bff/management/data-sources/summary", headers=OPERATOR_HEADERS)
        assert expired_resp.status_code == 200, expired_resp.text
        assert fake_client.calls["list_sources"] == 4
        assert fake_client.calls["get_source"] == 12
