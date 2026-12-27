from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from services.control_plane.bff.auth import policy as auth_policy
from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware
from services.control_plane.bff.models import ErrorCode
from services.control_plane.bff.runtime.router import create_runtime_router
from services.control_plane.bff.ports import (
    PersonaCapitalRuntimeDomainPort,
    ReadSurfacePorts,
    RuntimePort,
    create_in_memory_read_surface_ports,
)


HEADERS = {"Authorization": "Bearer rt-003-operator:operator"}


class RuntimesTestReadPorts(ReadSurfacePorts):
    def __init__(self, runtime_bindings: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self._runtime_bindings = runtime_bindings

    @staticmethod
    def _project(raw: dict[str, Any]) -> dict[str, Any]:
        binding_id = raw.get("binding_id") or raw.get("id")
        deployment_mode = raw.get("deployment_mode") or raw.get("deployment_stage")
        deployment_stage = raw.get("deployment_stage") or raw.get("deployment_mode")
        projected = dict(raw)
        projected["id"] = binding_id
        projected["binding_id"] = binding_id
        projected["runtime_binding_id"] = raw.get("runtime_binding_id") or binding_id
        projected["runtime_id"] = raw.get("runtime_id") or binding_id
        projected["deployment_mode"] = deployment_mode
        projected["deployment_stage"] = deployment_stage
        return projected

    def dataset_source(self, dataset: str, **kwargs: Any) -> str:
        if self._runtime_bindings is not None:
            return "canonical"
        return "missing"

    def dataset_surface_status(self, dataset: str, *, snapshot_at: str, **kwargs: Any) -> dict[str, Any]:
        if self._runtime_bindings is not None:
            return {
                "status": "ok",
                "source": "canonical",
                "snapshot_at": snapshot_at,
                "freshness": "fresh",
                "observed_time": snapshot_at,
                "coverage": 1.0,
                "missing_bindings": False,
            }
        return {
            "status": "unavailable",
            "source": "missing",
            "snapshot_at": snapshot_at,
            "freshness": "unavailable",
            "observed_time": snapshot_at,
            "coverage": 0.0,
            "missing_bindings": True,
        }

    def list_runtime_bindings(
        self,
        status: str | None = None,
        deployment_stage: str | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if self._runtime_bindings is None:
            return []
        items = [self._project(item) for item in self._runtime_bindings]
        if status:
            items = [item for item in items if str(item.get("status") or "").lower() == status.lower()]
        if deployment_stage:
            items = [
                item
                for item in items
                if str(item.get("deployment_stage") or item.get("deployment_mode") or "").lower()
                == deployment_stage.lower()
            ]
        return items

    def get_runtime_binding(self, binding_id: str | None) -> dict[str, Any] | None:
        if self._runtime_bindings is None or not binding_id:
            return None
        target = str(binding_id).strip()
        record = next(
            (
                r
                for r in self._runtime_bindings
                if str(r.get("id") or "").strip() == target
                or str(r.get("binding_id") or "").strip() == target
                or str(r.get("runtime_binding_id") or "").strip() == target
            ),
            None,
        )
        return self._project(record) if record else None


@contextmanager
def _isolated_runtime_bff(
    runtime_bindings: list[dict[str, Any]] | None,
) -> Iterator[TestClient]:
    store = RuntimesTestReadPorts(runtime_bindings)

    def _utc_now() -> str:
        return "2026-05-16T06:00:00Z"

    def _dataset_surface_status(dataset: str, *, snapshot_at: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return store.dataset_surface_status(dataset, snapshot_at=snapshot_at or _utc_now(), **kwargs)

    def _read_surface_meta(
        dataset: str,
        surface_key: str,
        *,
        snapshot_at: str | None = None,
        surface: dict[str, Any] | None = None,
        total: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "snapshot_at": snapshot_at or _utc_now(),
            "surfaces": {surface_key: surface or _dataset_surface_status(dataset, snapshot_at=snapshot_at)},
        }
        if total is not None:
            meta["total"] = total
        return meta

    def _snapshot_meta(snapshot_at: str) -> dict[str, Any]:
        return {"snapshot_at": snapshot_at}

    def _page_slice(items: list, page_token: str | None, page_size: int) -> tuple[list, str | None]:
        return items[:page_size], None

    def _raise_if_read_surface_unavailable(surface: dict[str, Any], *, label: str) -> None:
        if surface.get("status") == "unavailable":
            raise auth_policy.bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                f"{label} read surface unavailable",
                str(surface.get("message") or surface.get("note") or f"{label} downstream read source is unavailable."),
                precondition_failed="read_surface_unavailable",
                suggestion="Verify the owning service URL and health before retrying this read.",
            )

    router = create_runtime_router(
        read_surface=store,
        dependencies={
            "_extract_identity": auth_policy.extract_identity,
            "_require_read_role": auth_policy.require_read_role,
            "utc_now": _utc_now,
            "_dataset_surface_status": _dataset_surface_status,
            "_read_surface_meta": _read_surface_meta,
            "_snapshot_meta": _snapshot_meta,
            "_page_slice": _page_slice,
            "_meta_staleness": lambda: None,
            "_bff_error": auth_policy.bff_error,
            "_raise_if_read_surface_unavailable": _raise_if_read_surface_unavailable,
        },
    )
    app = FastAPI()
    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Any, exc: HTTPException) -> JSONResponse:
        content = exc.detail if isinstance(exc.detail, (dict, list)) else {"detail": exc.detail}
        return JSONResponse(status_code=exc.status_code, content=content)

    app.include_router(router)
    yield TestClient(app, raise_server_exceptions=False)


@contextmanager
def _real_port_runtime_bff(
    runtime_bindings_provider: Callable[[], list[dict[str, Any]]] | None,
    *,
    drift_reader: Callable[[str | None, str | None], dict[str, Any] | None] | None = None,
    reconciliation_drift_reads: Any | None = None,
    extract_identity: Callable[[str | None], Any] | None = None,
) -> Iterator[tuple[TestClient, ReadSurfacePorts]]:
    runtime_port = (
        RuntimePort(runtime_bindings_provider=runtime_bindings_provider)
        if runtime_bindings_provider is not None
        else RuntimePort()
    )
    pcr = PersonaCapitalRuntimeDomainPort(runtime_port=runtime_port)
    drift_port = reconciliation_drift_reads
    if drift_port is None and drift_reader is not None:
        class _DriftPort:
            def get_surface_status(self) -> str:
                return "service"

            def get_paper_live_drift_report(self, *, binding_id: str | None = None, runtime_id: str | None = None) -> dict[str, Any] | None:
                return drift_reader(binding_id, runtime_id)

        drift_port = _DriftPort()

    ports = ReadSurfacePorts(
        persona_capital_runtime=pcr,
        reconciliation_drift_reads=drift_port,
    )

    def _utc_now() -> str:
        return "2026-12-26T19:00:00Z"

    def _dataset_surface_status(
        dataset: str,
        *,
        snapshot_at: str | None = None,
        has_data: bool | None = None,
        missing_message: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        src = ports.dataset_source(dataset)
        status = "unavailable" if src in ("missing", "unavailable") or has_data is False else "ok"
        res = {
            "status": status,
            "source": src,
            "snapshot_at": snapshot_at or _utc_now(),
        }
        if missing_message and has_data is False:
            res["message"] = missing_message
        return res

    def _read_surface_meta(
        dataset: str,
        surface_key: str,
        *,
        snapshot_at: str | None = None,
        surface: dict[str, Any] | None = None,
        total: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "snapshot_at": snapshot_at or _utc_now(),
            "surfaces": {surface_key: surface or _dataset_surface_status(dataset, snapshot_at=snapshot_at)},
        }
        if total is not None:
            meta["total"] = total
        return meta

    def _aggregate_group_surface(
        key: str,
        surfaces: list[dict[str, Any]],
        *,
        snapshot_at: str | None = None,
        unavailable_message: str | None = None,
        degraded_message: str | None = None,
    ) -> dict[str, Any]:
        statuses = [s.get("status", "ok") for s in surfaces]
        if all(s == "ok" for s in statuses):
            return {"status": "ok", "source": "bff_composed"}
        if all(s == "unavailable" for s in statuses):
            return {"status": "unavailable", "source": "bff_composed", "message": unavailable_message}
        return {"status": "degraded", "source": "bff_composed", "message": degraded_message}

    def _raise_if_read_surface_unavailable(surface: dict[str, Any], *, label: str) -> None:
        if surface.get("status") == "unavailable":
            raise auth_policy.bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                f"{label} read surface unavailable",
                str(surface.get("message") or surface.get("note") or f"{label} downstream read source is unavailable."),
                precondition_failed="read_surface_unavailable",
                suggestion="Verify the owning service URL and health before retrying this read.",
            )

    router = create_runtime_router(
        read_surface=ports,
        dependencies={
            "_extract_identity": extract_identity or auth_policy.extract_identity,
            "_require_read_role": auth_policy.require_read_role,
            "utc_now": _utc_now,
            "_dataset_surface_status": _dataset_surface_status,
            "_read_surface_meta": _read_surface_meta,
            "_aggregate_group_surface": _aggregate_group_surface,
            "_snapshot_meta": lambda s: {"snapshot_at": s},
            "_page_slice": lambda items, tok, size: (items[:size], None),
            "_meta_staleness": lambda: None,
            "_bff_error": auth_policy.bff_error,
            "_raise_if_read_surface_unavailable": _raise_if_read_surface_unavailable,
            "_alert_target_ref": lambda surface_id, label, href, target_id=None: {
                "surface_id": surface_id,
                "label": label,
                "href": href,
                **({"target_id": target_id} if target_id else {}),
            },
            "_deployment_review_href": lambda p: f"/operator/deployment-review?plan={p}",
            "_incident_detail_href": lambda i: f"/operator/incidents/{i}",
            "_GOVERNANCE_APPROVAL_QUEUE_ROUTE": "/governance-approval-queue",
        },
    )
    app = FastAPI()
    app.add_middleware(OwnerReadContextMiddleware)

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Any, exc: HTTPException) -> JSONResponse:
        content = exc.detail if isinstance(exc.detail, (dict, list)) else {"detail": exc.detail}
        return JSONResponse(status_code=exc.status_code, content=content)

    app.include_router(router)
    yield TestClient(app, raise_server_exceptions=False), ports


def _runtime_records() -> list[dict[str, Any]]:
    return [
        {
            "binding_id": "rb-rt003-paper-001",
            "runtime_id": "runtime-rt003-paper-001",
            "capital_pool_id": "pool-rt003-paper",
            "artifact_id": "artifact-rt003-paper",
            "artifact_version": "1.2.3",
            "deployment_mode": "paper",
            "effective_at": "2026-05-16T05:40:00Z",
            "status": "active",
            "plan_id": "plan-rt003-paper",
            "persona_capital_binding_id": "pcb-rt003-paper",
            "metadata": {
                "engine_bridge_repo": "ajoe734/pantheon-lean",
                "engine_bridge_commit": "rt003abc",
            },
        },
        {
            "binding_id": "rb-rt003-paused-001",
            "runtime_id": "runtime-rt003-paused-001",
            "capital_pool_id": "pool-rt003-paper",
            "artifact_id": "artifact-rt003-paused",
            "artifact_version": "1.2.0",
            "deployment_mode": "paper",
            "effective_at": "2026-05-16T05:00:00Z",
            "status": "paused",
            "plan_id": "plan-rt003-paused",
            "persona_capital_binding_id": "pcb-rt003-paper",
        },
    ]


def test_bff_runtimes_list_filters_canonical_runtime_bindings_without_local_fallback() -> None:
    with _isolated_runtime_bff(_runtime_records()) as client:
        response = client.get(
            "/bff/runtimes?status=active&deployment_stage=paper",
            headers=HEADERS,
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["meta"]["surfaces"]["runtimes"]["source"] == "canonical"
    assert payload["meta"]["total"] == 1
    assert payload["page_info"] == {"next_page_token": None}
    assert len(payload["items"]) == 1
    runtime = payload["items"][0]
    assert runtime["id"] == "rb-rt003-paper-001"
    assert runtime["binding_id"] == "rb-rt003-paper-001"
    assert runtime["runtime_binding_id"] == "rb-rt003-paper-001"
    assert runtime["runtime_id"] == "runtime-rt003-paper-001"
    assert runtime["deployment_stage"] == "paper"
    assert runtime["deployment_mode"] == "paper"
    assert runtime["artifact_id"] == "artifact-rt003-paper"
    assert runtime["metadata"]["engine_bridge_commit"] == "rt003abc"


def test_bff_runtime_detail_resolves_runtime_id_and_binding_id() -> None:
    with _isolated_runtime_bff(_runtime_records()) as client:
        by_runtime_id = client.get("/bff/runtimes/runtime-rt003-paper-001", headers=HEADERS)
        by_binding_id = client.get("/bff/runtimes/rb-rt003-paper-001", headers=HEADERS)

    assert by_runtime_id.status_code == 200, by_runtime_id.text
    runtime_payload = by_runtime_id.json()
    assert runtime_payload["meta"]["surfaces"]["runtime"]["source"] == "canonical"
    assert runtime_payload["data"]["binding_id"] == "rb-rt003-paper-001"
    assert runtime_payload["data"]["effective_at"] == "2026-05-16T05:40:00Z"

    assert by_binding_id.status_code == 200, by_binding_id.text
    assert by_binding_id.json()["data"]["runtime_id"] == "runtime-rt003-paper-001"


def test_bff_runtime_detail_reports_downstream_unavailable_when_runtime_store_missing() -> None:
    with _isolated_runtime_bff(None) as client:
        list_response = client.get("/bff/runtimes", headers=HEADERS)
        detail_response = client.get("/bff/runtimes/runtime-missing", headers=HEADERS)

    assert list_response.status_code == 200, list_response.text
    assert list_response.json()["items"] == []
    assert list_response.json()["meta"]["surfaces"]["runtimes"]["status"] == "unavailable"

    assert detail_response.status_code == 503, detail_response.text
    assert detail_response.json()["error"]["code"] == "DEPENDENCY_UNAVAILABLE"


def test_bff_runtimes_list_and_detail_carry_display_names_resolved_by_bff() -> None:
    from services.control_plane.bff.core.display_names import configure_display_name_source

    class _Names:
        def __init__(self) -> None:
            self.persona_reads = 0
            self.strategy_reads = 0

        def list_personas(self):
            self.persona_reads += 1
            return [{"persona_id": "persona-rt003", "display_name": "RT Persona"}]

        def get_strategy_labels(self):
            self.strategy_reads += 1
            return {"strategy-rt003": {"title": "RT Strategy"}}

    names = _Names()
    records = [
        {**r, "persona_id": "persona-rt003", "strategy_id": "strategy-rt003"}
        for r in _runtime_records()
    ]
    configure_display_name_source(names)
    try:
        with _isolated_runtime_bff(records) as client:
            listing = client.get("/bff/runtimes", headers=HEADERS)
            detail = client.get("/bff/runtimes/runtime-rt003-paper-001", headers=HEADERS)
    finally:
        configure_display_name_source(None)

    assert listing.status_code == 200, listing.text
    for row in listing.json()["items"]:
        assert row["persona_id"] == "persona-rt003"  # additive: id kept
        assert row["persona_display_name"] == "RT Persona"
        assert row["strategy_display_name"] == "RT Strategy"
    assert detail.json()["data"]["persona_display_name"] == "RT Persona"
    # one directory read per request for each of the two requests
    assert names.persona_reads <= 2 and names.strategy_reads <= 2


def _make_history_records(
    *,
    runtime_id: str = "rt-envelope-001",
    retired_count: int = 4,
    current_status: str = "active",
    tenant_id: str = "tenant-a",
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for i in range(1, retired_count + 1):
        records.append(
            {
                "binding_id": f"rb-retired-v{i}",
                "runtime_binding_id": f"rb-retired-v{i}",
                "runtime_id": runtime_id,
                "capital_pool_id": "pool-001",
                "artifact_id": f"artifact-v{i}",
                "artifact_version": f"1.{i - 1}.0",
                "deployment_mode": "paper",
                "deployment_stage": "paper",
                "status": "retired",
                "effective_at": f"2026-12-0{i}T01:00:00Z",
                "retired_at": f"2026-12-0{i}T02:00:00Z",
                "plan_id": f"plan-v{i}",
                "metadata": {"tenant_id": tenant_id},
            }
        )
    v = retired_count + 1
    records.append(
        {
            "binding_id": f"rb-current-v{v}",
            "runtime_binding_id": f"rb-current-v{v}",
            "runtime_id": runtime_id,
            "capital_pool_id": "pool-001",
            "artifact_id": f"artifact-v{v}",
            "artifact_version": f"1.{v - 1}.0",
            "deployment_mode": "paper",
            "deployment_stage": "paper",
            "status": current_status,
            "effective_at": f"2026-12-0{v}T01:00:00Z",
            "plan_id": f"plan-v{v}",
            "metadata": {"tenant_id": tenant_id},
        }
    )
    return records


def _order_variant(records: list[dict[str, Any]], order: str) -> list[dict[str, Any]]:
    if order == "forward":
        return list(records)
    if order == "reverse":
        return list(reversed(records))
    if order == "interleaved":
        mid = len(records) // 2
        current = records[-1]
        retired = records[:-1]
        return retired[:mid] + [current] + retired[mid:]
    raise ValueError(order)


@pytest.mark.parametrize("retired_count", [3, 4])
@pytest.mark.parametrize("order", ["forward", "reverse", "interleaved"])
@pytest.mark.parametrize("current_status", ["active", "paused", "pending_pause"])
def test_rt03_and_bff_detail_select_unique_current_binding_across_permutations(
    monkeypatch: pytest.MonkeyPatch,
    retired_count: int,
    order: str,
    current_status: str,
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    expected_id = f"rb-current-v{retired_count + 1}"
    expected_ver = f"1.{retired_count}.0"
    ordered = _order_variant(
        _make_history_records(retired_count=retired_count, current_status=current_status),
        order,
    )
    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}

    with _real_port_runtime_bff(lambda: ordered) as (client, ports):
        rt01 = client.get("/api/v1/runtime-bindings?deployment_mode=paper", headers=headers)
        rt03 = client.get("/api/v1/runtimes/rt-envelope-001/status", headers=headers)
        detail = client.get("/bff/runtimes/rt-envelope-001", headers=headers)
        by_historical_rt02 = client.get("/api/v1/runtime-bindings/rb-retired-v1", headers=headers)
        by_historical_bff = client.get("/bff/runtimes/rb-retired-v1", headers=headers)
        resolution = ports.resolve_current_runtime_binding("rt-envelope-001", tenant_id="tenant-a")
        direct = ports.get_runtime_binding_by_runtime_id("rt-envelope-001")

    assert rt01.status_code == 200, rt01.text
    assert len(rt01.json()["data"]) == retired_count + 1

    assert rt03.status_code == 200, rt03.text
    assert detail.status_code == 200, detail.text
    rt03_data = rt03.json()["data"]
    detail_data = detail.json()["data"]
    assert rt03_data["binding_id"] == expected_id
    assert rt03_data["status"] == current_status
    assert rt03_data["artifact_version"] == expected_ver
    assert detail_data["binding_id"] == expected_id
    assert detail_data["status"] == current_status
    assert detail_data["artifact_version"] == expected_ver
    assert resolution.status == "found"
    assert resolution.binding is not None and resolution.binding["binding_id"] == expected_id
    # Legacy first-match port method remains unchanged for command/incident callers.
    assert direct is not None and direct["binding_id"] == ordered[0]["binding_id"]

    # Historical lookups by binding_id remain available.
    assert by_historical_rt02.status_code == 200, by_historical_rt02.text
    assert by_historical_rt02.json()["data"]["binding_id"] == "rb-retired-v1"
    assert by_historical_rt02.json()["data"]["status"] == "retired"
    assert by_historical_bff.status_code == 200, by_historical_bff.text
    assert by_historical_bff.json()["data"]["binding_id"] == "rb-retired-v1"
    assert by_historical_bff.json()["data"]["status"] == "retired"


def test_all_retired_or_failed_returns_404_never_first_retired_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    records = [
        {
            "binding_id": "rt-all-retired",  # even when binding_id == runtime_id
            "runtime_id": "rt-all-retired",
            "status": "retired",
            "retired_at": "2026-12-01T02:00:00Z",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-failed-v2",
            "runtime_id": "rt-all-retired",
            "status": "failed",
            "retired_at": "2026-12-02T02:00:00Z",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-ended-v3",
            "runtime_id": "rt-all-retired",
            "status": "active",
            "retired_at": "2026-12-03T02:00:00Z",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
    ]
    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}

    with _real_port_runtime_bff(lambda: records) as (client, ports):
        rt03 = client.get("/api/v1/runtimes/rt-all-retired/status", headers=headers)
        detail = client.get("/bff/runtimes/rt-all-retired", headers=headers)
        hist_rt02 = client.get("/api/v1/runtime-bindings/rb-failed-v2", headers=headers)
        hist_bff = client.get("/bff/runtimes/rb-failed-v2", headers=headers)
        direct = ports.get_runtime_binding_by_runtime_id("rt-all-retired")
        resolution = ports.resolve_current_runtime_binding("rt-all-retired", tenant_id="tenant-a")

    assert rt03.status_code == 404, rt03.text
    assert rt03.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert rt03.json()["error"]["details"]["precondition_failed"] == "no_current_runtime_binding"
    assert detail.status_code == 404, detail.text
    assert detail.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert detail.json()["error"]["details"]["precondition_failed"] == "no_current_runtime_binding"
    # Legacy first-match port method remains unchanged for command/incident callers.
    assert direct is not None and direct["binding_id"] == "rt-all-retired"
    assert resolution.status == "no_current_binding"
    assert resolution.historical_count == 3

    # Historical binding_id lookup remains intact even when no current binding exists.
    assert hist_rt02.status_code == 200, hist_rt02.text
    assert hist_rt02.json()["data"]["binding_id"] == "rb-failed-v2"
    assert hist_bff.status_code == 200, hist_bff.text
    assert hist_bff.json()["data"]["binding_id"] == "rb-failed-v2"


@pytest.mark.parametrize("statuses", [("active", "active"), ("active", "paused")])
def test_multiple_current_bindings_return_409_conflict_and_preserve_legacy_port(
    monkeypatch: pytest.MonkeyPatch,
    statuses: tuple[str, str],
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    records = [
        {
            "binding_id": "rb-retired-0",
            "runtime_id": "rt-conflict",
            "status": "retired",
            "retired_at": "2026-12-01T00:00:00Z",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-cur-1",
            "runtime_id": "rt-conflict",
            "status": statuses[0],
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-cur-2",
            "runtime_id": "rt-conflict",
            "status": statuses[1],
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
    ]
    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}

    with _real_port_runtime_bff(lambda: records) as (client, ports):
        rt03 = client.get("/api/v1/runtimes/rt-conflict/status", headers=headers)
        detail = client.get("/bff/runtimes/rt-conflict", headers=headers)
        drift = client.get("/api/v1/operator/paper-live-drift/rt-conflict", headers=headers)
        direct = ports.get_runtime_binding_by_runtime_id("rt-conflict")
        resolution = ports.resolve_current_runtime_binding("rt-conflict", tenant_id="tenant-a")

    for resp in (rt03, detail, drift):
        assert resp.status_code == 409, resp.text
        body = resp.json()["error"]
        assert body["code"] == "RESOURCE_CONFLICT"
        assert body["details"]["precondition_failed"] == "multiple_current_runtime_bindings"
        assert "rb-cur-1" in body["details"]["reason"]
        assert "rb-cur-2" in body["details"]["reason"]

    # Legacy first-match port method remains unchanged for command/incident callers;
    # the dedicated read-only resolver reports explicit conflict.
    assert direct is not None and direct["binding_id"] == "rb-retired-0"
    assert resolution.status == "conflict"
    assert resolution.current_binding_ids == ("rb-cur-1", "rb-cur-2")


def test_unknown_runtime_id_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}

    with _real_port_runtime_bff(lambda: _make_history_records(retired_count=1)) as (client, ports):
        assert client.get("/api/v1/runtimes/rt-unknown/status", headers=headers).status_code == 404
        assert client.get("/bff/runtimes/rt-unknown", headers=headers).status_code == 404
        drift = client.get("/api/v1/operator/paper-live-drift/rt-unknown", headers=headers)
        assert drift.status_code == 404, drift.text
        assert drift.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
        assert client.get("/api/v1/runtime-bindings/rb-unknown", headers=headers).status_code == 404
        assert ports.get_runtime_binding_by_runtime_id("rt-unknown") is None


@pytest.mark.parametrize("mode", ["unconfigured", "raising"])
@pytest.mark.parametrize("drift_mode", ["none_provider", "returns_none"])
def test_unavailable_source_returns_503_never_404_or_empty(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    drift_mode: str,
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}

    def _boom() -> list[dict[str, Any]]:
        raise RuntimeError("runtime-manager unreachable")

    provider = None if mode == "unconfigured" else _boom
    drift_reader = None if drift_mode == "none_provider" else (lambda _bid, _rid: None)
    with _real_port_runtime_bff(provider, drift_reader=drift_reader) as (client, ports):
        rt03 = client.get("/api/v1/runtimes/rt-envelope-001/status", headers=headers)
        detail = client.get("/bff/runtimes/rt-envelope-001", headers=headers)
        rt02 = client.get("/api/v1/runtime-bindings/rb-any", headers=headers)
        drift = client.get("/api/v1/operator/paper-live-drift/rt-envelope-001", headers=headers)
        resolution = ports.resolve_current_runtime_binding("rt-envelope-001", tenant_id="tenant-a")
        direct = ports.get_runtime_binding_by_runtime_id("rt-envelope-001")

    for resp in (rt03, detail, rt02, drift):
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
    assert resolution.status == "unavailable"
    assert resolution.source == ("missing" if mode == "unconfigured" else "unavailable")
    assert direct is None


def test_cross_tenant_isolation_and_same_runtime_id_across_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    records = _make_history_records(runtime_id="rt-shared", retired_count=2, tenant_id="tenant-a") + [
        {
            "binding_id": "rb-tenant-b-active",
            "runtime_binding_id": "rb-tenant-b-active",
            "runtime_id": "rt-shared",
            "status": "active",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-b"},
        },
        {
            "binding_id": "rb-tenant-b-only",
            "runtime_binding_id": "rb-tenant-b-only",
            "runtime_id": "rt-b-only",
            "status": "active",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-b"},
        },
    ]
    headers_a = {"Authorization": "Bearer op-a:operator:tenant-a"}

    with _real_port_runtime_bff(lambda: records) as (client, _ports):
        # Same runtime_id active in both tenants resolves cleanly for tenant-a (no false 409).
        rt03_a = client.get("/api/v1/runtimes/rt-shared/status", headers=headers_a)
        detail_a = client.get("/bff/runtimes/rt-shared", headers=headers_a)
        assert rt03_a.status_code == 200, rt03_a.text
        assert rt03_a.json()["data"]["binding_id"] == "rb-current-v3"
        assert detail_a.status_code == 200, detail_a.text
        assert detail_a.json()["data"]["binding_id"] == "rb-current-v3"

        # Tenant B's runtime and binding IDs are hidden from Tenant A.
        assert client.get("/api/v1/runtimes/rt-b-only/status", headers=headers_a).status_code == 404
        assert client.get("/bff/runtimes/rt-b-only", headers=headers_a).status_code == 404
        assert client.get("/api/v1/runtime-bindings/rb-tenant-b-active", headers=headers_a).status_code == 404
        assert client.get("/bff/runtimes/rb-tenant-b-active", headers=headers_a).status_code == 404

        rt01_a = client.get("/api/v1/runtime-bindings", headers=headers_a)
        assert rt01_a.status_code == 200, rt01_a.text
        assert {r["binding_id"] for r in rt01_a.json()["data"]} == {
            "rb-retired-v1",
            "rb-retired-v2",
            "rb-current-v3",
        }

        bff_list_a = client.get("/bff/runtimes", headers=headers_a)
        assert bff_list_a.status_code == 200, bff_list_a.text
        assert {r["binding_id"] for r in bff_list_a.json()["items"]} == {
            "rb-retired-v1",
            "rb-retired-v2",
            "rb-current-v3",
        }

        # Spoofed X-Tenant-Id outside caller scope is rejected with 403.
        spoofed = client.get(
            "/api/v1/runtimes/rt-shared/status",
            headers={**headers_a, "X-Tenant-Id": "tenant-b"},
        )
        assert spoofed.status_code == 403, spoofed.text
        assert spoofed.json()["error"]["code"] == "FORBIDDEN"


def test_tenant_a_retired_only_never_returns_tenant_b_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    records = [
        {
            "binding_id": "rb-a-retired",
            "runtime_id": "rt-cross",
            "status": "retired",
            "retired_at": "2026-12-01T00:00:00Z",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-b-active",
            "runtime_id": "rt-cross",
            "status": "active",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-b"},
        },
    ]
    headers_a = {"Authorization": "Bearer op-a:operator:tenant-a"}
    with _real_port_runtime_bff(lambda: records) as (client, _ports):
        rt03 = client.get("/api/v1/runtimes/rt-cross/status", headers=headers_a)
        detail = client.get("/bff/runtimes/rt-cross", headers=headers_a)

    assert rt03.status_code == 404, rt03.text
    assert rt03.json()["error"]["details"]["precondition_failed"] == "no_current_runtime_binding"
    assert detail.status_code == 404, detail.text
    assert detail.json()["error"]["details"]["precondition_failed"] == "no_current_runtime_binding"


def test_drift_route_and_read_surface_port_use_current_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    seen_binding_ids: list[str | None] = []
    records = _make_history_records(retired_count=3, current_status="active", tenant_id="tenant-a")

    def _drift_reader(binding_id: str | None, runtime_id: str | None) -> dict[str, Any] | None:
        seen_binding_ids.append(binding_id)
        return {
            "runtime_id": runtime_id,
            "plan_id": "plan-v4",
            "artifact_id": "artifact-v4",
            "artifact_version": "1.3.0",
            "threshold_evaluation": {"overall_status": "ok", "summary": "ok", "breached_metric_ids": []},
            "drift_groups": [],
            "evidence_refs": [],
            "recommended_actions": [],
        }

    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}
    with _real_port_runtime_bff(lambda: records, drift_reader=_drift_reader) as (client, _ports):
        resp = client.get("/api/v1/operator/paper-live-drift/rt-envelope-001", headers=headers)

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["plan_ref"]["plan_id"] == "plan-v4"
    assert payload["artifact_ref"] == {"artifact_id": "artifact-v4", "artifact_version": "1.3.0"}
    assert seen_binding_ids == ["rb-current-v4"]


def test_command_preconditions_and_execution_params_preserve_legacy_port_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.control_plane.bff.command_adapters.preconditions import (
        enforce_ops_console_preconditions,
    )
    from services.control_plane.bff.command_adapters.service import (
        _resolve_execution_params_for_record,
    )

    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    identity = auth_policy.extract_identity("Bearer op-a:operator:tenant-a")

    def _make_ports(records: list[dict[str, Any]]) -> ReadSurfacePorts:
        runtime_port = RuntimePort(runtime_bindings_provider=lambda: records)
        return ReadSurfacePorts(persona_capital_runtime=PersonaCapitalRuntimeDomainPort(runtime_port=runtime_port))

    def _record(cmd_type: str, runtime_id: str) -> dict[str, Any]:
        return {
            "type": cmd_type,
            "target": {"id": runtime_id, "type": "Runtime"},
            "params": {"runtime_id": runtime_id},
            "audit": {"operator_id": "op-a", "reason": "regression check"},
        }

    # Case 1: 4 retired + 1 active
    four_retired = _make_history_records(runtime_id="rt-cmd-mixed", retired_count=4, tenant_id="tenant-a")
    mixed_ports = _make_ports(four_retired)
    mixed_params: dict[str, Any] = {"entity_type": "Runtime", "entity_id": "rt-cmd-mixed", "runtime_id": "rt-cmd-mixed"}
    enforce_ops_console_preconditions(
        mixed_params,
        identity,
        read_surface=mixed_ports,
        bff_error_fn=auth_policy.bff_error,
    )
    assert mixed_params["runtime_binding_id"] == "rb-current-v5"
    assert mixed_params["tenant_id"] == "tenant-a"
    mixed_rollback = _resolve_execution_params_for_record(_record("HardRollback", "rt-cmd-mixed"), read_store=mixed_ports)
    mixed_risk_off = _resolve_execution_params_for_record(_record("IssueRiskOff", "rt-cmd-mixed"), read_store=mixed_ports)
    assert mixed_rollback["target_id"] == "rb-retired-v1"
    assert mixed_risk_off["scope_id"] == "pool-001"

    # Case 2: All retired
    all_retired = [
        {
            "binding_id": f"rb-retired-v{i}",
            "runtime_binding_id": f"rb-retired-v{i}",
            "runtime_id": "rt-cmd-retired",
            "capital_pool_id": "pool-001",
            "status": "retired",
            "retired_at": f"2026-12-0{i}T02:00:00Z",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        }
        for i in range(1, 4)
    ]
    retired_ports = _make_ports(all_retired)
    retired_params: dict[str, Any] = {"entity_type": "Runtime", "entity_id": "rt-cmd-retired", "runtime_id": "rt-cmd-retired"}
    enforce_ops_console_preconditions(
        retired_params,
        identity,
        read_surface=retired_ports,
        bff_error_fn=auth_policy.bff_error,
    )
    assert retired_params["runtime_binding_id"] == "rb-retired-v1"
    assert retired_params["tenant_id"] == "tenant-a"
    retired_rollback = _resolve_execution_params_for_record(_record("HardRollback", "rt-cmd-retired"), read_store=retired_ports)
    retired_risk_off = _resolve_execution_params_for_record(_record("IssueRiskOff", "rt-cmd-retired"), read_store=retired_ports)
    assert retired_rollback["target_id"] == "rb-retired-v1"
    assert retired_risk_off["scope_id"] == "pool-001"

    # Case 3: Dual active
    dual_active = [
        {
            "binding_id": "rb-cur-1",
            "runtime_binding_id": "rb-cur-1",
            "runtime_id": "rt-cmd-dual",
            "capital_pool_id": "pool-001",
            "status": "active",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-cur-2",
            "runtime_binding_id": "rb-cur-2",
            "runtime_id": "rt-cmd-dual",
            "capital_pool_id": "pool-001",
            "status": "active",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        },
    ]
    dual_ports = _make_ports(dual_active)
    dual_params: dict[str, Any] = {"entity_type": "Runtime", "entity_id": "rt-cmd-dual", "runtime_id": "rt-cmd-dual"}
    enforce_ops_console_preconditions(
        dual_params,
        identity,
        read_surface=dual_ports,
        bff_error_fn=auth_policy.bff_error,
    )
    assert dual_params["runtime_binding_id"] == "rb-cur-1"
    assert dual_params["tenant_id"] == "tenant-a"
    dual_rollback = _resolve_execution_params_for_record(_record("HardRollback", "rt-cmd-dual"), read_store=dual_ports)
    dual_risk_off = _resolve_execution_params_for_record(_record("IssueRiskOff", "rt-cmd-dual"), read_store=dual_ports)
    assert dual_rollback["target_id"] == "rb-cur-1"
    assert dual_risk_off["scope_id"] == "pool-001"


def test_drift_route_preserves_tenant_scope_with_owner_read_context_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    seen_binding_ids: list[str | None] = []

    def _drift_reader(binding_id: str | None, runtime_id: str | None) -> dict[str, Any] | None:
        seen_binding_ids.append(binding_id)
        return {
            "runtime_id": runtime_id,
            "plan_id": "plan-v4",
            "artifact_id": "artifact-v4",
            "artifact_version": "1.3.0",
            "threshold_evaluation": {"overall_status": "ok", "summary": "ok", "breached_metric_ids": []},
            "drift_groups": [],
            "evidence_refs": [],
            "recommended_actions": [],
        }

    records = (
        _make_history_records(runtime_id="rt-shared", retired_count=3, current_status="active", tenant_id="tenant-a")
        + [
            {
                "binding_id": "rb-b-active",
                "runtime_binding_id": "rb-b-active",
                "runtime_id": "rt-shared",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-b"},
            },
            {
                "binding_id": "rb-a-retired",
                "runtime_binding_id": "rb-a-retired",
                "runtime_id": "rt-cross",
                "status": "retired",
                "retired_at": "2026-12-01T00:00:00Z",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-a"},
            },
            {
                "binding_id": "rb-b-cross-active",
                "runtime_binding_id": "rb-b-cross-active",
                "runtime_id": "rt-cross",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-b"},
            },
            {
                "binding_id": "rb-b-only",
                "runtime_binding_id": "rb-b-only",
                "runtime_id": "rt-b-only",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-b"},
            },
        ]
    )
    # No X-Tenant-Id header: OwnerReadContextMiddleware sets selected_tenant=None.
    headers_a = {"Authorization": "Bearer op-a:operator:tenant-a"}

    with _real_port_runtime_bff(lambda: records, drift_reader=_drift_reader) as (client, ports):
        # Case 1: same runtime_id active in both tenants
        rt03 = client.get("/api/v1/runtimes/rt-shared/status", headers=headers_a)
        drift_shared = client.get("/api/v1/operator/paper-live-drift/rt-shared", headers=headers_a)
        assert rt03.status_code == 200, rt03.text
        assert rt03.json()["data"]["binding_id"] == "rb-current-v4"
        assert drift_shared.status_code == 200, drift_shared.text
        assert drift_shared.json()["plan_ref"]["plan_id"] == "plan-v4"
        assert seen_binding_ids == ["rb-current-v4"]

        # Direct ReadSurfacePorts call with tenant_id also selects tenant-a binding.
        seen_binding_ids.clear()
        direct_report = ports.get_paper_live_drift_report("rt-shared", tenant_id="tenant-a")
        assert direct_report is not None
        assert seen_binding_ids == ["rb-current-v4"]

        # Case 2: tenant-a retired only, tenant-b active -> 404 without calling drift reader
        seen_binding_ids.clear()
        drift_cross = client.get("/api/v1/operator/paper-live-drift/rt-cross", headers=headers_a)
        assert drift_cross.status_code == 404, drift_cross.text
        assert drift_cross.json()["error"]["details"]["precondition_failed"] == "no_current_runtime_binding"
        assert seen_binding_ids == []

        # Case 3: tenant-b only -> 404 without calling drift reader
        seen_binding_ids.clear()
        drift_b_only = client.get("/api/v1/operator/paper-live-drift/rt-b-only", headers=headers_a)
        assert drift_b_only.status_code == 404, drift_b_only.text
        assert drift_b_only.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
        assert seen_binding_ids == []


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "viewer-1", "roles": ["viewer"], "allowed_tenants": "tenant-a tenant-b"},
        {"sub": "viewer-1", "roles": ["viewer"], "org_id": "tenant-a", "allowed_tenants": ["tenant-b"]},
        {"sub": "viewer-1", "roles": ["viewer"], "organization": {"id": "tenant-a"}, "allowed_tenants": ["tenant-b"]},
        {"sub": "viewer-1", "roles": ["viewer"], "organization_id": "tenant-a"},
        {"sub": "viewer-1", "roles": ["viewer"], "tenant": {"id": "tenant-a"}},
        {"sub": "viewer-1", "roles": ["viewer"], "allowed_tenants": ["tenant-a", "tenant-b"]},
    ],
)
def test_structured_viewer_canonical_tenant_claims_match_auth_policy(
    monkeypatch: pytest.MonkeyPatch,
    claims: dict[str, Any],
) -> None:
    from services.control_plane.bff.models import OperatorIdentity

    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    identity = OperatorIdentity(
        operator_id="viewer-1",
        roles=["viewer"],
        claims=claims,
        token_kind="structured",
    )
    assert auth_policy.bff_me_tenant_payload(identity, requested_tenant="tenant-a")["id"] == "tenant-a"

    records = _make_history_records(runtime_id="rt-envelope-001", retired_count=4, tenant_id="tenant-a") + [
        {
            "binding_id": "rb-other-tenant",
            "runtime_binding_id": "rb-other-tenant",
            "runtime_id": "rt-other-tenant",
            "status": "active",
            "deployment_mode": "paper",
            "metadata": {"tenant_id": "tenant-c"},
        }
    ]

    def _drift_reader(binding_id: str | None, runtime_id: str | None) -> dict[str, Any] | None:
        return {
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "plan_id": "plan-v5",
            "artifact_id": "artifact-v5",
            "artifact_version": "1.4.0",
            "threshold_evaluation": {"overall_status": "ok", "summary": "ok", "breached_metric_ids": []},
            "drift_groups": [],
            "evidence_refs": [],
            "recommended_actions": [],
        }

    headers_a = {"Authorization": "Bearer structured-viewer", "X-Tenant-Id": "tenant-a"}
    headers_c = {"Authorization": "Bearer structured-viewer", "X-Tenant-Id": "tenant-c"}
    headers_star = {"Authorization": "Bearer structured-viewer", "X-Tenant-Id": "*"}

    with _real_port_runtime_bff(
        lambda: records,
        drift_reader=_drift_reader,
        extract_identity=lambda _auth: identity,
    ) as (client, _ports):
        rt01 = client.get("/api/v1/runtime-bindings", headers=headers_a)
        rt03 = client.get("/api/v1/runtimes/rt-envelope-001/status", headers=headers_a)
        detail = client.get("/bff/runtimes/rt-envelope-001", headers=headers_a)
        rt02_hist = client.get("/api/v1/runtime-bindings/rb-retired-v1", headers=headers_a)
        bff_hist = client.get("/bff/runtimes/rb-retired-v1", headers=headers_a)
        drift = client.get("/api/v1/operator/paper-live-drift/rt-envelope-001", headers=headers_a)

        assert rt01.status_code == 200, rt01.text
        assert {row["binding_id"] for row in rt01.json()["data"]} == {
            "rb-retired-v1",
            "rb-retired-v2",
            "rb-retired-v3",
            "rb-retired-v4",
            "rb-current-v5",
        }
        assert rt03.status_code == 200, rt03.text
        assert rt03.json()["data"]["binding_id"] == "rb-current-v5"
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["binding_id"] == "rb-current-v5"
        assert rt02_hist.status_code == 200, rt02_hist.text
        assert rt02_hist.json()["data"]["binding_id"] == "rb-retired-v1"
        assert bff_hist.status_code == 200, bff_hist.text
        assert bff_hist.json()["data"]["binding_id"] == "rb-retired-v1"
        assert drift.status_code == 200, drift.text
        assert drift.json()["plan_ref"]["plan_id"] == "plan-v5"

        for bad_headers in (headers_c, headers_star):
            for path in (
                "/api/v1/runtime-bindings",
                "/api/v1/runtimes/rt-envelope-001/status",
                "/bff/runtimes/rt-envelope-001",
                "/api/v1/runtime-bindings/rb-retired-v1",
                "/bff/runtimes/rb-retired-v1",
                "/api/v1/operator/paper-live-drift/rt-envelope-001",
            ):
                resp = client.get(path, headers=bad_headers)
                assert resp.status_code == 403, f"{path} {bad_headers}: {resp.text}"
                err = resp.json()["error"]
                assert err["code"] == "FORBIDDEN"
                assert err["details"]["precondition_failed"] == "tenant_scope"

    # Strict structured viewer with no tenant claims must also be denied on X-Tenant-Id.
    tenantless_identity = OperatorIdentity(
        operator_id="viewer-none",
        roles=["viewer"],
        claims={"sub": "viewer-none", "roles": ["viewer"]},
        token_kind="structured",
    )
    with _real_port_runtime_bff(
        lambda: records,
        drift_reader=_drift_reader,
        extract_identity=lambda _auth: tenantless_identity,
    ) as (client, _ports):
        denied = client.get("/api/v1/runtimes/rt-envelope-001/status", headers=headers_a)
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "FORBIDDEN"
        assert denied.json()["error"]["details"]["precondition_failed"] == "tenant_scope"


def test_direct_get_paper_live_drift_report_never_returns_retired_on_non_found_resolution() -> None:
    from services.control_plane.bff.ports.reconciliation_drift_reads import (
        ReconciliationDriftReadsPort,
    )

    retired_report = {
        "id": "rec-retired-v1",
        "runtime_id": "rt-drift-direct",
        "binding_id": "rb-retired-v1",
        "deployment_stage": "live",
        "generated_at": "2026-12-01T01:00:00Z",
        "plan_id": "plan-retired-v1",
        "delta_summary": {
            "baseline_metrics": {"sharpe": 1.0},
            "observed_metrics": {"sharpe": 0.9},
        },
    }
    current_report = {
        "id": "rec-current-v5",
        "runtime_id": "rt-drift-direct",
        "binding_id": "rb-current-v5",
        "deployment_stage": "live",
        "generated_at": "2026-12-05T01:00:00Z",
        "plan_id": "plan-current-v5",
        "delta_summary": {
            "baseline_metrics": {"sharpe": 1.5},
            "observed_metrics": {"sharpe": 1.4},
        },
    }

    def _make_drift_port(
        records: list[dict[str, Any]],
        calls: list[tuple[str | None, str | None]],
    ) -> ReconciliationDriftReadsPort:
        def _provider(*, binding_id: str | None = None, runtime_id: str | None = None) -> list[dict[str, Any]]:
            calls.append((binding_id, runtime_id))
            out: list[dict[str, Any]] = []
            for r in records:
                if binding_id is not None and r.get("binding_id") != binding_id:
                    continue
                if runtime_id is not None and r.get("runtime_id") != runtime_id:
                    continue
                out.append(r)
            return out

        return ReconciliationDriftReadsPort(records_provider=_provider, default_tenant_id="tenant-a")

    def _build_ports(
        runtime_port: RuntimePort,
        drift_records: list[dict[str, Any]],
    ) -> tuple[ReadSurfacePorts, list[tuple[str | None, str | None]]]:
        calls: list[tuple[str | None, str | None]] = []
        ports = ReadSurfacePorts(
            persona_capital_runtime=PersonaCapitalRuntimeDomainPort(runtime_port=runtime_port),
            reconciliation_drift_reads=_make_drift_port(drift_records, calls),
        )
        return ports, calls

    # 1. no_current_binding (all retired in tenant-a) -> None without calling drift provider
    all_retired = [
        {
            "binding_id": "rb-retired-v1",
            "runtime_binding_id": "rb-retired-v1",
            "runtime_id": "rt-drift-direct",
            "status": "retired",
            "retired_at": "2026-12-01T02:00:00Z",
            "deployment_mode": "live",
            "metadata": {"tenant_id": "tenant-a"},
        }
    ]
    ports, calls = _build_ports(RuntimePort(runtime_bindings_provider=lambda: all_retired), [retired_report])
    assert ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a") is None
    assert calls == []

    # 2. conflict (two active bindings in tenant-a) -> None without calling drift provider
    conflict_bindings = [
        {
            "binding_id": "rb-active-1",
            "runtime_binding_id": "rb-active-1",
            "runtime_id": "rt-drift-direct",
            "status": "active",
            "deployment_mode": "live",
            "metadata": {"tenant_id": "tenant-a"},
        },
        {
            "binding_id": "rb-active-2",
            "runtime_binding_id": "rb-active-2",
            "runtime_id": "rt-drift-direct",
            "status": "active",
            "deployment_mode": "live",
            "metadata": {"tenant_id": "tenant-a"},
        },
    ]
    ports, calls = _build_ports(RuntimePort(runtime_bindings_provider=lambda: conflict_bindings), [retired_report])
    assert ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a") is None
    assert calls == []

    # 3. unavailable (unconfigured and raising RuntimePort) -> None without calling drift provider
    ports, calls = _build_ports(RuntimePort(), [retired_report])
    assert ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a") is None
    assert calls == []

    def _boom() -> list[dict[str, Any]]:
        raise RuntimeError("runtime-manager down")

    ports, calls = _build_ports(RuntimePort(runtime_bindings_provider=_boom), [retired_report])
    assert ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a") is None
    assert calls == []

    # 4. tenant-scoped not_found (only tenant-b has binding) -> None without calling drift provider
    other_tenant_only = [
        {
            "binding_id": "rb-tenant-b",
            "runtime_binding_id": "rb-tenant-b",
            "runtime_id": "rt-drift-direct",
            "status": "active",
            "deployment_mode": "live",
            "metadata": {"tenant_id": "tenant-b"},
        }
    ]
    ports, calls = _build_ports(RuntimePort(runtime_bindings_provider=lambda: other_tenant_only), [retired_report])
    assert ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a") is None
    assert calls == []

    # 5. found with only retired report -> queries rb-current-v5 and returns None
    history_bindings = _make_history_records(runtime_id="rt-drift-direct", retired_count=4, tenant_id="tenant-a")
    ports, calls = _build_ports(RuntimePort(runtime_bindings_provider=lambda: history_bindings), [retired_report])
    assert ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a") is None
    assert calls == [("rb-current-v5", "rt-drift-direct")]

    # 6. found with both retired and current reports -> returns current report only
    ports, calls = _build_ports(
        RuntimePort(runtime_bindings_provider=lambda: history_bindings),
        [retired_report, current_report],
    )
    resolved_report = ports.get_paper_live_drift_report("rt-drift-direct", tenant_id="tenant-a")
    assert resolved_report is not None
    assert resolved_report["binding_id"] == "rb-current-v5"
    assert resolved_report["plan_id"] == "plan-current-v5"
    assert calls == [("rb-current-v5", "rt-drift-direct")]

    # 7. explicit historical binding_id lookup remains available
    explicit_report = ports.get_paper_live_drift_report("rt-drift-direct", binding_id="rb-retired-v1")
    assert explicit_report is not None
    assert explicit_report["binding_id"] == "rb-retired-v1"
    assert explicit_report["plan_id"] == "plan-retired-v1"


def _tenant_matrix_records() -> list[dict[str, Any]]:
    return (
        _make_history_records(runtime_id="rt-shared", retired_count=4, tenant_id="tenant-a")
        + [
            {
                "binding_id": "rb-only-a",
                "runtime_binding_id": "rb-only-a",
                "runtime_id": "rt-only-a",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-a"},
            },
            {
                "binding_id": "rb-a-retired",
                "runtime_binding_id": "rb-a-retired",
                "runtime_id": "rt-a-retired",
                "status": "retired",
                "retired_at": "2026-12-01T00:00:00Z",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-a"},
            },
            {
                "binding_id": "rb-b-retired-cross",
                "runtime_binding_id": "rb-b-retired-cross",
                "runtime_id": "rt-a-retired",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-b"},
            },
            {
                "binding_id": "rb-b-active",
                "runtime_binding_id": "rb-b-active",
                "runtime_id": "rt-shared",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-b"},
            },
            {
                "binding_id": "rb-b-only",
                "runtime_binding_id": "rb-b-only",
                "runtime_id": "rt-b-only",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-b"},
            },
            {
                "binding_id": "rb-c-active",
                "runtime_binding_id": "rb-c-active",
                "runtime_id": "rt-shared",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-c"},
            },
            {
                "binding_id": "rb-c-only",
                "runtime_binding_id": "rb-c-only",
                "runtime_id": "rt-c-only",
                "status": "active",
                "deployment_mode": "paper",
                "metadata": {"tenant_id": "tenant-c"},
            },
        ]
    )


def _binding_tagged_drift_reader(
    calls: list[tuple[str | None, str | None]],
) -> Callable[[str | None, str | None], dict[str, Any] | None]:
    def _reader(binding_id: str | None, runtime_id: str | None) -> dict[str, Any] | None:
        calls.append((binding_id, runtime_id))
        return {
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "plan_id": f"plan-for-{binding_id}",
            "artifact_id": f"artifact-for-{binding_id}",
            "artifact_version": "1.0.0",
            "threshold_evaluation": {"overall_status": "ok", "summary": "ok", "breached_metric_ids": []},
            "drift_groups": [],
            "evidence_refs": [],
            "recommended_actions": [],
        }

    return _reader


_ALL_SEVEN_READ_PATHS = (
    "/api/v1/runtime-bindings",
    "/bff/runtimes",
    "/api/v1/runtime-bindings/rb-retired-v1",
    "/bff/runtimes/rb-retired-v1",
    "/api/v1/runtimes/rt-shared/status",
    "/bff/runtimes/rt-shared",
    "/api/v1/operator/paper-live-drift/rt-shared",
)

_TENANT_A_BINDING_IDS = {
    "rb-retired-v1",
    "rb-retired-v2",
    "rb-retired-v3",
    "rb-retired-v4",
    "rb-current-v5",
    "rb-only-a",
    "rb-a-retired",
}
_TENANT_B_BINDING_IDS = {"rb-b-retired-cross", "rb-b-active", "rb-b-only"}
_TENANT_C_BINDING_IDS = {"rb-c-active", "rb-c-only"}


def _clear_default_tenant_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_key in ("PANTHEON_BFF_TENANT_ID", "PANTHEON_BFF_DEFAULT_TENANT_ID", "PANTHEON_TENANT_ID"):
        monkeypatch.delenv(env_key, raising=False)


def _assert_forbidden_tenant_scope(
    client: TestClient,
    paths: tuple[str, ...],
    headers: dict[str, str],
    provider_calls: list[int],
    drift_calls: list[tuple[str | None, str | None]],
) -> None:
    before_provider = len(provider_calls)
    before_drift = len(drift_calls)
    for path in paths:
        resp = client.get(path, headers=headers)
        assert resp.status_code == 403, f"{path} {headers}: {resp.text}"
        err = resp.json()["error"]
        assert err["code"] == "FORBIDDEN"
        assert err["details"]["precondition_failed"] == "tenant_scope"
    assert len(provider_calls) == before_provider
    assert len(drift_calls) == before_drift


@pytest.mark.parametrize("token_kind", ["structured", "jwt"])
@pytest.mark.parametrize("x_tenant", [None, "tenant-a", "*"])
def test_strict_identity_without_tenant_claims_denies_before_source_access(
    monkeypatch: pytest.MonkeyPatch,
    token_kind: str,
    x_tenant: str | None,
) -> None:
    from services.control_plane.bff.models import OperatorIdentity

    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    identity = OperatorIdentity(
        operator_id="viewer-empty",
        roles=["viewer"],
        claims={"sub": "viewer-empty", "roles": ["viewer"]},
        token_kind=token_kind,
    )
    policy = auth_policy.bff_me_tenant_payload(identity)
    assert policy["scope"] == "none" and policy["allowed_ids"] == []

    provider_calls: list[int] = []
    drift_calls: list[tuple[str | None, str | None]] = []
    records = _tenant_matrix_records()

    def _provider() -> list[dict[str, Any]]:
        provider_calls.append(1)
        return records

    headers = {"Authorization": "Bearer strict-viewer"}
    if x_tenant is not None:
        headers["X-Tenant-Id"] = x_tenant

    paths = _ALL_SEVEN_READ_PATHS + ("/api/v1/runtimes/rt-only-a/status", "/bff/runtimes/rt-only-a")
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
        extract_identity=lambda _a: identity,
    ) as (client, _ports):
        _assert_forbidden_tenant_scope(client, paths, headers, provider_calls, drift_calls)

    # Even when the backing provider is unconfigured or raises, strict tenantless gets 403, not 503.
    def _boom() -> list[dict[str, Any]]:
        provider_calls.append(1)
        raise RuntimeError("down")

    for bad_provider in (None, _boom):
        with _real_port_runtime_bff(
            bad_provider,
            drift_reader=_binding_tagged_drift_reader(drift_calls),
            extract_identity=lambda _a: identity,
        ) as (client, _ports):
            _assert_forbidden_tenant_scope(client, _ALL_SEVEN_READ_PATHS, headers, provider_calls, drift_calls)


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "v", "roles": ["viewer"], "tenant_id": "tenant-a"},
        {"sub": "v", "roles": ["viewer"], "org_id": "tenant-a"},
        {"sub": "v", "roles": ["viewer"], "organization": {"id": "tenant-a"}},
        {"sub": "v", "roles": ["viewer"], "organization_id": "tenant-a"},
        {"sub": "v", "roles": ["viewer"], "tenant": {"id": "tenant-a"}},
        {"sub": "v", "roles": ["viewer"], "allowed_tenants": ["tenant-a"]},
        {"sub": "v", "roles": ["viewer"], "allowed_tenants": "tenant-a"},
    ],
)
def test_headerless_single_tenant_strict_viewer_matrix(
    monkeypatch: pytest.MonkeyPatch,
    claims: dict[str, Any],
) -> None:
    from services.control_plane.bff.models import OperatorIdentity

    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    identity = OperatorIdentity(operator_id="v", roles=["viewer"], claims=claims, token_kind="structured")
    assert auth_policy.bff_me_tenant_payload(identity)["id"] == "tenant-a"

    provider_calls: list[int] = []
    drift_calls: list[tuple[str | None, str | None]] = []
    records = _tenant_matrix_records()

    def _provider() -> list[dict[str, Any]]:
        provider_calls.append(1)
        return records

    hdr = {"Authorization": "Bearer structured-viewer"}
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
        extract_identity=lambda _a: identity,
    ) as (client, _ports):
        rt01 = client.get("/api/v1/runtime-bindings", headers=hdr)
        bff_list = client.get("/bff/runtimes", headers=hdr)
        assert rt01.status_code == 200 and {r["binding_id"] for r in rt01.json()["data"]} == _TENANT_A_BINDING_IDS
        assert bff_list.status_code == 200 and {r["binding_id"] for r in bff_list.json()["items"]} == _TENANT_A_BINDING_IDS

        rt03 = client.get("/api/v1/runtimes/rt-shared/status", headers=hdr)
        detail = client.get("/bff/runtimes/rt-shared", headers=hdr)
        drift = client.get("/api/v1/operator/paper-live-drift/rt-shared", headers=hdr)
        assert rt03.status_code == 200 and rt03.json()["data"]["binding_id"] == "rb-current-v5"
        assert detail.status_code == 200 and detail.json()["data"]["binding_id"] == "rb-current-v5"
        assert drift.status_code == 200 and drift.json()["plan_ref"]["plan_id"] == "plan-for-rb-current-v5"
        assert drift_calls == [("rb-current-v5", "rt-shared")]

        assert client.get("/api/v1/runtime-bindings/rb-retired-v1", headers=hdr).status_code == 200
        assert client.get("/bff/runtimes/rb-retired-v1", headers=hdr).status_code == 200
        assert client.get("/api/v1/runtime-bindings/rb-b-active", headers=hdr).status_code == 404
        assert client.get("/bff/runtimes/rb-b-active", headers=hdr).status_code == 404

        for bad_tenant in ("tenant-b", "*"):
            _assert_forbidden_tenant_scope(
                client,
                _ALL_SEVEN_READ_PATHS,
                {**hdr, "X-Tenant-Id": bad_tenant},
                provider_calls,
                drift_calls,
            )


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "v", "roles": ["viewer"], "tenant_id": "tenant-a", "allowed_tenants": ["tenant-a", "tenant-b"]},
        {"sub": "v", "roles": ["viewer"], "org_id": "tenant-a", "allowed_tenants": ["tenant-b"]},
        {"sub": "v", "roles": ["viewer"], "tenant_id": "tenant-a", "allowed_tenants": "tenant-a tenant-b"},
    ],
)
def test_headerless_multi_tenant_with_primary_scopes_only_primary_and_allows_switch(
    monkeypatch: pytest.MonkeyPatch,
    claims: dict[str, Any],
) -> None:
    from services.control_plane.bff.models import OperatorIdentity

    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    identity = OperatorIdentity(operator_id="v", roles=["viewer"], claims=claims, token_kind="structured")
    policy = auth_policy.bff_me_tenant_payload(identity)
    assert policy["id"] == "tenant-a" and policy["scope"] == "tenant"

    provider_calls: list[int] = []
    drift_calls: list[tuple[str | None, str | None]] = []
    records = _tenant_matrix_records()

    def _provider() -> list[dict[str, Any]]:
        provider_calls.append(1)
        return records

    hdr = {"Authorization": "Bearer structured-viewer"}
    hdr_b = {**hdr, "X-Tenant-Id": "tenant-b"}
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
        extract_identity=lambda _a: identity,
    ) as (client, _ports):
        # Headerless -> primary tenant-a only (no false 409 on rt-shared).
        assert {r["binding_id"] for r in client.get("/api/v1/runtime-bindings", headers=hdr).json()["data"]} == _TENANT_A_BINDING_IDS
        assert {r["binding_id"] for r in client.get("/bff/runtimes", headers=hdr).json()["items"]} == _TENANT_A_BINDING_IDS
        rt03 = client.get("/api/v1/runtimes/rt-shared/status", headers=hdr)
        detail = client.get("/bff/runtimes/rt-shared", headers=hdr)
        drift = client.get("/api/v1/operator/paper-live-drift/rt-shared", headers=hdr)
        assert rt03.status_code == 200 and rt03.json()["data"]["binding_id"] == "rb-current-v5"
        assert detail.status_code == 200 and detail.json()["data"]["binding_id"] == "rb-current-v5"
        assert drift.status_code == 200 and drift.json()["plan_ref"]["plan_id"] == "plan-for-rb-current-v5"
        assert client.get("/api/v1/runtime-bindings/rb-retired-v1", headers=hdr).status_code == 200
        assert client.get("/bff/runtimes/rb-retired-v1", headers=hdr).status_code == 200
        assert client.get("/api/v1/runtime-bindings/rb-b-active", headers=hdr).status_code == 404
        assert client.get("/bff/runtimes/rb-b-active", headers=hdr).status_code == 404
        # Tenant-a retired only on rt-a-retired -> 404 without calling drift reader.
        drift_before = len(drift_calls)
        retired_drift = client.get("/api/v1/operator/paper-live-drift/rt-a-retired", headers=hdr)
        assert retired_drift.status_code == 404
        assert retired_drift.json()["error"]["details"]["precondition_failed"] == "no_current_runtime_binding"
        assert len(drift_calls) == drift_before

        # Explicit switch to allowed tenant-b.
        assert {r["binding_id"] for r in client.get("/api/v1/runtime-bindings", headers=hdr_b).json()["data"]} == _TENANT_B_BINDING_IDS
        assert {r["binding_id"] for r in client.get("/bff/runtimes", headers=hdr_b).json()["items"]} == _TENANT_B_BINDING_IDS
        assert client.get("/api/v1/runtimes/rt-shared/status", headers=hdr_b).json()["data"]["binding_id"] == "rb-b-active"
        assert client.get("/bff/runtimes/rt-shared", headers=hdr_b).json()["data"]["binding_id"] == "rb-b-active"
        drift_b = client.get("/api/v1/operator/paper-live-drift/rt-shared", headers=hdr_b)
        assert drift_b.status_code == 200 and drift_b.json()["plan_ref"]["plan_id"] == "plan-for-rb-b-active"
        assert client.get("/api/v1/runtime-bindings/rb-b-active", headers=hdr_b).status_code == 200
        assert client.get("/bff/runtimes/rb-b-active", headers=hdr_b).status_code == 200
        assert client.get("/api/v1/runtime-bindings/rb-retired-v1", headers=hdr_b).status_code == 404
        assert client.get("/bff/runtimes/rb-retired-v1", headers=hdr_b).status_code == 404

        for bad_tenant in ("tenant-c", "*"):
            _assert_forbidden_tenant_scope(
                client,
                _ALL_SEVEN_READ_PATHS,
                {**hdr, "X-Tenant-Id": bad_tenant},
                provider_calls,
                drift_calls,
            )


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "v", "roles": ["viewer"], "allowed_tenants": ["tenant-a", "tenant-b"]},
        {"sub": "v", "roles": ["viewer"], "allowed_tenants": "tenant-a tenant-b"},
    ],
)
def test_headerless_multi_tenant_without_primary_bounds_allowed_set(
    monkeypatch: pytest.MonkeyPatch,
    claims: dict[str, Any],
) -> None:
    from services.control_plane.bff.models import OperatorIdentity

    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    identity = OperatorIdentity(operator_id="v", roles=["viewer"], claims=claims, token_kind="structured")
    policy = auth_policy.bff_me_tenant_payload(identity)
    assert policy["id"] is None and set(policy["allowed_ids"]) == {"tenant-a", "tenant-b"}

    provider_calls: list[int] = []
    drift_calls: list[tuple[str | None, str | None]] = []
    records = _tenant_matrix_records()

    def _provider() -> list[dict[str, Any]]:
        provider_calls.append(1)
        return records

    hdr = {"Authorization": "Bearer structured-viewer"}
    hdr_a = {**hdr, "X-Tenant-Id": "tenant-a"}
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
        extract_identity=lambda _a: identity,
    ) as (client, _ports):
        # Headerless multi-tenant without primary fails closed before source access.
        _assert_forbidden_tenant_scope(
            client,
            _ALL_SEVEN_READ_PATHS + ("/api/v1/runtimes/rt-only-a/status",),
            hdr,
            provider_calls,
            drift_calls,
        )

        # Explicit switch to allowed tenant-a or tenant-b resolves cleanly.
        assert {r["binding_id"] for r in client.get("/api/v1/runtime-bindings", headers=hdr_a).json()["data"]} == _TENANT_A_BINDING_IDS
        assert {r["binding_id"] for r in client.get("/bff/runtimes", headers=hdr_a).json()["items"]} == _TENANT_A_BINDING_IDS
        assert client.get("/api/v1/runtimes/rt-shared/status", headers=hdr_a).json()["data"]["binding_id"] == "rb-current-v5"
        assert client.get("/bff/runtimes/rt-shared", headers=hdr_a).json()["data"]["binding_id"] == "rb-current-v5"
        assert client.get("/api/v1/operator/paper-live-drift/rt-shared", headers=hdr_a).json()["plan_ref"]["plan_id"] == "plan-for-rb-current-v5"
        assert client.get("/api/v1/runtime-bindings/rb-retired-v1", headers=hdr_a).status_code == 200
        assert client.get("/bff/runtimes/rb-b-active", headers=hdr_a).status_code == 404

        hdr_b = {**hdr, "X-Tenant-Id": "tenant-b"}
        assert {r["binding_id"] for r in client.get("/api/v1/runtime-bindings", headers=hdr_b).json()["data"]} == _TENANT_B_BINDING_IDS
        assert client.get("/api/v1/runtimes/rt-shared/status", headers=hdr_b).json()["data"]["binding_id"] == "rb-b-active"
        assert client.get("/api/v1/runtime-bindings/rb-c-active", headers=hdr_b).status_code == 404

        for bad_tenant in ("tenant-c", "*"):
            _assert_forbidden_tenant_scope(
                client,
                _ALL_SEVEN_READ_PATHS,
                {**hdr, "X-Tenant-Id": bad_tenant},
                provider_calls,
                drift_calls,
            )


def test_wildcard_strict_viewer_and_permissive_stub_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.control_plane.bff.models import OperatorIdentity

    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    records = _tenant_matrix_records()
    provider_calls: list[int] = []
    drift_calls: list[tuple[str | None, str | None]] = []

    def _provider() -> list[dict[str, Any]]:
        provider_calls.append(1)
        return records

    # 1. Wildcard without primary tenant rejects headerless and '*' before source access.
    wild_no_primary = OperatorIdentity(
        operator_id="w1", roles=["viewer"], claims={"sub": "w1", "roles": ["viewer"], "allowed_tenants": ["*"]}, token_kind="structured"
    )
    assert auth_policy.bff_me_tenant_payload(wild_no_primary)["id"] is None
    assert auth_policy.bff_me_tenant_payload(wild_no_primary)["scope"] == "global"
    hdr = {"Authorization": "Bearer structured-wild"}
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
        extract_identity=lambda _a: wild_no_primary,
    ) as (client, _ports):
        _assert_forbidden_tenant_scope(client, _ALL_SEVEN_READ_PATHS, hdr, provider_calls, drift_calls)
        _assert_forbidden_tenant_scope(
            client, _ALL_SEVEN_READ_PATHS, {**hdr, "X-Tenant-Id": "*"}, provider_calls, drift_calls
        )
        assert client.get("/api/v1/runtimes/rt-shared/status", headers={**hdr, "X-Tenant-Id": "tenant-a"}).json()["data"]["binding_id"] == "rb-current-v5"
        assert client.get("/api/v1/runtimes/rt-shared/status", headers={**hdr, "X-Tenant-Id": "tenant-b"}).json()["data"]["binding_id"] == "rb-b-active"

        # With env default configured, headerless resolves to that concrete tenant.
        monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "tenant-b")
        assert {r["binding_id"] for r in client.get("/api/v1/runtime-bindings", headers=hdr).json()["data"]} == _TENANT_B_BINDING_IDS
        assert client.get("/api/v1/runtimes/rt-shared/status", headers=hdr).json()["data"]["binding_id"] == "rb-b-active"
        _clear_default_tenant_env(monkeypatch)

    # 2. Wildcard with primary tenant-a.
    wild_primary = OperatorIdentity(
        operator_id="w2",
        roles=["viewer"],
        claims={"sub": "w2", "roles": ["viewer"], "tenant_id": "tenant-a", "allowed_tenants": ["*"]},
        token_kind="structured",
    )
    assert auth_policy.bff_me_tenant_payload(wild_primary)["id"] == "tenant-a"
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
        extract_identity=lambda _a: wild_primary,
    ) as (client, _ports):
        assert {r["binding_id"] for r in client.get("/api/v1/runtime-bindings", headers=hdr).json()["data"]} == _TENANT_A_BINDING_IDS
        assert client.get("/api/v1/runtimes/rt-shared/status", headers=hdr).json()["data"]["binding_id"] == "rb-current-v5"
        assert client.get("/api/v1/runtimes/rt-shared/status", headers={**hdr, "X-Tenant-Id": "tenant-b"}).json()["data"]["binding_id"] == "rb-b-active"
        _assert_forbidden_tenant_scope(
            client, _ALL_SEVEN_READ_PATHS, {**hdr, "X-Tenant-Id": "*"}, provider_calls, drift_calls
        )

    # 3. Authorized strict viewer still receives 503 when source is unconfigured or raising.
    def _boom() -> list[dict[str, Any]]:
        raise RuntimeError("runtime-manager down")

    for bad_provider in (None, _boom):
        with _real_port_runtime_bff(
            bad_provider,
            drift_reader=_binding_tagged_drift_reader(drift_calls),
            extract_identity=lambda _a: wild_primary,
        ) as (client, _ports):
            for path in (
                "/api/v1/runtimes/rt-shared/status",
                "/bff/runtimes/rt-shared",
                "/api/v1/runtime-bindings/rb-retired-v1",
                "/api/v1/operator/paper-live-drift/rt-shared",
            ):
                resp = client.get(path, headers=hdr)
                assert resp.status_code == 503, f"{path}: {resp.text}"
                assert resp.json()["error"]["code"] == "DEPENDENCY_UNAVAILABLE"

    # 4. Permissive multi-tenant and wildcard stub tokens require concrete tenant.
    stub_multi = {"Authorization": "Bearer op-a:operator:tenant-a,tenant-b"}
    stub_wild = {"Authorization": "Bearer op-a:operator:*"}
    with _real_port_runtime_bff(
        _provider,
        drift_reader=_binding_tagged_drift_reader(drift_calls),
    ) as (client, _ports):
        _assert_forbidden_tenant_scope(client, _ALL_SEVEN_READ_PATHS, stub_multi, provider_calls, drift_calls)
        _assert_forbidden_tenant_scope(client, _ALL_SEVEN_READ_PATHS, stub_wild, provider_calls, drift_calls)
        _assert_forbidden_tenant_scope(
            client, _ALL_SEVEN_READ_PATHS, {**stub_wild, "X-Tenant-Id": "*"}, provider_calls, drift_calls
        )
        assert client.get("/api/v1/runtimes/rt-shared/status", headers={**stub_multi, "X-Tenant-Id": "tenant-a"}).json()["data"]["binding_id"] == "rb-current-v5"
        assert client.get("/api/v1/runtimes/rt-shared/status", headers={**stub_wild, "X-Tenant-Id": "tenant-b"}).json()["data"]["binding_id"] == "rb-b-active"


def test_direct_ports_fail_closed_on_empty_allowed_tenants_and_cross_tenant_drift() -> None:
    from services.control_plane.bff.ports.reconciliation_drift_reads import (
        ReconciliationDriftReadsPort,
    )

    records = _tenant_matrix_records()
    calls: list[tuple[str | None, str | None]] = []
    drift_records = [
        {
            "id": "rec-a-v5",
            "runtime_id": "rt-shared",
            "binding_id": "rb-current-v5",
            "deployment_stage": "live",
            "generated_at": "2026-12-05T01:00:00Z",
            "plan_id": "plan-for-rb-current-v5",
            "delta_summary": {"baseline_metrics": {"sharpe": 1.2}, "observed_metrics": {"sharpe": 1.1}},
        },
        {
            "id": "rec-b",
            "runtime_id": "rt-shared",
            "binding_id": "rb-b-active",
            "deployment_stage": "live",
            "generated_at": "2026-12-05T01:00:00Z",
            "plan_id": "plan-for-rb-b-active",
            "delta_summary": {"baseline_metrics": {"sharpe": 1.0}, "observed_metrics": {"sharpe": 0.9}},
        },
    ]

    def _provider(*, binding_id: str | None = None, runtime_id: str | None = None) -> list[dict[str, Any]]:
        calls.append((binding_id, runtime_id))
        return [
            r
            for r in drift_records
            if (binding_id is None or r.get("binding_id") == binding_id)
            and (runtime_id is None or r.get("runtime_id") == runtime_id)
        ]

    ports = ReadSurfacePorts(
        persona_capital_runtime=PersonaCapitalRuntimeDomainPort(
            runtime_port=RuntimePort(runtime_bindings_provider=lambda: records)
        ),
        reconciliation_drift_reads=ReconciliationDriftReadsPort(
            records_provider=_provider, default_tenant_id="tenant-a"
        ),
    )

    assert ports.resolve_current_runtime_binding("rt-shared", allowed_tenants=()).status == "not_found"
    assert ports.get_paper_live_drift_report("rt-shared", allowed_tenants=()) is None
    assert calls == []

    report_a = ports.get_paper_live_drift_report("rt-shared", tenant_id="tenant-a")
    assert report_a is not None and report_a["binding_id"] == "rb-current-v5"
    assert calls == [("rb-current-v5", "rt-shared")]

    calls.clear()
    assert ports.get_paper_live_drift_report("rt-shared") is None
    assert calls == []


def test_runtime_router_syncs_policy_tenant_to_real_owner_reads_and_blocks_non_concrete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import urllib.parse
    import urllib.request
    from services.control_plane.bff.core import owner_reads
    from services.control_plane.bff.ports.persona_capital_runtime import DeploymentPlanPort
    from services.control_plane.bff.ports.reconciliation_drift_reads import (
        ReconciliationDriftReadsPort,
    )
    from services.runtime_auth_inbound import encode_jwt_hs256

    def _utc_now() -> str:
        return "2026-12-26T00:00:00Z"

    secret = "test-runtime-sync-secret"
    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")

    by_tenant: dict[str, list[dict[str, Any]]] = {
        "tenant-a": [
            {
                "binding_id": "rb-retired-a",
                "runtime_binding_id": "rb-retired-a",
                "runtime_id": "rt-sync",
                "status": "retired",
                "retired_at": "2026-12-01T00:00:00Z",
                "deployment_mode": "live",
                "plan_id": "plan-a",
                "metadata": {"tenant_id": "tenant-a"},
            },
            {
                "binding_id": "rb-current-a",
                "runtime_binding_id": "rb-current-a",
                "runtime_id": "rt-sync",
                "status": "active",
                "deployment_mode": "live",
                "plan_id": "plan-a",
                "metadata": {"tenant_id": "tenant-a"},
            },
        ],
        "tenant-b": [
            {
                "binding_id": "rb-retired-b",
                "runtime_binding_id": "rb-retired-b",
                "runtime_id": "rt-sync",
                "status": "retired",
                "retired_at": "2026-12-01T00:00:00Z",
                "deployment_mode": "live",
                "plan_id": "plan-b",
                "metadata": {"tenant_id": "tenant-b"},
            },
            {
                "binding_id": "rb-current-b",
                "runtime_binding_id": "rb-current-b",
                "runtime_id": "rt-sync",
                "status": "active",
                "deployment_mode": "live",
                "plan_id": "plan-b",
                "metadata": {"tenant_id": "tenant-b"},
            },
        ],
    }
    plans_by_tenant: dict[str, list[dict[str, Any]]] = {
        "tenant-a": [{"plan_id": "plan-a", "id": "plan-a", "tenant_id": "tenant-a", "status": "approved"}],
        "tenant-b": [{"plan_id": "plan-b", "id": "plan-b", "tenant_id": "tenant-b", "status": "approved"}],
    }
    drift_by_tenant: dict[str, list[dict[str, Any]]] = {
        "tenant-a": [
            {
                "id": "rec-a",
                "tenant_id": "tenant-a",
                "runtime_id": "rt-sync",
                "binding_id": "rb-current-a",
                "deployment_stage": "live",
                "generated_at": "2026-12-05T00:00:00Z",
                "plan_id": "plan-a",
            }
        ],
        "tenant-b": [
            {
                "id": "rec-b",
                "tenant_id": "tenant-b",
                "runtime_id": "rt-sync",
                "binding_id": "rb-current-b",
                "deployment_stage": "live",
                "generated_at": "2026-12-05T00:00:00Z",
                "plan_id": "plan-b",
            }
        ],
    }

    outbound: list[tuple[str, str | None]] = []

    class _FakeResp:
        def __init__(self, body: Any) -> None:
            self.status = 200
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> _FakeResp:
        url = req.full_url
        req_tenant = req.headers.get("X-tenant-id") or req.headers.get("X-Tenant-Id")
        outbound.append((url, req_tenant))
        if req_tenant == "*":
            raise AssertionError("literal '*' must never be forwarded downstream")
        if url.endswith("/health"):
            return _FakeResp({"status": "ok"})
        if "/api/runtime-bindings" in url:
            return _FakeResp({"bindings": by_tenant.get(req_tenant or "", [])})
        if "/api/deployment/plans" in url:
            return _FakeResp(plans_by_tenant.get(req_tenant or "", []))
        if "/api/reconciliation-drift/reconciliation-records" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            bid = (qs.get("binding_id") or [None])[0]
            rows = [
                r for r in drift_by_tenant.get(req_tenant or "", [])
                if bid is None or r["binding_id"] == bid
            ]
            return _FakeResp(rows)
        return _FakeResp([])

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    ports = ReadSurfacePorts(
        persona_capital_runtime=PersonaCapitalRuntimeDomainPort(
            deployment_port=DeploymentPlanPort(
                plans_provider=lambda: owner_reads.read_records(
                    lambda p: f"http://deployment{p}",
                    "/api/deployment/plans",
                )
            ),
            runtime_port=RuntimePort(
                runtime_bindings_provider=lambda: owner_reads.read_records(
                    lambda p: f"http://runtime-manager{p}",
                    "/api/runtime-bindings",
                    "bindings",
                )
            ),
        ),
        reconciliation_drift_reads=ReconciliationDriftReadsPort(
            base_url="http://reconciliation-drift",
        ),
    )

    def _dataset_surface_status(
        ds: str,
        snapshot_at: str | None = None,
        has_data: bool | None = None,
        missing_message: str | None = None,
    ) -> dict[str, Any]:
        src = ports.dataset_source(ds)
        return {
            "status": "unavailable" if src in ("missing", "unavailable") or has_data is False else "ok",
            "source": src,
            "snapshot_at": snapshot_at or _utc_now(),
        }

    observed_post_tenant: list[str | None] = []
    router = create_runtime_router(
        read_surface=ports,
        dependencies={
            "_extract_identity": auth_policy.extract_identity,
            "_require_read_role": auth_policy.require_read_role,
            "utc_now": _utc_now,
            "_dataset_surface_status": _dataset_surface_status,
            "_read_surface_meta": lambda ds, sk, snapshot_at=None, surface=None, total=None, **kw: {
                "snapshot_at": snapshot_at or _utc_now(),
                "surfaces": {sk: surface or _dataset_surface_status(ds, snapshot_at=snapshot_at)},
                **({"total": total} if total is not None else {}),
            },
            "_aggregate_group_surface": lambda key, surfaces, snapshot_at=None, unavailable_message=None, degraded_message=None: {
                "status": "ok" if all(s.get("status") == "ok" for s in surfaces) else "degraded",
                "source": "bff_composed",
            },
            "_snapshot_meta": lambda s: {"snapshot_at": s},
            "_page_slice": lambda items, tok, size: (items[:size], None),
            "_meta_staleness": lambda: None,
            "_bff_error": auth_policy.bff_error,
            "_raise_if_read_surface_unavailable": lambda surface, label="": None,
            "_alert_target_ref": lambda surface_id, label, href, target_id=None: {
                "surface_id": surface_id,
                "label": label,
                "href": href,
                **({"target_id": target_id} if target_id else {}),
            },
            "_deployment_review_href": lambda p: f"/operator/deployment-review?plan={p}",
            "_incident_detail_href": lambda i: f"/operator/incidents/{i}",
            "_GOVERNANCE_APPROVAL_QUEUE_ROUTE": "/governance-approval-queue",
        },
    )
    app = FastAPI()

    @app.middleware("http")
    async def _capture_restored_tenant(request: Any, call_next: Any) -> Any:
        try:
            return await call_next(request)
        finally:
            observed_post_tenant.append(owner_reads.selected_tenant.get())

    app.add_middleware(OwnerReadContextMiddleware)

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Any, exc: HTTPException) -> JSONResponse:
        content = exc.detail if isinstance(exc.detail, (dict, list)) else {"detail": exc.detail}
        return JSONResponse(status_code=exc.status_code, content=content)

    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)

    def _jwt(claims: dict[str, Any]) -> str:
        return encode_jwt_hs256({"sub": "u-1", "roles": ["viewer"], **claims}, secret=secret)

    # 1. Primary tenant-a, allowed [a, b], env default tenant-b, headerless -> owner receives tenant-b.
    tok_ab = _jwt({"tenant_id": "tenant-a", "allowed_tenants": ["tenant-a", "tenant-b"]})
    hdr_ab = {"Authorization": f"Bearer {tok_ab}"}
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "tenant-b")
    routes_b = (
        "/api/v1/runtime-bindings",
        "/bff/runtimes",
        "/api/v1/runtimes/rt-sync/status",
        "/bff/runtimes/rt-sync",
        "/api/v1/runtime-bindings/rb-retired-b",
        "/bff/runtimes/rb-retired-b",
        "/api/v1/operator/paper-live-drift/rt-sync",
    )
    for path in routes_b:
        outbound.clear()
        observed_post_tenant.clear()
        resp = client.get(path, headers=hdr_ab)
        assert resp.status_code == 200, f"{path}: {resp.text}"
        scoped_calls = [(u, t) for u, t in outbound if not u.endswith("/health")]
        assert scoped_calls and all(t == "tenant-b" for _u, t in scoped_calls), f"{path}: {outbound}"
        assert observed_post_tenant == [None], f"{path}: {observed_post_tenant}"
        if path.endswith("/status") or path == "/bff/runtimes/rt-sync":
            assert resp.json()["data"]["binding_id"] == "rb-current-b"
        elif path == "/api/v1/runtime-bindings/rb-retired-b":
            assert resp.json()["data"]["deployment_plan"]["plan_id"] == "plan-b"
        elif path.endswith("paper-live-drift/rt-sync"):
            assert resp.json()["plan_ref"]["plan_id"] == "plan-b"
            assert any("/api/deployment/plans" in u for u, _t in scoped_calls)
            assert any("/api/reconciliation-drift/reconciliation-records" in u for u, _t in scoped_calls)

    # Also verify restoration after 404.
    observed_post_tenant.clear()
    assert client.get("/api/v1/runtimes/rt-missing/status", headers=hdr_ab).status_code == 404
    assert observed_post_tenant == [None]

    # 2. Explicit X-Tenant-Id: tenant-a overrides env default -> owner receives tenant-a.
    routes_a = (
        "/api/v1/runtime-bindings",
        "/bff/runtimes",
        "/api/v1/runtimes/rt-sync/status",
        "/bff/runtimes/rt-sync",
        "/api/v1/runtime-bindings/rb-retired-a",
        "/bff/runtimes/rb-retired-a",
        "/api/v1/operator/paper-live-drift/rt-sync",
    )
    for path in routes_a:
        outbound.clear()
        observed_post_tenant.clear()
        resp = client.get(path, headers={**hdr_ab, "X-Tenant-Id": "tenant-a"})
        assert resp.status_code == 200, f"{path}: {resp.text}"
        scoped_calls = [(u, t) for u, t in outbound if not u.endswith("/health")]
        assert scoped_calls and all(t == "tenant-a" for _u, t in scoped_calls), f"{path}: {outbound}"
        assert observed_post_tenant == ["tenant-a"]
        if path.endswith("/status") or path == "/bff/runtimes/rt-sync":
            assert resp.json()["data"]["binding_id"] == "rb-current-a"
        elif path == "/api/v1/runtime-bindings/rb-retired-a":
            assert resp.json()["data"]["deployment_plan"]["plan_id"] == "plan-a"
        elif path.endswith("paper-live-drift/rt-sync"):
            assert resp.json()["plan_ref"]["plan_id"] == "plan-a"
            assert any("/api/deployment/plans" in u for u, _t in scoped_calls)
            assert any("/api/reconciliation-drift/reconciliation-records" in u for u, _t in scoped_calls)

    # 3. Multi-tenant without primary and wildcard without primary -> 403 (never 503), 0 outbound.
    _clear_default_tenant_env(monkeypatch)
    tok_multi_no_primary = _jwt({"allowed_tenants": ["tenant-a", "tenant-b"]})
    tok_wild_no_primary = _jwt({"allowed_tenants": ["*"]})
    tok_wild_primary = _jwt({"tenant_id": "tenant-a", "allowed_tenants": ["*"]})

    for tok, hdr_override in (
        (tok_multi_no_primary, {}),
        (tok_wild_no_primary, {}),
        (tok_wild_no_primary, {"X-Tenant-Id": "*"}),
        (tok_wild_primary, {"X-Tenant-Id": "*"}),
    ):
        for path in routes_b:
            outbound.clear()
            observed_post_tenant.clear()
            resp = client.get(path, headers={"Authorization": f"Bearer {tok}", **hdr_override})
            assert resp.status_code == 403, f"{path} {hdr_override}: {resp.text}"
            assert resp.json()["error"]["details"]["precondition_failed"] == "tenant_scope"
            assert outbound == []

    # Concrete X-Tenant-Id on multi/wildcard without primary forwards that concrete tenant.
    for tok in (tok_multi_no_primary, tok_wild_no_primary):
        outbound.clear()
        resp = client.get(
            "/api/v1/runtimes/rt-sync/status",
            headers={"Authorization": f"Bearer {tok}", "X-Tenant-Id": "tenant-b"},
        )
        assert resp.status_code == 200 and resp.json()["data"]["binding_id"] == "rb-current-b"
        assert outbound and all(t == "tenant-b" for _u, t in outbound)


def test_runtime_binding_tenant_intersection_semantics() -> None:
    from services.control_plane.bff.ports.persona_capital_runtime import (
        runtime_binding_matches_tenant,
        select_current_runtime_binding,
    )

    rec_a = {
        "binding_id": "current-a",
        "runtime_id": "r",
        "status": "active",
        "metadata": {"tenant_id": "a"},
    }
    rec_b = {
        "binding_id": "current-b",
        "runtime_id": "r",
        "status": "active",
        "metadata": {"tenant_id": "b"},
    }
    records = [rec_a, rec_b]
    rt_port = RuntimePort(runtime_bindings_provider=lambda: records)
    ports = ReadSurfacePorts(
        persona_capital_runtime=PersonaCapitalRuntimeDomainPort(runtime_port=rt_port)
    )

    for tenant_id, allowed_tenants, expected_match_a, expected_status in (
        ("a", (), False, "not_found"),
        ("a", ("b",), False, "not_found"),
        ("a", ("a", "b"), True, "found"),
        ("a", ("*",), True, "found"),
        ("*", ("*",), False, "not_found"),
    ):
        assert runtime_binding_matches_tenant(rec_a, tenant_id=tenant_id, allowed_tenants=allowed_tenants) is expected_match_a
        sel = select_current_runtime_binding(records, "r", tenant_id=tenant_id, allowed_tenants=allowed_tenants)
        res_rt = rt_port.resolve_current_runtime_binding("r", tenant_id=tenant_id, allowed_tenants=allowed_tenants)
        res_ports = ports.resolve_current_runtime_binding("r", tenant_id=tenant_id, allowed_tenants=allowed_tenants)
        for res in (sel, res_rt, res_ports):
            assert res.status == expected_status, (tenant_id, allowed_tenants, res)
            if expected_status == "found":
                assert res.binding is not None and res.binding["binding_id"] == "current-a"


def test_direct_drift_port_enforces_scope_for_explicit_historical_and_unresolved_reads() -> None:
    from services.control_plane.bff.ports.reconciliation_drift_reads import (
        ReconciliationDriftReadsPort,
    )

    bindings = [
        {"binding_id": "current-a", "runtime_id": "r", "status": "active", "metadata": {"tenant_id": "a"}},
        {
            "binding_id": "past-a",
            "runtime_id": "r",
            "status": "retired",
            "retired_at": "2026-12-01T00:00:00Z",
            "metadata": {"tenant_id": "a"},
        },
        {
            "binding_id": "past-b",
            "runtime_id": "r",
            "status": "retired",
            "retired_at": "2026-12-01T00:00:00Z",
            "metadata": {"tenant_id": "b"},
        },
    ]
    drift_records = [
        {
            "id": "d-past-a",
            "tenant_id": "a",
            "runtime_id": "r",
            "binding_id": "past-a",
            "deployment_stage": "live",
            "generated_at": "2026-12-01T01:00:00Z",
            "plan_id": "plan-past-a",
        },
        {
            "id": "d-past-b",
            "tenant_id": "b",
            "runtime_id": "r",
            "binding_id": "past-b",
            "deployment_stage": "live",
            "generated_at": "2026-12-01T01:00:00Z",
            "plan_id": "plan-past-b",
        },
    ]

    def _make_ports(default_tenant_id: str) -> tuple[ReadSurfacePorts, list[tuple[str | None, str | None, str | None]]]:
        calls: list[tuple[str | None, str | None, str | None]] = []

        def _provider(
            *, binding_id: str | None = None, runtime_id: str | None = None, tenant_id: str | None = None
        ) -> list[dict[str, Any]]:
            calls.append((binding_id, runtime_id, tenant_id))
            return [
                r
                for r in drift_records
                if (tenant_id is None or r.get("tenant_id") == tenant_id)
                and (binding_id is None or r.get("binding_id") == binding_id)
                and (runtime_id is None or r.get("runtime_id") == runtime_id)
            ]

        ports = ReadSurfacePorts(
            persona_capital_runtime=PersonaCapitalRuntimeDomainPort(
                runtime_port=RuntimePort(runtime_bindings_provider=lambda: bindings)
            ),
            reconciliation_drift_reads=ReconciliationDriftReadsPort(
                records_provider=_provider, default_tenant_id=default_tenant_id
            ),
        )
        return ports, calls

    ports_b, calls_b = _make_ports("b")

    # Cross-tenant / empty / disjoint explicit historical queries return None without calling provider.
    for kwargs in (
        {"binding_id": "past-b", "tenant_id": "a"},
        {"binding_id": "past-b", "allowed_tenants": ()},
        {"binding_id": "past-b", "tenant_id": "b", "allowed_tenants": ("a",)},
        {"binding_id": "past-b", "resolve_binding": False, "tenant_id": "a"},
        {"resolve_binding": False, "tenant_id": "a"},
        {"resolve_binding": False, "allowed_tenants": ()},
        {"resolve_binding": False, "tenant_id": "a", "allowed_tenants": ("b",)},
    ):
        calls_b.clear()
        assert ports_b.get_paper_live_drift_report("r", **kwargs) is None, kwargs
        assert calls_b == [], kwargs

    # Mock drift port returning foreign-tenant or tenantless report under resolve_binding=False fails closed.
    for bad_report in (
        {"runtime_id": "r", "binding_id": "past-b", "tenant_id": "b"},
        {"runtime_id": "r", "binding_id": "past-b"},
    ):
        class _FakeDrift:
            def get_paper_live_drift_report(self, **kw: Any) -> dict[str, Any]:
                return dict(bad_report)

        fake_ports = ReadSurfacePorts(
            persona_capital_runtime=PersonaCapitalRuntimeDomainPort(
                runtime_port=RuntimePort(runtime_bindings_provider=lambda: bindings)
            ),
            reconciliation_drift_reads=_FakeDrift(),
        )
        assert fake_ports.get_paper_live_drift_report("r", resolve_binding=False, tenant_id="a") is None

    # Authorized historical queries remain intact.
    for kwargs in (
        {"binding_id": "past-b", "tenant_id": "b"},
        {"binding_id": "past-b", "allowed_tenants": ("a", "b")},
        {"binding_id": "past-b", "resolve_binding": False, "tenant_id": "b"},
        {"binding_id": "past-b"},
    ):
        rep = ports_b.get_paper_live_drift_report("r", **kwargs)
        assert rep is not None and rep["binding_id"] == "past-b" and rep["tenant_id"] == "b", kwargs

    ports_a, _calls_a = _make_ports("a")
    rep_a = ports_a.get_paper_live_drift_report("r", binding_id="past-a", tenant_id="a")
    assert rep_a is not None and rep_a["binding_id"] == "past-a" and rep_a["tenant_id"] == "a"


def test_direct_ports_sync_authorized_owner_read_tenant_before_first_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error
    import urllib.request
    from services.control_plane.bff.core import owner_reads
    from services.control_plane.bff.ports.reconciliation_drift_reads import (
        ReconciliationDriftReadsPort,
    )
    from services.runtime_auth_inbound import encode_jwt_hs256

    secret = "test-direct-port-tenant-sync-secret"
    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")

    bindings_by_tenant: dict[str, list[dict[str, Any]]] = {
        t: [
            {
                "binding_id": f"retired-{t}",
                "runtime_binding_id": f"retired-{t}",
                "runtime_id": "r",
                "status": "retired",
                "retired_at": "2026-12-01T00:00:00Z",
                "deployment_mode": "live",
                "metadata": {"tenant_id": t},
            },
            {
                "binding_id": f"active-{t}",
                "runtime_binding_id": f"active-{t}",
                "runtime_id": "r",
                "status": "active",
                "deployment_mode": "live",
                "metadata": {"tenant_id": t},
            },
        ]
        for t in ("a", "b")
    }
    drift_records = [
        {
            "id": f"d-{kind}-{t}",
            "tenant_id": t,
            "runtime_id": "r",
            "binding_id": f"{kind}-{t}",
            "deployment_stage": "live",
            "generated_at": "2026-12-05T00:00:00Z",
            "plan_id": f"plan-{kind}-{t}",
        }
        for t in ("a", "b")
        for kind in ("active", "retired")
    ]

    rm_calls: list[tuple[str, str | None]] = []
    drift_calls: list[tuple[str | None, str | None, str | None]] = []
    fail_rm = {"enabled": False}
    drift_exc: dict[str, Exception | None] = {"value": None}

    class _FakeResp:
        def __init__(self, body: Any) -> None:
            self.status = 200
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> _FakeResp:
        req_tenant = req.headers.get("X-tenant-id") or req.headers.get("X-Tenant-Id")
        assert req_tenant != "*", "literal '*' must never be forwarded to Runtime Manager"
        rm_calls.append((req.full_url, req_tenant))
        if fail_rm["enabled"]:
            raise urllib.error.URLError("down")
        return _FakeResp({"bindings": bindings_by_tenant.get(req_tenant or "", [])})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    def _records_provider(
        *, binding_id: str | None = None, runtime_id: str | None = None, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        drift_calls.append((binding_id, runtime_id, tenant_id))
        if drift_exc["value"] is not None:
            raise drift_exc["value"]
        return [
            r
            for r in drift_records
            if (tenant_id is None or r.get("tenant_id") == tenant_id)
            and (binding_id is None or r.get("binding_id") == binding_id)
            and (runtime_id is None or r.get("runtime_id") == runtime_id)
        ]

    rt_port = RuntimePort(
        runtime_bindings_provider=lambda: owner_reads.read_records(
            lambda p: f"http://runtime-manager{p}",
            "/api/runtime-bindings",
            "bindings",
        )
    )
    ports = ReadSurfacePorts(
        persona_capital_runtime=PersonaCapitalRuntimeDomainPort(runtime_port=rt_port),
        reconciliation_drift_reads=ReconciliationDriftReadsPort(
            records_provider=_records_provider,
            default_tenant_id="a",
        ),
    )

    token = encode_jwt_hs256(
        {"sub": "u-direct", "roles": ["viewer"], "tenant_id": "a", "allowed_tenants": ["a", "b"]},
        secret=secret,
    )
    auth_tok = owner_reads.authorization.set(f"Bearer {token}")
    try:
        for initial_selected in (None, "a", "b"):
            sel_tok = owner_reads.selected_tenant.set(initial_selected)
            try:
                # 1. Current binding drift report (no binding_id).
                rm_calls.clear()
                drift_calls.clear()
                rep = ports.get_paper_live_drift_report("r", tenant_id="b", allowed_tenants=("a", "b"))
                assert rep is not None and rep["binding_id"] == "active-b" and rep["tenant_id"] == "b"
                assert rm_calls and all(t == "b" for _u, t in rm_calls)
                assert drift_calls == [("active-b", "r", "b")]
                assert owner_reads.selected_tenant.get() == initial_selected

                # 2. Explicit historical binding drift report.
                rm_calls.clear()
                drift_calls.clear()
                rep = ports.get_paper_live_drift_report(
                    "r", binding_id="retired-b", tenant_id="b", allowed_tenants=("a", "b")
                )
                assert rep is not None and rep["binding_id"] == "retired-b" and rep["tenant_id"] == "b"
                assert rm_calls and all(t == "b" for _u, t in rm_calls)
                assert drift_calls == [("retired-b", "r", "b")]
                assert owner_reads.selected_tenant.get() == initial_selected

                # 3. Explicit historical binding drift report with resolve_binding=False.
                rm_calls.clear()
                drift_calls.clear()
                rep = ports.get_paper_live_drift_report(
                    "r",
                    binding_id="retired-b",
                    tenant_id="b",
                    allowed_tenants=("a", "b"),
                    resolve_binding=False,
                )
                assert rep is not None and rep["binding_id"] == "retired-b" and rep["tenant_id"] == "b"
                assert rm_calls and all(t == "b" for _u, t in rm_calls)
                assert drift_calls == [("retired-b", "r", "b")]
                assert owner_reads.selected_tenant.get() == initial_selected

                # 4. Direct resolve_current_runtime_binding on ReadSurfacePorts and RuntimePort.
                for resolver in (ports.resolve_current_runtime_binding, rt_port.resolve_current_runtime_binding):
                    rm_calls.clear()
                    res = resolver("r", tenant_id="b", allowed_tenants=("a", "b"))
                    assert res.status == "found" and res.binding is not None
                    assert res.binding["binding_id"] == "active-b"
                    assert rm_calls and all(t == "b" for _u, t in rm_calls)
                    assert owner_reads.selected_tenant.get() == initial_selected

                # 5. Single-concrete allowed_tenants=("b",) without explicit tenant_id.
                rm_calls.clear()
                drift_calls.clear()
                rep = ports.get_paper_live_drift_report("r", allowed_tenants=("b",))
                assert rep is not None and rep["binding_id"] == "active-b" and rep["tenant_id"] == "b"
                assert rm_calls and all(t == "b" for _u, t in rm_calls)
                assert drift_calls == [("active-b", "r", "b")]
                assert owner_reads.selected_tenant.get() == initial_selected

                rm_calls.clear()
                drift_calls.clear()
                rep = ports.get_paper_live_drift_report("r", binding_id="retired-b", allowed_tenants=("b",))
                assert rep is not None and rep["binding_id"] == "retired-b" and rep["tenant_id"] == "b"
                assert rm_calls and all(t == "b" for _u, t in rm_calls)
                assert drift_calls == [("retired-b", "r", "b")]
                assert owner_reads.selected_tenant.get() == initial_selected
            finally:
                owner_reads.selected_tenant.reset(sel_tok)

        # Unauthorized, disjoint, empty, wildcard, and JWT-rejected scopes.
        for initial_selected in (None, "a"):
            sel_tok = owner_reads.selected_tenant.set(initial_selected)
            try:
                for bad_scope in (
                    {"tenant_id": "b", "allowed_tenants": ("a",)},
                    {"tenant_id": "b", "allowed_tenants": ()},
                    {"tenant_id": "*", "allowed_tenants": ("*",)},
                ):
                    rm_calls.clear()
                    drift_calls.clear()
                    assert ports.get_paper_live_drift_report("r", **bad_scope) is None, bad_scope
                    assert ports.resolve_current_runtime_binding("r", **bad_scope).status == "not_found", bad_scope
                    assert rt_port.resolve_current_runtime_binding("r", **bad_scope).status == "not_found", bad_scope
                    assert rm_calls == [] and drift_calls == [], bad_scope
                    assert owner_reads.selected_tenant.get() == initial_selected

                # Tenant 'c' passes caller-supplied allowed_tenants but is rejected by JWT bound_tenant.
                c_scope = {"tenant_id": "c", "allowed_tenants": ("a", "b", "c")}
                rm_calls.clear()
                drift_calls.clear()
                assert ports.get_paper_live_drift_report("r", **c_scope) is None
                assert ports.get_paper_live_drift_report("r", binding_id="retired-b", **c_scope) is None
                assert rm_calls == [] and drift_calls == []
                assert owner_reads.selected_tenant.get() == initial_selected

                with pytest.raises(HTTPException) as exc_info:
                    ports.get_paper_live_drift_report("r", resolve_binding=False, **c_scope)
                assert exc_info.value.status_code == 403
                assert rm_calls == [] and drift_calls == []
                assert owner_reads.selected_tenant.get() == initial_selected

                # Early return: foreign binding ID under tenant b.
                rm_calls.clear()
                drift_calls.clear()
                assert (
                    ports.get_paper_live_drift_report(
                        "r", binding_id="retired-a", tenant_id="b", allowed_tenants=("a", "b")
                    )
                    is None
                )
                assert rm_calls and all(t == "b" for _u, t in rm_calls)
                assert drift_calls == []
                assert owner_reads.selected_tenant.get() == initial_selected

                # Early return: Runtime Manager transport failure.
                rm_calls.clear()
                drift_calls.clear()
                fail_rm["enabled"] = True
                try:
                    assert (
                        ports.get_paper_live_drift_report("r", tenant_id="b", allowed_tenants=("a", "b"))
                        is None
                    )
                finally:
                    fail_rm["enabled"] = False
                assert drift_calls == []
                assert owner_reads.selected_tenant.get() == initial_selected

                # Exception propagation from drift provider restores selected_tenant.
                rm_calls.clear()
                drift_calls.clear()
                drift_exc["value"] = HTTPException(status_code=403, detail="denied")
                try:
                    with pytest.raises(HTTPException) as exc_info:
                        ports.get_paper_live_drift_report("r", tenant_id="b", allowed_tenants=("a", "b"))
                    assert exc_info.value.status_code == 403
                finally:
                    drift_exc["value"] = None
                assert owner_reads.selected_tenant.get() == initial_selected
            finally:
                owner_reads.selected_tenant.reset(sel_tok)
    finally:
        owner_reads.authorization.reset(auth_tok)


def test_runtime_port_and_routes_map_exhausted_deadline_and_cache_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from services.control_plane.bff.core import owner_reads
    from services.control_plane.bff.ports.reconciliation_drift_reads import (
        ReconciliationDriftReadsPort,
    )

    _clear_default_tenant_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")

    records = [
        {
            "binding_id": "b",
            "runtime_binding_id": "b",
            "runtime_id": "r",
            "status": "active",
            "deployment_mode": "paper",
            "deployment_stage": "paper",
            "metadata": {"tenant_id": "tenant-a"},
        }
    ]
    provider_calls = 0
    drift_calls: list[tuple[str | None, str | None]] = []

    def _provider() -> list[dict[str, Any]]:
        nonlocal provider_calls
        provider_calls += 1
        return list(records)

    def _drift_reader(bid: str | None, rid: str | None) -> dict[str, Any] | None:
        drift_calls.append((bid, rid))
        return {"runtime_id": rid, "binding_id": bid, "tenant_id": "tenant-a"}

    # 1. Direct RuntimePort and ReadSurfacePorts under exhausted management_read_deadline.
    rt_port = RuntimePort(runtime_bindings_provider=_provider)
    ports = ReadSurfacePorts(
        persona_capital_runtime=PersonaCapitalRuntimeDomainPort(runtime_port=rt_port),
        reconciliation_drift_reads=ReconciliationDriftReadsPort(
            records_provider=lambda *, binding_id=None, runtime_id=None, tenant_id=None: (
                drift_calls.append((binding_id, runtime_id)) or []
            ),
            default_tenant_id="tenant-a",
        ),
    )

    cache_tok = owner_reads.request_read_cache.set({})
    dead_tok = owner_reads.management_read_deadline.set(time.monotonic() - 0.5)
    try:
        with owner_reads.capture_narrow_port_unavailable() as sink:
            status = rt_port.get_surface_status()
            assert status["status"] == "unavailable"
            assert status["source"] == "unavailable"
            assert len(sink) == 1 and sink[0][0] == "pcr_runtime_bindings" and isinstance(sink[0][1], TimeoutError)

        assert rt_port.list_runtime_bindings() == []

        with owner_reads.capture_narrow_port_unavailable() as sink:
            assert rt_port.get_runtime_binding("b") is None
            assert len(sink) == 1 and sink[0][0] == "pcr_runtime_bindings" and isinstance(sink[0][1], TimeoutError)

        with owner_reads.capture_narrow_port_unavailable() as sink:
            assert rt_port.get_runtime_binding_by_runtime_id("r") is None
            assert len(sink) == 1 and sink[0][0] == "pcr_runtime_bindings" and isinstance(sink[0][1], TimeoutError)

        with owner_reads.capture_narrow_port_unavailable() as sink:
            res_rt = rt_port.resolve_current_runtime_binding("r")
            assert res_rt.status == "unavailable"
            assert res_rt.source == "unavailable"
            assert "owner read budget exhausted" in (res_rt.error or "")
            assert len(sink) == 1 and sink[0][0] == "pcr_runtime_bindings" and isinstance(sink[0][1], TimeoutError)

        res_ports = ports.resolve_current_runtime_binding("r")
        assert res_ports.status == "unavailable"
        assert res_ports.source == "unavailable"
        assert "owner read budget exhausted" in (res_ports.error or "")

        assert ports.get_paper_live_drift_report("r") is None
        assert ports.get_paper_live_drift_report("r", tenant_id="tenant-a") is None
        assert ports.get_paper_live_drift_report("r", binding_id="b", tenant_id="tenant-a") is None
        assert drift_calls == []
        assert provider_calls == 0
    finally:
        owner_reads.management_read_deadline.reset(dead_tok)
        owner_reads.request_read_cache.reset(cache_tok)

    # 2. Cache-level unconfigured error maps to 'missing' without recording narrow-port unavailability.
    unconfigured_key = ("pcr_runtime_bindings", id(rt_port), owner_reads.selected_tenant.get())
    cache_tok = owner_reads.request_read_cache.set(
        {unconfigured_key: (False, RuntimeError("runtime-manager unconfigured"))}
    )
    try:
        with owner_reads.capture_narrow_port_unavailable() as sink:
            status = rt_port.get_surface_status()
            assert status["status"] == "unavailable"
            assert status["source"] == "missing"
            assert rt_port.get_runtime_binding("b") is None
            assert rt_port.get_runtime_binding_by_runtime_id("r") is None
            res_missing = rt_port.resolve_current_runtime_binding("r")
            assert res_missing.status == "unavailable"
            assert res_missing.source == "missing"
            assert "unconfigured" in (res_missing.error or "").lower()
            assert sink == []
        assert provider_calls == 0
    finally:
        owner_reads.request_read_cache.reset(cache_tok)

    # 3. Mounted routes (including drift) return 503 / unavailable list instead of 500 under exhausted deadline.
    headers = {"Authorization": "Bearer op-a:operator:tenant-a"}
    provider_calls = 0
    drift_calls.clear()
    with _real_port_runtime_bff(_provider, drift_reader=_drift_reader) as (client, _ports):
        cache_tok = owner_reads.request_read_cache.set({})
        dead_tok = owner_reads.management_read_deadline.set(time.monotonic() - 0.5)
        try:
            for path in (
                "/api/v1/runtimes/r/status",
                "/bff/runtimes/r",
                "/api/v1/runtime-bindings/b",
                "/api/v1/operator/paper-live-drift/r",
            ):
                resp = client.get(path, headers=headers)
                assert resp.status_code == 503, f"{path}: {resp.status_code} {resp.text}"
                assert resp.json()["error"]["code"] == "DEPENDENCY_UNAVAILABLE"

            rt01 = client.get("/api/v1/runtime-bindings", headers=headers)
            assert rt01.status_code == 200, rt01.text
            assert rt01.json()["data"] == []
            assert rt01.json()["meta"]["surfaces"]["runtime_binding_list"]["status"] == "unavailable"

            bff_list = client.get("/bff/runtimes", headers=headers)
            assert bff_list.status_code == 200, bff_list.text
            assert bff_list.json()["items"] == []
            assert bff_list.json()["meta"]["surfaces"]["runtimes"]["status"] == "unavailable"

            assert drift_calls == []
            assert provider_calls == 0
        finally:
            owner_reads.management_read_deadline.reset(dead_tok)
            owner_reads.request_read_cache.reset(cache_tok)

        assert owner_reads.request_read_cache.get() is None
        assert owner_reads.management_read_deadline.get() is None

        recovered = client.get("/api/v1/runtimes/r/status", headers=headers)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["data"]["binding_id"] == "b"
