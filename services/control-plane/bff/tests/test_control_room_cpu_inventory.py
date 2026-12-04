"""Control-room six-read CPU, owner-read, and payload inventory for BFF-CONTROL-ROOM-CPU-INVENTORY-20261204.

Measurement-only harness extending the existing hosted-scale loopback fixture in
``test_cockpit_hosted_scale_routes.py`` and ``test_cockpit_idle_and_routes_cpu.py``.
Never imports ``bff.main``, never touches remote hosts or SSH, and adds no
wall-clock assertions to any required check.

Set ``CONTROL_ROOM_CPU_INVENTORY_OUTPUT=/path/to/out.json`` to run the opt-in
full calibration, multi-thread CPU profile, owner-read audit, payload-byte
breakdown, and counterfactual candidate-fix measurements.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
import json
import os
from pathlib import Path
import statistics
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import pytest

from services.control_plane.bff.command_adapters import base as cmd_base
from services.control_plane.bff.console_gap import datasources as ds_mod
from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests import test_cockpit_idle_and_routes_cpu as idle_mod
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source

# Re-export fixtures from test_cockpit_hosted_scale_routes so pytest discovers them here.
hosted_scale_client = hs.hosted_scale_client
calibrated_control_room_client = hs.calibrated_control_room_client

SIX_CONTROL_ROOM_ROUTES: Tuple[str, ...] = hs.CONTROL_ROOM_SIX_ROUTES
SOLO_SECTION_ROUTES: Tuple[str, ...] = (
    "/api/v1/operator/health-status",
    "/api/v1/operator/home",
    "/bff/management/trading-pulse",
    "/bff/management/human-inbox",
    "/bff/alerts",
)

# Hosted facts recorded 2026-12-04 on Root 47274656383 (BFF 0f3c8acc0, FE 026a5f390)
HOSTED_REFERENCE: Dict[str, Any] = {
    "release": {"root_run_id": "47274656383", "bff_sha": "0f3c8acc0", "fe_sha": "026a5f390"},
    "concurrent_six_reads": {
        "rounds": 10,
        "median_slowest_ms": 3342,
        "max_slowest_ms": 4401,
        "median_bff_cpu_s": 3.14,
        "max_bff_cpu_s": 3.31,
        "idle_cpu_per_s": 0.0635,
        "estimated_net_bff_cpu_s": 2.93,
        "cockpit_read_timeout_rounds": 7,
        "persona_readiness_timeout_rounds": 6,
    },
    "solo_routes": {
        "/bff/management/cockpit": {"median_wall_ms": 2139, "median_net_cpu_s": 0.99, "bytes": 124212},
        "/bff/management/portfolio-book": {"median_wall_ms": 1093, "median_net_cpu_s": 0.49, "bytes": 8112},
        "/bff/management/quarterly-ranking": {"median_wall_ms": 1138, "median_net_cpu_s": 0.54, "bytes": 39757},
        "/bff/management/quarterly-ranking/formula": {"median_wall_ms": 83, "median_net_cpu_s": 0.04, "bytes": 6225},
        "/bff/management/shell-summary": {"median_wall_ms": 1332, "median_net_cpu_s": 0.50, "bytes": 1380},
        "/bff/management/data-sources/summary?page_size=200": {"median_wall_ms": 1145, "median_net_cpu_s": 0.11, "bytes": 7572},
    },
    "solo_section_routes": {
        "/api/v1/operator/health-status": {"median_wall_ms": 888, "median_net_cpu_s": 0.43, "bytes": 2633},
        "/api/v1/operator/home": {"median_wall_ms": 951, "median_net_cpu_s": 0.28, "bytes": 2147},
        "/bff/management/trading-pulse": {"median_wall_ms": 2383, "median_net_cpu_s": 0.98, "bytes": 92099},
        "/bff/management/human-inbox": {"median_wall_ms": 1054, "median_net_cpu_s": 0.30, "bytes": 215038},
        "/bff/alerts": {"median_wall_ms": 1531, "median_net_cpu_s": 0.20, "bytes": 4290},
    },
}

_ACTIVE_ROUTE: ContextVar[Optional[str]] = ContextVar("inventory_active_route", default=None)
_ACTIVE_SECTION: ContextVar[Optional[str]] = ContextVar("inventory_active_section", default=None)

CPU_CATEGORIES: Tuple[str, ...] = (
    "owner_read_transport",
    "response_decoding",
    "model_validation",
    "projection",
    "per_persona_overlay",
    "json_encoding",
    "framework_overhead",
)


def _short_fn_key(filename: str, lineno: int, name: str) -> str:
    norm = filename.replace("\\", "/")
    if "/services/control-plane/bff/" in norm:
        rel = "bff/" + norm.split("/services/control-plane/bff/", 1)[1]
    elif "/services/" in norm:
        rel = "services/" + norm.split("/services/", 1)[1]
    elif "/site-packages/" in norm:
        rel = norm.split("/site-packages/", 1)[1]
    else:
        rel = Path(norm).name
    return f"{rel}:{lineno}:{name}"


def _classify_frame(filename: str, func_name: str, inherited: Optional[str]) -> str:
    norm = filename.replace("\\", "/")
    # Exclude test harness frames from misclassifying as BFF
    if "/tests/" in norm:
        return inherited or "framework_overhead"

    # 1. JSON encoding
    if "/json/encoder.py" in norm or func_name in ("iterencode", "encode", "jsonable_encoder", "dumps") and (
        "/json/" in norm or "/fastapi/encoders.py" in norm or "/starlette/responses.py" in norm
    ):
        return "json_encoding"
    if "/starlette/responses.py" in norm and func_name in ("render", "__init__"):
        return "json_encoding"
    if "/core/owner_reads.py" in norm and func_name in ("json_read_response", "encode", "sync_response", "async_response"):
        return "json_encoding"

    # 2. Response decoding
    if "/json/decoder.py" in norm or ("/json/__init__.py" in norm and func_name == "loads"):
        return "response_decoding"
    if "/persona_provisioning.py" in norm and func_name in ("_record", "_directory_record", "_loads"):
        return "response_decoding"

    # 3. Owner read transport
    if any(tok in norm for tok in ("/urllib/request.py", "/http/client.py", "/socket.py", "/ssl.py", "/email/")):
        return "owner_read_transport"
    if "/command_adapters/base.py" in norm and (
        "http_request" in func_name or "owner_request" in func_name or func_name in ("_request_json", "call_owner")
    ):
        return "owner_read_transport"
    if "/governance/approval_owner.py" in norm and func_name == "call_owner":
        return "owner_read_transport"
    if "/ports/job_read.py" in norm and func_name in ("http_get", "_fetch_source_records"):
        return "owner_read_transport"
    if "/console_gap/datasources.py" in norm and func_name in ("_get_json", "list_sources", "get_source", "list_definitions"):
        return "owner_read_transport"
    if "/meetings/client.py" in norm and ("_http" in func_name or "_request" in func_name or "_get_json" in func_name):
        return "owner_read_transport"
    if "/research/client.py" in norm and ("_http" in func_name or "_request" in func_name or "_get" in func_name):
        return "owner_read_transport"
    if "/trade_journey_projection_store.py" in norm and func_name in ("page_journeys", "_rows", "_one", "_connect"):
        return "owner_read_transport"
    if "/core/owner_reads.py" in norm and func_name in ("read_records", "_fetch"):
        return "owner_read_transport"

    # 4. Model validation
    if any(tok in norm for tok in ("/pydantic", "/typing.py", "/dataclasses.py", "/jsonschema/", "/annotated_types/")):
        return "model_validation"
    if "/core/owner_reads.py" in norm and func_name in ("_is_unavailable_result", "_is_unavailable_or_empty", "_is_unretainable_snapshot"):
        return "model_validation"

    # 5. Per-persona overlay / snapshot sizing / defensive deep copies
    if norm.endswith("/copy.py"):
        return "per_persona_overlay"
    if "/core/owner_reads.py" in norm and func_name in (
        "_snapshot_size", "read", "reusable_read_snapshot", "cached_owner_call",
        "_seed_request_sources", "shared_persona_directory_list", "read_model_snapshot",
        "shared", "freeze", "load",
    ):
        return "per_persona_overlay"
    if "/ports/persona_capital_runtime.py" in norm:
        return "per_persona_overlay"
    if "/ports/lifecycle_telemetry_governance.py" in norm and func_name in ("_copy_json_value", "list_telemetry_summaries", "_get_raw_telemetry_summaries"):
        return "per_persona_overlay"
    if "/persona_provisioning.py" in norm and func_name in ("list_for_directory", "_directory_size", "size"):
        return "per_persona_overlay"
    if "/personas/service.py" in norm and any(tok in func_name for tok in (
        "_list_persona_records", "_persona_record_for_provisioning", "_persona_fleet",
        "_pm12_persona_league_rows", "_pm12_borrowed_league_rows", "_clone_json_value",
        "_persona_provisioning_store", "_provisioning_directory",
    )):
        return "per_persona_overlay"
    if "/governance/human_inbox.py" in norm and func_name == "_build_persona_readiness_items":
        return "per_persona_overlay"
    if "/management_read_models/trading_performance.py" in norm and "admit_trading_scope" in func_name:
        return "per_persona_overlay"

    # 6. Business projection
    if any(tok in norm for tok in (
        "/management_read_models/service.py",
        "/management_read_models/trading_performance.py",
        "/pm12/service.py",
        "/personas/service.py",
        "/personas/cycle_views.py",
        "/governance/human_inbox.py",
        "/governance/approval_owner.py",
        "/ports/ooda_management.py",
        "/ports/job_read.py",
        "/ports/read_surface_ports.py",
        "/ports/lifecycle_telemetry_governance.py",
        "/jobs/projection.py",
        "/console_gap/datasources.py",
        "/meetings/client.py",
        "/research/client.py",
        "/trade_journeys.py",
        "/services/telemetry/runtime_summary.py",
    )):
        return "projection"

    # 7. Framework / auth / ASGI / routing / thread-pool overhead
    if any(tok in norm for tok in (
        "/fastapi/", "/starlette/", "/anyio/", "/concurrent/futures/", "/asyncio/",
        "/threading.py", "/auth/", "/runtime_auth_inbound.py",
        "/management_read_models/router.py", "/capital/router.py", "/personas/routes/",
        "/core/owner_reads.py", "/core/app_factory.py",
    )):
        return "framework_overhead"

    # Generic stdlib helpers inherit their calling BFF category
    return inherited or "framework_overhead"


def _classify_c_call(func_obj: Any, inherited: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Attribute C builtins either to a named C bucket (json/socket) or fold into caller."""
    mod = getattr(func_obj, "__module__", None) or ""
    name = getattr(func_obj, "__name__", None) or repr(func_obj)
    if mod == "_json" or name in ("scanstring", "raw_decode"):
        if "encode" in name:
            return f"c:_json:{name}", "json_encoding"
        return f"c:_json:{name}", "response_decoding"
    if mod in ("_socket", "_ssl", "select") or name in ("recv_into", "recv", "sendall", "send", "connect", "poll"):
        return f"c:{mod or 'socket'}:{name}", "owner_read_transport"
    # Fold small C builtins (isinstance, id, sys.getsizeof, dict.get, etc.) into the calling Python frame
    return None, None


class ControlRoomCpuProfiler:
    """Thread-aware self-CPU profiler attributing BFF server CPU by route, section, category, and function."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._lock = threading.Lock()
        self.route_cat: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.route_fn: Dict[str, Dict[str, List[Any]]] = defaultdict(lambda: defaultdict(lambda: [0, 0.0, "framework_overhead"]))
        self.section_cat: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.section_fn: Dict[str, Dict[str, List[Any]]] = defaultdict(lambda: defaultdict(lambda: [0, 0.0, "framework_overhead"]))
        self.total_cat: Dict[str, float] = defaultdict(float)

    def trace(self, frame: Any, event: str, arg: Any) -> None:
        if event not in ("call", "return", "c_call", "c_return", "c_exception"):
            return
        route = _ACTIVE_ROUTE.get()
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = self._local.stack = []

        if event == "call":
            if route is None:
                return
            code = frame.f_code
            parent_cat = stack[-1][4] if stack else None
            cat = _classify_frame(code.co_filename, code.co_name, parent_cat)
            key = _short_fn_key(code.co_filename, code.co_firstlineno, code.co_name)
            stack.append([code, time.thread_time(), 0.0, key, cat, route, _ACTIVE_SECTION.get(), False])
        elif event == "return":
            if not stack or stack[-1][7] or stack[-1][0] is not frame.f_code:
                return
            code, started, children, key, cat, r, sec, _ = stack.pop()
            elapsed = max(0.0, time.thread_time() - started)
            if stack:
                stack[-1][2] += elapsed
            self_cpu = max(0.0, elapsed - children)
            self._record(r, sec, cat, key, self_cpu)
        elif event == "c_call":
            if route is None or not stack:
                return
            c_key, c_cat = _classify_c_call(arg, stack[-1][4])
            if c_key is None:
                return
            stack.append([arg, time.thread_time(), 0.0, c_key, c_cat, route, _ACTIVE_SECTION.get(), True])
        elif event in ("c_return", "c_exception"):
            if not stack or not stack[-1][7] or stack[-1][0] is not arg:
                return
            _, started, children, key, cat, r, sec, _ = stack.pop()
            elapsed = max(0.0, time.thread_time() - started)
            if stack:
                stack[-1][2] += elapsed
            self_cpu = max(0.0, elapsed - children)
            self._record(r, sec, cat, key, self_cpu)

    def _record(self, route: str, section: Optional[str], cat: str, key: str, self_cpu: float) -> None:
        with self._lock:
            self.total_cat[cat] += self_cpu
            self.route_cat[route][cat] += self_cpu
            rf = self.route_fn[route][key]
            rf[0] += 1
            rf[1] += self_cpu
            rf[2] = cat
            if route == "/bff/management/cockpit":
                sec_name = section or "cockpit_orchestration"
                self.section_cat[sec_name][cat] += self_cpu
                sf = self.section_fn[sec_name][key]
                sf[0] += 1
                sf[1] += self_cpu
                sf[2] = cat


def _install_route_and_section_hooks(client: Any, server: Any) -> Callable[[], None]:
    """Instrument OwnerReadContextMiddleware entry, worker-pool context propagation, and cockpit_service."""
    orig_mw_call = reads.OwnerReadContextMiddleware.__call__
    orig_pool_submit = ThreadPoolExecutor.submit

    async def wrapped_mw_call(self: Any, scope: Dict[str, Any], receive: Any, send: Any) -> Any:
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            qs = (scope.get("query_string") or b"").decode("utf-8", errors="ignore")
            full_route = f"{path}?{qs}" if qs else path
            tok = _ACTIVE_ROUTE.set(full_route)
            try:
                return await orig_mw_call(self, scope, receive, send)
            finally:
                _ACTIVE_ROUTE.reset(tok)
        return await orig_mw_call(self, scope, receive, send)

    def wrapped_pool_submit(self_pool: Any, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        if _ACTIVE_ROUTE.get() is not None:
            ctx = copy_context()
            return orig_pool_submit(self_pool, ctx.run, fn, *args, **kwargs)
        return orig_pool_submit(self_pool, fn, *args, **kwargs)

    reads.OwnerReadContextMiddleware.__call__ = wrapped_mw_call
    ThreadPoolExecutor.submit = wrapped_pool_submit

    svc = server.cockpit_service
    section_methods = (
        ("get_operator_health_status", "runtime_health"),
        ("get_operator_home", "operator_home"),
        ("get_trading_pulse", "trading_pulse"),
        ("_build_cockpit_today_section", "today"),
        ("_build_cockpit_attention_section", "attention"),
        ("get_human_inbox", "human_inbox"),
        ("_bounded_persona_readiness_rows", "persona_readiness"),
        ("get_operator_alerts", "alerts"),
        ("get_management_anomalies", "anomalies"),
    )
    saved_methods: Dict[str, Any] = {}
    for meth_name, sec_label in section_methods:
        orig_bound = getattr(svc, meth_name)
        saved_methods[meth_name] = orig_bound

        def make_wrapper(fn: Any, label: str) -> Any:
            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                tok = _ACTIVE_SECTION.set(label)
                try:
                    return fn(*args, **kwargs)
                finally:
                    _ACTIVE_SECTION.reset(tok)
            return _wrapped

        setattr(svc, meth_name, make_wrapper(orig_bound, sec_label))

    def restore() -> None:
        reads.OwnerReadContextMiddleware.__call__ = orig_mw_call
        ThreadPoolExecutor.submit = orig_pool_submit
        for meth_name, orig_bound in saved_methods.items():
            setattr(svc, meth_name, orig_bound)

    return restore


def _install_owner_read_recorder(server: Any) -> Tuple[List[Dict[str, Any]], Callable[[], None]]:
    """Record every HTTP, Postgres provisioning, and Trade Journey owner read with route/section/CPU."""
    import urllib.request

    records: List[Dict[str, Any]] = []
    rec_lock = threading.Lock()
    orig_opener_open = urllib.request.OpenerDirector.open

    class _CountingResponse:
        def __init__(self, inner: Any, url: str, route: Optional[str], section: Optional[str], t_open_cpu: float) -> None:
            self._inner = inner
            self._url = url
            self._route = route
            self._section = section
            self._t_open_cpu = t_open_cpu
            self._recorded = False

        def read(self, *args: Any, **kwargs: Any) -> bytes:
            t0 = time.thread_time()
            data = self._inner.read(*args, **kwargs)
            t_read = time.thread_time() - t0
            if not self._recorded:
                self._recorded = True
                parsed = urlparse(self._url)
                ep = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                with rec_lock:
                    records.append({
                        "kind": "http",
                        "endpoint": ep,
                        "base_path": parsed.path,
                        "route": self._route or "unknown",
                        "section": self._section,
                        "response_bytes": len(data),
                        "transport_thread_cpu_s": round(self._t_open_cpu + t_read, 6),
                    })
            return data

        def __enter__(self) -> "_CountingResponse":
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def wrapped_opener_open(self_opener: Any, fullurl: Any, *args: Any, **kwargs: Any) -> Any:
        url = fullurl.full_url if hasattr(fullurl, "full_url") else str(fullurl)
        route = _ACTIVE_ROUTE.get()
        section = _ACTIVE_SECTION.get()
        t0 = time.thread_time()
        resp = orig_opener_open(self_opener, fullurl, *args, **kwargs)
        t_open = time.thread_time() - t0
        if f"127.0.0.1:{server.port}" in url and not isinstance(resp, _CountingResponse):
            return _CountingResponse(resp, url, route, section, t_open)
        return resp

    urllib.request.OpenerDirector.open = wrapped_opener_open

    # Wrap Postgres provisioning store list_for_directory
    prov_store = getattr(server, "provisioning_store", None)
    orig_list_dir = prov_store.list_for_directory if prov_store is not None else None
    if prov_store is not None and orig_list_dir is not None:
        def wrapped_list_dir(*args: Any, **kwargs: Any) -> Any:
            t0 = time.thread_time()
            res = orig_list_dir(*args, **kwargs)
            dt = time.thread_time() - t0
            with rec_lock:
                records.append({
                    "kind": "postgres",
                    "endpoint": "postgres://bff.persona_provisioning(list_for_directory)",
                    "base_path": "postgres://bff.persona_provisioning",
                    "route": _ACTIVE_ROUTE.get() or "unknown",
                    "section": _ACTIVE_SECTION.get(),
                    "response_bytes": getattr(server.ledger, "raw_total_bytes", 0),
                    "transport_thread_cpu_s": round(dt, 6),
                })
            return res

        prov_store.list_for_directory = wrapped_list_dir

    # Wrap Trade Journey projection reader
    jr = getattr(server, "journey_reader", None)
    orig_page_journeys = jr.page_journeys if jr is not None else None
    if jr is not None and orig_page_journeys is not None:
        def wrapped_page_journeys(*args: Any, **kwargs: Any) -> Any:
            t0 = time.thread_time()
            res = orig_page_journeys(*args, **kwargs)
            dt = time.thread_time() - t0
            with rec_lock:
                records.append({
                    "kind": "postgres",
                    "endpoint": "postgres://trade_journey_projection.journeys(page_journeys)",
                    "base_path": "postgres://trade_journey_projection.journeys",
                    "route": _ACTIVE_ROUTE.get() or "unknown",
                    "section": _ACTIVE_SECTION.get(),
                    "response_bytes": len(json.dumps([p.to_dict() for p in res.items]).encode("utf-8")),
                    "transport_thread_cpu_s": round(dt, 6),
                })
            return res

        jr.page_journeys = wrapped_page_journeys

    def restore() -> None:
        urllib.request.OpenerDirector.open = orig_opener_open
        if prov_store is not None and orig_list_dir is not None:
            prov_store.list_for_directory = orig_list_dir
        if jr is not None and orig_page_journeys is not None:
            jr.page_journeys = orig_page_journeys

    return records, restore


def _json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _breakdown_payload(route: str, body: Dict[str, Any], raw_bytes: int) -> Dict[str, Any]:
    """Top-level and nested field byte breakdown down to runtime row and inbox item."""
    top = {k: _json_bytes(v) for k, v in body.items()}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    data_fields = {k: _json_bytes(v) for k, v in data.items()}
    nested: Dict[str, Any] = {}

    if route == "/bff/management/cockpit":
        tp = data.get("trading_pulse") or {}
        tp_fields = {k: _json_bytes(v) for k, v in tp.items()} if isinstance(tp, dict) else {}
        rrows = tp.get("runtime_rows") or []
        max_rr = max(rrows, key=_json_bytes) if rrows else {}
        max_rr_fields = {k: _json_bytes(v) for k, v in max_rr.items()} if isinstance(max_rr, dict) else {}
        max_ts = max_rr.get("telemetry_summary") if isinstance(max_rr, dict) and isinstance(max_rr.get("telemetry_summary"), dict) else {}
        max_pos = (max_rr.get("positions") or [{}])[0] if isinstance(max_rr, dict) and max_rr.get("positions") else {}
        rankings = tp.get("rankings") or []
        max_rk = max(rankings, key=_json_bytes) if rankings else {}
        att = data.get("attention") or {}
        hi = data.get("human_inbox") or {}
        hi_items = ((hi.get("data") or {}).get("items")) or []
        nested = {
            "trading_pulse": {
                "total_bytes": _json_bytes(tp),
                "fields": tp_fields,
                "runtime_rows_count": len(rrows),
                "runtime_rows_bytes": [_json_bytes(r) for r in rrows],
                "runtime_row_max_fields": dict(sorted(max_rr_fields.items(), key=lambda kv: -kv[1])[:15]),
                "runtime_row_max_telemetry_summary_fields": {
                    k: _json_bytes(v) for k, v in sorted(max_ts.items(), key=lambda kv: -_json_bytes(kv[1]))[:10]
                },
                "runtime_row_max_position_fields": {
                    k: _json_bytes(v) for k, v in sorted(max_pos.items(), key=lambda kv: -_json_bytes(kv[1]))[:10]
                },
                "rankings_count": len(rankings),
                "rankings_max_fields": {
                    k: _json_bytes(v) for k, v in sorted(max_rk.items(), key=lambda kv: -_json_bytes(kv[1]))[:12]
                },
            },
            "attention": {
                "total_bytes": _json_bytes(att),
                "fields": {k: _json_bytes(v) for k, v in att.items()} if isinstance(att, dict) else {},
                "item_count": len(att.get("items") or []),
                "active_count": len(att.get("active_items") or []),
                "stale_count": len(att.get("stale_items") or []),
                "item_sample_fields": (
                    {k: _json_bytes(v) for k, v in att["items"][0].items()}
                    if att.get("items") else {}
                ),
            },
            "human_inbox": {
                "total_bytes": _json_bytes(hi),
                "top_fields": {k: _json_bytes(v) for k, v in hi.items()} if isinstance(hi, dict) else {},
                "item_count": len(hi_items),
                "items_total_bytes": _json_bytes(hi_items),
                "item_sample_fields": (
                    {k: _json_bytes(v) for k, v in hi_items[0].items()}
                    if hi_items else {}
                ),
            },
            "today": {
                "total_bytes": _json_bytes(data.get("today")),
                "fields": {k: _json_bytes(v) for k, v in (data.get("today") or {}).items()},
            },
            "system_health": {
                "total_bytes": _json_bytes(data.get("system_health")),
                "fields": {k: _json_bytes(v) for k, v in (data.get("system_health") or {}).items()},
            },
            "runtime_health": {"total_bytes": _json_bytes(data.get("runtime_health"))},
            "operator_home": {"total_bytes": _json_bytes(data.get("operator_home"))},
            "alerts": {"total_bytes": _json_bytes(data.get("alerts"))},
            "anomalies": {"total_bytes": _json_bytes(data.get("anomalies"))},
        }
    elif route == "/bff/management/quarterly-ranking":
        items = data.get("items") or []
        max_it = max(items, key=_json_bytes) if items else {}
        metrics = max_it.get("metrics") if isinstance(max_it, dict) and isinstance(max_it.get("metrics"), dict) else {}
        nested = {
            "items_count": len(items),
            "items_total_bytes": _json_bytes(items),
            "item_max_bytes": _json_bytes(max_it),
            "item_max_fields": {
                k: _json_bytes(v) for k, v in sorted(max_it.items(), key=lambda kv: -_json_bytes(kv[1]))[:15]
            },
            "item_max_metrics_fields": {
                k: _json_bytes(v) for k, v in sorted(metrics.items(), key=lambda kv: -_json_bytes(kv[1]))[:12]
            },
        }
    elif route == "/bff/management/portfolio-book":
        pb_lines = data.get("persona_breakdown") or []
        items = data.get("items") or []
        nested = {
            "items_count": len(items),
            "items_total_bytes": _json_bytes(items),
            "persona_breakdown_count": len(pb_lines),
            "persona_breakdown_bytes": _json_bytes(pb_lines),
        }
    elif route == "/bff/management/data-sources/summary?page_size=200":
        items = data.get("items") or []
        nested = {
            "items_count": len(items),
            "items_total_bytes": _json_bytes(items),
            "per_item_avg_bytes": round(_json_bytes(items) / max(1, len(items)), 1),
            "item_sample_fields": {k: _json_bytes(v) for k, v in items[0].items()} if items else {},
        }
    elif route == "/bff/management/human-inbox":
        items = data.get("items") or []
        inc_items = [x for x in items if x.get("source_type") == "incident"]
        sample_inc = inc_items[0] if inc_items else (items[0] if items else {})
        details = sample_inc.get("details") if isinstance(sample_inc.get("details"), dict) else {}
        nested = {
            "items_count": len(items),
            "incident_count": len(inc_items),
            "items_total_bytes": _json_bytes(items),
            "per_incident_bytes": _json_bytes(sample_inc),
            "incident_top_fields": {
                k: _json_bytes(v) for k, v in sorted(sample_inc.items(), key=lambda kv: -_json_bytes(kv[1]))[:10]
            },
            "incident_details_fields": {
                k: _json_bytes(v) for k, v in sorted(details.items(), key=lambda kv: -_json_bytes(kv[1]))[:10]
            },
        }

    return {
        "raw_bytes": raw_bytes,
        "top_level_bytes": top,
        "data_fields_bytes": data_fields,
        "nested": nested,
    }


def _dedupe_metadata(base_path: str, endpoint: str) -> Dict[str, Any]:
    """Document cached_owner_call and ReadSnapshots deduplication status from core/owner_reads.py."""
    if base_path.startswith("postgres://bff.persona_provisioning"):
        return {
            "cached_owner_call_within_request": True,
            "read_snapshots_across_routes": True,
            "mechanism": "PostgresPersonaProvisioningStore._directory_cache (revision-stamped, deepcopy on hit) + persona_records_merged in cockpit_snapshots",
        }
    if base_path.startswith("postgres://trade_journey_projection"):
        return {
            "cached_owner_call_within_request": False,
            "read_snapshots_across_routes": True,
            "mechanism": "Called 3x per cold trading_pulse (once per active runtime); shared only via @read_model_snapshot on _get_trading_pulse_sources",
        }
    reusable_pcr = {
        "/api/personas", "/api/bindings", "/api/runtime-bindings", "/api/capital-pools",
        "/api/deployment/plans", "/api/sessions", "/api/capability-snapshots",
        "/api/v1/paper-fleet/sessions", "/api/fleet/state", "/api/registry/strategy-specs",
        "/api/telemetry/runtime-summaries", "/api/telemetry/summaries",
    }
    if base_path in reusable_pcr:
        return {
            "cached_owner_call_within_request": True,
            "read_snapshots_across_routes": True,
            "mechanism": "cached_owner_call -> reusable_read_snapshot (cockpit_snapshots) for routes in _COCKPIT_READ_PATHS; shell-summary is NOT in _COCKPIT_READ_PATHS",
        }
    if base_path in ("/api/governance/approvals", "/api/evolution/decisions"):
        return {
            "cached_owner_call_within_request": False,
            "read_snapshots_across_routes": False,
            "mechanism": "Not in reusable key allowlist in core/owner_reads.py; additionally filtered (?decision_state=...) and unfiltered calls use distinct keys and shell-summary is outside _COCKPIT_READ_PATHS",
        }
    if base_path == "/api/incidents":
        return {
            "cached_owner_call_within_request": True,
            "read_snapshots_across_routes": False,
            "mechanism": "Deduped within cockpit via cached_owner_call, but not in reusable allowlist and shell-summary is outside _COCKPIT_READ_PATHS",
        }
    if base_path.startswith("/api/source-ingest/management/"):
        return {
            "cached_owner_call_within_request": False,
            "read_snapshots_across_routes": False,
            "mechanism": "Separate 30 s _DATA_SOURCES_SUMMARY_CACHE single-flight in console_gap/datasources.py; cold load still issues 1 list + 35 per-source GETs",
        }
    if base_path == "/api/source-ingest/evidence/items":
        return {
            "cached_owner_call_within_request": False,
            "read_snapshots_across_routes": False,
            "mechanism": "Read multiple times inside quarterly-ranking with distinct query parameters (not shared via cockpit_snapshots)",
        }
    if base_path.startswith("/api/research-") or base_path in ("/api/training/preview-jobs", "/api/policy-learning/jobs", "/api/source-ingest/jobs"):
        return {
            "cached_owner_call_within_request": False,
            "read_snapshots_across_routes": False,
            "mechanism": "shell-summary JobReadPort (5 s _SHELL_SUMMARY_COUNT_CACHE only; not in _COCKPIT_READ_PATHS; 4 of 5 sources are unbounded lists)",
        }
    return {
        "cached_owner_call_within_request": True,
        "read_snapshots_across_routes": False,
        "mechanism": "Request-scoped only or direct HTTP client without cockpit_snapshots reuse",
    }


def _measure_unprofiled_concurrent(
    client: Any,
    server: Any,
    routes: Sequence[str],
    auth: Dict[str, str],
    *,
    repeats: int = 5,
) -> Dict[str, Any]:
    cpus: List[float] = []
    walls: List[float] = []
    last_routes: Dict[str, Any] = {}
    last_bodies: Dict[str, Dict[str, Any]] = {}
    last_counts: Dict[str, int] = {}

    def _hit(r: str) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        t0 = time.perf_counter()
        resp = client.get(r, headers=auth)
        assert resp.status_code == 200, (r, resp.status_code, resp.text[:300])
        return r, {"wall_seconds": round(time.perf_counter() - t0, 6), "bytes": len(resp.content)}, resp.json()

    for _ in range(repeats):
        hs._clear_all_caches(server)
        t0_c = time.process_time()
        t0_s = server.server_cpu_seconds
        t0_w = time.perf_counter()
        with ThreadPoolExecutor(max_workers=len(routes)) as pool:
            rows = list(pool.map(_hit, routes))
        wall = time.perf_counter() - t0_w
        cpu = max(0.0, (time.process_time() - t0_c) - (server.server_cpu_seconds - t0_s))
        cpus.append(cpu)
        walls.append(wall)
        last_routes = {r: meta for r, meta, _ in rows}
        last_bodies = {r: body for r, _, body in rows}
        last_counts = server.snapshot_counts()

    return {
        "median_bff_cpu_seconds": round(statistics.median(cpus), 6),
        "min_bff_cpu_seconds": round(min(cpus), 6),
        "max_bff_cpu_seconds": round(max(cpus), 6),
        "cpus": [round(x, 6) for x in cpus],
        "median_wall_seconds": round(statistics.median(walls), 6),
        "routes": last_routes,
        "bodies": last_bodies,
        "owner_calls": last_counts,
    }


def _measure_solo_routes(
    client: Any,
    server: Any,
    routes: Sequence[str],
    auth: Dict[str, str],
    *,
    repeats: int = 3,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for route in routes:
        cpus: List[float] = []
        walls: List[float] = []
        last_bytes = 0
        last_body: Dict[str, Any] = {}
        last_counts: Dict[str, int] = {}
        for _ in range(repeats):
            hs._clear_all_caches(server)
            t0_c = time.process_time()
            t0_s = server.server_cpu_seconds
            t0_w = time.perf_counter()
            resp = client.get(route, headers=auth)
            walls.append(time.perf_counter() - t0_w)
            cpus.append(max(0.0, (time.process_time() - t0_c) - (server.server_cpu_seconds - t0_s)))
            assert resp.status_code == 200, (route, resp.status_code, resp.text[:300])
            last_bytes = len(resp.content)
            last_body = resp.json()
            last_counts = server.snapshot_counts()
        out[route] = {
            "median_bff_cpu_seconds": round(statistics.median(cpus), 6),
            "cpus": [round(x, 6) for x in cpus],
            "median_wall_seconds": round(statistics.median(walls), 6),
            "bytes": last_bytes,
            "owner_calls": last_counts,
            "body": last_body,
        }
    return out


# ---------------------------------------------------------------------------
# Always-on deterministic tests (zero wall-clock bounds, zero opt-in required)
# ---------------------------------------------------------------------------

def test_calibrated_fixture_matches_hosted_shapes_and_six_read_contract(calibrated_control_room_client):
    """AC2/AC10: Calibrated fixture issues all six control-room reads together and matches hosted shapes."""
    client, server = calibrated_control_room_client
    auth = {"Authorization": source._make_auth_header()}
    hs._clear_all_caches(server)

    assert len(SIX_CONTROL_ROOM_ROUTES) == 6
    assert len(idle_mod.CONTROL_ROOM_SIX_HOSTED_ROUTES) == 6

    with ThreadPoolExecutor(max_workers=len(SIX_CONTROL_ROOM_ROUTES)) as pool:
        resps = dict(pool.map(lambda r: (r, client.get(r, headers=auth)), SIX_CONTROL_ROOM_ROUTES))

    assert all(r.status_code == 200 for r in resps.values())

    cockpit_resp = resps["/bff/management/cockpit"]
    cockpit = cockpit_resp.json()
    surfaces = cockpit["meta"]["surfaces"]
    assert not any(s.get("reason") == "read_timeout" for s in surfaces.values() if isinstance(s, dict))

    tp = cockpit["data"]["trading_pulse"]
    assert tp["summary"]["operator_scope"]["status"] == "verified"
    assert tp["summary"]["operator_scope"]["persona_count"] == 3
    assert tp["summary"]["operator_scope"]["verified_runtime_count"] == 3
    assert len(tp["runtime_rows"]) == 3
    # Hosted shape: 2 runtimes carry ~13.5 KB positions (mark_lineage + mark_calendar_evidence), 1 has 0
    pos_counts = sorted(len(r.get("positions") or []) for r in tp["runtime_rows"])
    assert pos_counts == [0, 1, 1]
    pos_with_lineage = next(r["positions"][0] for r in tp["runtime_rows"] if r.get("positions"))
    assert "mark_lineage" in pos_with_lineage and "mark_calendar_evidence" in pos_with_lineage
    assert len(pos_with_lineage["mark_calendar_evidence"]["trading_days"]) == 213

    # Attention: 8 open items (4 active + 4 stale), ~15-16 KB
    att = cockpit["data"]["attention"]
    assert len(att["items"]) == 8
    assert len(att["active_items"]) == 4
    assert len(att["stale_items"]) == 4

    # Embedded human_inbox: 12 compact items (8 incidents + 4 pending meetings)
    hi_items = cockpit["data"]["human_inbox"]["data"]["items"]
    assert len(hi_items) == 12
    assert sum(1 for it in hi_items if it["kind"] == "incident") == 8
    assert sum(1 for it in hi_items if it["kind"] in ("meeting_review", "meeting_refusal")) == 4

    # Trade journey projection exercised (3 active runtimes -> 3 journey queries)
    assert server.journey_reader.calls == 3
    assert len(cockpit["data"]["today"]["items"]) == 3
    assert all(it["latest_decision"]["journey_id"] for it in cockpit["data"]["today"]["items"])

    # Quarterly ranking: 3 items with temporal_observation_coverage valuation_gaps (~35-42 KB)
    qr = resps["/bff/management/quarterly-ranking"].json()
    assert len(qr["data"]["items"]) == 3
    assert qr["data"]["items"][0]["metrics"]["temporal_observation_coverage"]["valuation_gap_count"] == 30
    assert 30_000 <= len(resps["/bff/management/quarterly-ranking"].content) <= 45_000

    # Data-sources summary: 35 items matching hosted
    ds_body = resps["/bff/management/data-sources/summary?page_size=200"].json()
    assert len(ds_body["data"]["items"]) == 35

    # Postgres provisioning ledger exercised (170 rows, ~9.7-10.5 MB raw)
    assert server.ledger.calls == 1
    assert server.ledger.raw_total_bytes >= 9_000_000


def test_six_read_page_load_duplicate_owner_reads_are_deterministic(calibrated_control_room_client):
    """AC5: Deterministic proof of owner reads executed >1 time in a cold six-read page load."""
    client, server = calibrated_control_room_client
    auth = {"Authorization": source._make_auth_header()}
    hs._clear_all_caches(server)

    with ThreadPoolExecutor(max_workers=len(SIX_CONTROL_ROOM_ROUTES)) as pool:
        resps = dict(pool.map(lambda r: (r, client.get(r, headers=auth)), SIX_CONTROL_ROOM_ROUTES))
    assert all(r.status_code == 200 for r in resps.values())

    counts = server.snapshot_counts()
    # Shared via cockpit_snapshots (deduped across cockpit, portfolio-book, quarterly-ranking)
    assert counts["personas_collection"] == 1
    assert counts["bindings_collection"] == 1
    assert counts["capital_pools_collection"] == 1
    assert counts["runtime_bindings_collection"] == 1
    assert counts["telemetry_summaries_collection"] == 1

    # Duplicated across one page load (shell-summary outside _COCKPIT_READ_PATHS + filtered vs unfiltered queries)
    assert counts["governance_approvals_collection"] == 4
    assert counts["evolution_decisions_collection"] == 3
    assert counts["incidents_collection"] == 2
    assert counts["deployment_plans_collection"] == 2
    assert counts["evidence_items_collection"] >= 2
    # Data-sources N+1 fan-out
    assert counts["source_mgmt_list_sources"] == 1
    assert counts["source_mgmt_get_source"] == 35


def _build_uncalibrated_baseline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Build the original uncalibrated hosted_scale_dataset fixture inside an isolated context."""
    from services.control_plane.bff.tests.test_cockpit_fanout_cpu import DirectoryLedger

    source._setup_env.__wrapped__(monkeypatch)
    dataset = hs.hosted_scale_dataset()
    ledger = DirectoryLedger(dataset["personas"])
    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: ledger)
    ooda_file = tmp_path / "baseline_ooda_packets.json"
    hs._write_hosted_ooda_packets(ooda_file)
    monkeypatch.setenv("PANTHEON_BFF_OODA_PACKET_STORE", str(ooda_file))
    server = hs.HostedScaleOwnerServer(dataset)
    server.ledger = ledger
    server.start()
    base_url = f"http://127.0.0.1:{server.port}"
    for key in (
        "PANTHEON_SOURCE_INGEST_URL", "PANTHEON_SOURCE_INGEST_API_URL", "SOURCE_INGEST_SERVICE_URL",
        "PANTHEON_INCIDENTS_API_URL", "PANTHEON_GOVERNANCE_API_URL", "PANTHEON_EVOLUTION_API_URL",
        "PANTHEON_CONSULTATION_API_URL",
    ):
        monkeypatch.setenv(key, base_url)
    for unset_key in (
        "PANTHEON_RESEARCH_WORKER_GATEWAY_API_URL", "PANTHEON_RESEARCH_ORCHESTRATOR_API_URL",
        "PANTHEON_TRAINING_SESSION_API_URL", "PANTHEON_POLICY_LEARNING_API_URL",
    ):
        monkeypatch.delenv(unset_key, raising=False)
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "local-fixture-evolution-token")

    original = source.compose_bff_app

    def compose(**kwargs):
        def resolve(name, deps):
            if name == "_build_management_cockpit_payload":
                server.cockpit_service = ManagementService(read_store=deps.read_surface)
                return lambda **kw: server.cockpit_service.get_management_cockpit(**kw)
            return source.resolve_with_stand_ins(name, deps)
        return original(dependency_resolver=resolve)

    monkeypatch.setattr(source, "compose_bff_app", compose)
    client = source._build_client(server, monkeypatch)
    hs._clear_all_caches(server)
    return client, server


def test_opt_in_control_room_cpu_inventory_profile(
    calibrated_control_room_client,
    monkeypatch,
    tmp_path,
):
    """AC1/AC3/AC4/AC5/AC6/AC7: Opt-in full CPU inventory harness.

    Runs ONLY when CONTROL_ROOM_CPU_INVENTORY_OUTPUT is set; adds zero cost or
    wall-clock bounds to required CI checks.
    """
    out_path = os.getenv("CONTROL_ROOM_CPU_INVENTORY_OUTPUT")
    if not out_path:
        pytest.skip("Opt-in CPU inventory profile: set CONTROL_ROOM_CPU_INVENTORY_OUTPUT to run")

    auth = {"Authorization": source._make_auth_header()}

    # 1. Calibrated fixture first (while its env & owner server are active)
    client, server = calibrated_control_room_client
    cal_solo = _measure_solo_routes(client, server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=3)
    cal_solo_sections = _measure_solo_routes(client, server, SOLO_SECTION_ROUTES, auth, repeats=3)
    cal_unprofiled = _measure_unprofiled_concurrent(client, server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=5)

    # 2. Profiled concurrent 6 reads (multi-thread Python + C-call profiler + owner-read tracer)
    # Raise deadlines ONLY during the heavily instrumented profiler pass (~19x overhead) so
    # every cockpit section completes and receives full CPU attribution.
    from services.control_plane.bff.management_read_models import service as msvc
    restore_hooks = _install_route_and_section_hooks(client, server)
    owner_events, restore_owner = _install_owner_read_recorder(server)
    profiler = ControlRoomCpuProfiler()
    try:
        with monkeypatch.context() as mp_prof:
            mp_prof.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "60")
            mp_prof.setenv("PANTHEON_BFF_DATA_SOURCES_READ_TIMEOUT_SECONDS", "60")
            mp_prof.setenv("PANTHEON_BFF_MANAGEMENT_READ_TIMEOUT_SECONDS", "60")
            mp_prof.setattr(msvc, "human_inbox_surface_timeout_seconds", lambda: 30.0)
            hs._clear_all_caches(server)
            threading.setprofile_all_threads(profiler.trace)
            t0_cpu = time.process_time()
            t0_srv = server.server_cpu_seconds
            t0_wall = time.perf_counter()
            try:
                with ThreadPoolExecutor(max_workers=len(SIX_CONTROL_ROOM_ROUTES)) as pool:
                    profiled_resps = dict(pool.map(lambda r: (r, client.get(r, headers=auth)), SIX_CONTROL_ROOM_ROUTES))
            finally:
                threading.setprofile_all_threads(None)
            profiled_wall = time.perf_counter() - t0_wall
            profiled_cpu = max(0.0, (time.process_time() - t0_cpu) - (server.server_cpu_seconds - t0_srv))
            assert all(r.status_code == 200 for r in profiled_resps.values())
            prof_surfaces = profiled_resps["/bff/management/cockpit"].json()["meta"]["surfaces"]
            assert not any(
                s.get("reason") == "read_timeout"
                for s in prof_surfaces.values()
                if isinstance(s, dict)
            ), f"Profiled cockpit hit read_timeout: {prof_surfaces}"
            profiled_owner_counts = server.snapshot_counts()
    finally:
        restore_owner()
        restore_hooks()

    # Scale factor from profiled attributed self-CPU to unprofiled median BFF CPU
    total_attributed = sum(profiler.total_cat.values())
    unprofiled_median = cal_unprofiled["median_bff_cpu_seconds"]
    overhead_ratio = round(profiled_cpu / max(unprofiled_median, 1e-9), 3)
    scale = unprofiled_median / max(total_attributed, 1e-9)

    def _top_ten(fn_map: Dict[str, List[Any]]) -> List[Dict[str, Any]]:
        ranked = sorted(fn_map.items(), key=lambda kv: kv[1][1], reverse=True)[:10]
        return [
            {
                "function": k,
                "category": v[2],
                "calls": v[0],
                "profiled_self_cpu_s": round(v[1], 6),
                "scaled_unprofiled_cpu_s": round(v[1] * scale, 6),
            }
            for k, v in ranked
        ]

    # Per-route breakdown
    per_route_profile: Dict[str, Any] = {}
    for route in SIX_CONTROL_ROOM_ROUTES:
        cats = profiler.route_cat.get(route, {})
        raw_sum = sum(cats.values())
        per_route_profile[route] = {
            "profiled_self_cpu_s": round(raw_sum, 6),
            "scaled_unprofiled_cpu_s": round(raw_sum * scale, 6),
            "share_pct": round(100.0 * raw_sum / max(total_attributed, 1e-9), 2),
            "categories_profiled_s": {c: round(cats.get(c, 0.0), 6) for c in CPU_CATEGORIES},
            "categories_scaled_s": {c: round(cats.get(c, 0.0) * scale, 6) for c in CPU_CATEGORIES},
            "top_10_functions": _top_ten(profiler.route_fn.get(route, {})),
        }

    # Per-cockpit-section breakdown (rolling up persona_readiness into human_inbox AND reporting separately)
    section_names = (
        "runtime_health",
        "operator_home",
        "trading_pulse",
        "today",
        "attention",
        "human_inbox",
        "persona_readiness",
        "alerts",
        "anomalies",
        "cockpit_orchestration",
    )
    per_section_profile: Dict[str, Any] = {}
    for sec in section_names:
        cats = profiler.section_cat.get(sec, {})
        raw_sum = sum(cats.values())
        per_section_profile[sec] = {
            "profiled_self_cpu_s": round(raw_sum, 6),
            "scaled_unprofiled_cpu_s": round(raw_sum * scale, 6),
            "share_of_page_pct": round(100.0 * raw_sum / max(total_attributed, 1e-9), 2),
            "categories_profiled_s": {c: round(cats.get(c, 0.0), 6) for c in CPU_CATEGORIES},
            "categories_scaled_s": {c: round(cats.get(c, 0.0) * scale, 6) for c in CPU_CATEGORIES},
            "top_10_functions": _top_ten(profiler.section_fn.get(sec, {})),
        }

    # Owner read aggregation
    grouped_owner: Dict[str, Dict[str, Any]] = {}
    by_base_path: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for ev in owner_events:
        ep = ev["endpoint"]
        bp = ev["base_path"]
        by_base_path[bp].append(ev)
        entry = grouped_owner.setdefault(ep, {
            "endpoint": ep,
            "base_path": bp,
            "kind": ev["kind"],
            "call_count": 0,
            "response_bytes_per_call": ev["response_bytes"],
            "total_response_bytes": 0,
            "routes": set(),
            "sections": set(),
            "transport_cpu_s": 0.0,
            **_dedupe_metadata(bp, ep),
        })
        entry["call_count"] += 1
        entry["total_response_bytes"] += ev["response_bytes"]
        entry["routes"].add(ev["route"])
        if ev["section"]:
            entry["sections"].add(ev["section"])
        entry["transport_cpu_s"] += ev["transport_thread_cpu_s"]

    owner_read_inventory = []
    for ep, entry in sorted(grouped_owner.items(), key=lambda kv: (-kv[1]["call_count"], kv[0])):
        owner_read_inventory.append({
            **entry,
            "routes": sorted(entry["routes"]),
            "sections": sorted(entry["sections"]),
            "transport_cpu_s": round(entry["transport_cpu_s"], 6),
        })

    duplicate_owner_reads = []
    for bp, evs in sorted(by_base_path.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(evs) > 1:
            duplicate_owner_reads.append({
                "base_path": bp,
                "total_calls": len(evs),
                "distinct_endpoints": sorted({e["endpoint"] for e in evs}),
                "routes": sorted({e["route"] for e in evs}),
                "sections": sorted({e["section"] for e in evs if e["section"]}),
                "total_response_bytes": sum(e["response_bytes"] for e in evs),
                "measured_transport_cpu_s": round(sum(e["transport_thread_cpu_s"] for e in evs), 6),
                **_dedupe_metadata(bp, evs[0]["endpoint"]),
            })

    # Payload byte breakdowns for all 6 routes + standalone human-inbox
    payload_breakdowns: Dict[str, Any] = {}
    for route in SIX_CONTROL_ROOM_ROUTES:
        payload_breakdowns[route] = _breakdown_payload(
            route,
            cal_unprofiled["bodies"][route],
            cal_unprofiled["routes"][route]["bytes"],
        )
    payload_breakdowns["/bff/management/human-inbox"] = _breakdown_payload(
        "/bff/management/human-inbox",
        cal_solo_sections["/bff/management/human-inbox"]["body"],
        cal_solo_sections["/bff/management/human-inbox"]["bytes"],
    )

    # 4. Counterfactual candidate-fix CPU savings measured on the calibrated fixture (no prod edits)
    counterfactuals: Dict[str, Any] = {}
    svc = server.cockpit_service

    # CF1: Drop unrendered cockpit sections (human_inbox/persona_readiness, alerts, anomalies, operator_home)
    with monkeypatch.context() as mp:
        empty_meta = lambda s: {"meta": {"surfaces": {s: {"status": "ok", "source": "skipped_counterfactual"}}}}
        mp.setattr(svc, "get_human_inbox", lambda **kw: {"data": {"items": [], "summary": {}}, **empty_meta("human_inbox")})
        mp.setattr(svc, "get_operator_alerts", lambda **kw: {"alerts": [], "summary": {}, **empty_meta("alerts")})
        mp.setattr(svc, "get_management_anomalies", lambda **kw: {"items": [], "summary": {}, **empty_meta("management_anomalies")})
        mp.setattr(svc, "get_operator_home", lambda **kw: {"cards": [], **empty_meta("operator_home")})
        cf1 = _measure_unprofiled_concurrent(client, server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=3)
        counterfactuals["drop_unrendered_cockpit_sections"] = {
            "after_median_bff_cpu_s": cf1["median_bff_cpu_seconds"],
            "removed_cpu_s": round(max(0.0, unprofiled_median - cf1["median_bff_cpu_seconds"]), 6),
            "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf1["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
        }

    # CF2: Drop quarterly-ranking full route (simulating slim countdown counts folded into cockpit/summary)
    cf2_routes = tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/quarterly-ranking")
    cf2 = _measure_unprofiled_concurrent(client, server, cf2_routes, auth, repeats=3)
    counterfactuals["slim_quarterly_ranking_countdown"] = {
        "after_median_bff_cpu_s": cf2["median_bff_cpu_seconds"],
        "removed_cpu_s": round(max(0.0, unprofiled_median - cf2["median_bff_cpu_seconds"]), 6),
        "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf2["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
    }

    # CF3: Replace 35-call data-sources/summary N+1 fanout with 1 batch summary call
    cf3_routes = tuple(r for r in SIX_CONTROL_ROOM_ROUTES if not r.startswith("/bff/management/data-sources/summary"))
    cf3 = _measure_unprofiled_concurrent(client, server, cf3_routes, auth, repeats=3)
    counterfactuals["batch_data_sources_summary_owner_read"] = {
        "after_median_bff_cpu_s": cf3["median_bff_cpu_seconds"],
        "removed_cpu_s": round(max(0.0, unprofiled_median - cf3["median_bff_cpu_seconds"]), 6),
        "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf3["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
    }

    # CF4: Skip _snapshot_size graph walk & telemetry/port deep copies on immutable shared snapshots
    with monkeypatch.context() as mp:
        from services.control_plane.bff.ports import lifecycle_telemetry_governance as ltg
        from services.control_plane.bff.ports import persona_capital_runtime as pcr
        mp.setattr(reads, "_snapshot_size", lambda _val: 1024)
        mp.setattr(ltg.DomainTelemetryPort, "_copy_json_value", staticmethod(lambda v: v))
        mp.setattr(pcr, "_deep_copy", lambda v: v)
        cf4 = _measure_unprofiled_concurrent(client, server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=3)
        counterfactuals["eliminate_snapshot_size_and_port_deep_copies"] = {
            "after_median_bff_cpu_s": cf4["median_bff_cpu_seconds"],
            "removed_cpu_s": round(max(0.0, unprofiled_median - cf4["median_bff_cpu_seconds"]), 6),
            "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf4["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
        }

    # CF4b: Skip PostgresPersonaProvisioningStore.list_for_directory deepcopy + _directory_size walk
    with monkeypatch.context() as mp:
        from services.control_plane.bff import persona_provisioning as pp_mod
        mp.setattr(pp_mod, "deepcopy", lambda v: v)
        mp.setattr(server.provisioning_store, "_directory_size", lambda _val: 1024)
        cf4b = _measure_unprofiled_concurrent(client, server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=3)
        counterfactuals["eliminate_provisioning_directory_deepcopy_and_sizing"] = {
            "after_median_bff_cpu_s": cf4b["median_bff_cpu_seconds"],
            "removed_cpu_s": round(max(0.0, unprofiled_median - cf4b["median_bff_cpu_seconds"]), 6),
            "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf4b["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
        }

    # CF5: Share shell-summary owner reads + filter approvals/evolution + bound job reads
    cf5_routes = tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/shell-summary")
    cf5 = _measure_unprofiled_concurrent(client, server, cf5_routes, auth, repeats=3)
    counterfactuals["shell_summary_share_and_filter_owner_reads"] = {
        "after_median_bff_cpu_s": cf5["median_bff_cpu_seconds"],
        "removed_cpu_s": round(max(0.0, unprofiled_median - cf5["median_bff_cpu_seconds"]), 6),
        "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf5["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
    }

    # CF6: Fold portfolio-book totals into cockpit (eliminating separate portfolio-book route)
    cf6_routes = tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/portfolio-book")
    cf6 = _measure_unprofiled_concurrent(client, server, cf6_routes, auth, repeats=3)
    counterfactuals["fold_portfolio_book_or_slim_capital_read"] = {
        "after_median_bff_cpu_s": cf6["median_bff_cpu_seconds"],
        "removed_cpu_s": round(max(0.0, unprofiled_median - cf6["median_bff_cpu_seconds"]), 6),
        "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf6["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
    }

    # CF7: Combined slim control-room load (cockpit overview-only without unrendered sections + no deep copy/snapshot walk + batched ds + slim quarterly/shell)
    with monkeypatch.context() as mp:
        from services.control_plane.bff import persona_provisioning as pp_mod
        from services.control_plane.bff.ports import lifecycle_telemetry_governance as ltg
        from services.control_plane.bff.ports import persona_capital_runtime as pcr
        empty_meta = lambda s: {"meta": {"surfaces": {s: {"status": "ok", "source": "skipped_counterfactual"}}}}
        mp.setattr(svc, "get_human_inbox", lambda **kw: {"data": {"items": [], "summary": {}}, **empty_meta("human_inbox")})
        mp.setattr(svc, "get_operator_alerts", lambda **kw: {"alerts": [], "summary": {}, **empty_meta("alerts")})
        mp.setattr(svc, "get_management_anomalies", lambda **kw: {"items": [], "summary": {}, **empty_meta("management_anomalies")})
        mp.setattr(svc, "get_operator_home", lambda **kw: {"cards": [], **empty_meta("operator_home")})
        mp.setattr(reads, "_snapshot_size", lambda _val: 1024)
        mp.setattr(ltg.DomainTelemetryPort, "_copy_json_value", staticmethod(lambda v: v))
        mp.setattr(pcr, "_deep_copy", lambda v: v)
        mp.setattr(pp_mod, "deepcopy", lambda v: v)
        mp.setattr(server.provisioning_store, "_directory_size", lambda _val: 1024)
        cf_combined = _measure_unprofiled_concurrent(
            client, server,
            ("/bff/management/cockpit", "/bff/management/portfolio-book", "/bff/management/quarterly-ranking/formula"),
            auth, repeats=3,
        )
        counterfactuals["combined_top_candidates_upper_bound"] = {
            "after_median_bff_cpu_s": cf_combined["median_bff_cpu_seconds"],
            "removed_cpu_s": round(max(0.0, unprofiled_median - cf_combined["median_bff_cpu_seconds"]), 6),
            "removed_pct": round(100.0 * max(0.0, unprofiled_median - cf_combined["median_bff_cpu_seconds"]) / max(unprofiled_median, 1e-9), 2),
        }

    # 5. Uncalibrated baseline comparison inside an isolated monkeypatch context (never clobbering calibrated server)
    with monkeypatch.context() as mp:
        base_client, base_server = _build_uncalibrated_baseline(mp, tmp_path)
        try:
            baseline_solo = _measure_solo_routes(base_client, base_server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=3)
            baseline_concurrent = _measure_unprofiled_concurrent(base_client, base_server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=3)
        finally:
            base_server.stop()
            hs._clear_all_caches(base_server)

    # Calibration table
    calibration_rows = {}
    for route in SIX_CONTROL_ROOM_ROUTES:
        h = HOSTED_REFERENCE["solo_routes"][route]
        b = baseline_solo[route]
        c = cal_solo[route]
        ratio = c["median_bff_cpu_seconds"] / max(h["median_net_cpu_s"], 1e-9)
        within_30 = 0.70 <= ratio <= 1.30
        calibration_rows[route] = {
            "hosted_median_net_cpu_s": h["median_net_cpu_s"],
            "hosted_median_wall_ms": h["median_wall_ms"],
            "hosted_bytes": h["bytes"],
            "baseline_fixture_cpu_s": b["median_bff_cpu_seconds"],
            "baseline_fixture_bytes": b["bytes"],
            "calibrated_fixture_cpu_s": c["median_bff_cpu_seconds"],
            "calibrated_fixture_bytes": c["bytes"],
            "calibrated_vs_hosted_cpu_ratio": round(ratio, 3),
            "calibrated_vs_hosted_bytes_ratio": round(c["bytes"] / max(h["bytes"], 1), 3),
            "within_30_percent_of_hosted_cpu": within_30,
        }

    conc_ratio = unprofiled_median / HOSTED_REFERENCE["concurrent_six_reads"]["median_bff_cpu_s"]
    output_payload = {
        "profiler": {
            "mechanism": "threading.setprofile_all_threads with time.thread_time() + ASGI ContextVar route hook + ManagementService section hooks + C-call attribution for _json/_socket/_ssl",
            "unprofiled_concurrent_median_bff_cpu_s": unprofiled_median,
            "unprofiled_concurrent_cpus_s": cal_unprofiled["cpus"],
            "profiled_concurrent_bff_cpu_s": round(profiled_cpu, 6),
            "profiled_attributed_self_cpu_s": round(total_attributed, 6),
            "profiler_overhead_factor": overhead_ratio,
            "profiler_overhead_pct": round((overhead_ratio - 1.0) * 100.0, 1),
        },
        "calibration": {
            "solo_routes": calibration_rows,
            "solo_section_routes": {
                r: {
                    "hosted_median_net_cpu_s": HOSTED_REFERENCE["solo_section_routes"][r]["median_net_cpu_s"],
                    "hosted_bytes": HOSTED_REFERENCE["solo_section_routes"][r]["bytes"],
                    "calibrated_fixture_cpu_s": cal_solo_sections[r]["median_bff_cpu_seconds"],
                    "calibrated_fixture_bytes": cal_solo_sections[r]["bytes"],
                }
                for r in SOLO_SECTION_ROUTES
            },
            "concurrent_six_reads": {
                "hosted_median_bff_cpu_s": HOSTED_REFERENCE["concurrent_six_reads"]["median_bff_cpu_s"],
                "hosted_estimated_net_bff_cpu_s": HOSTED_REFERENCE["concurrent_six_reads"]["estimated_net_bff_cpu_s"],
                "baseline_fixture_cpu_s": baseline_concurrent["median_bff_cpu_seconds"],
                "calibrated_fixture_cpu_s": unprofiled_median,
                "calibrated_vs_hosted_cpu_ratio": round(conc_ratio, 3),
                "within_30_percent_of_hosted_cpu": 0.70 <= conc_ratio <= 1.30,
            },
        },
        "cpu_breakdown": {
            "total_categories_profiled_s": {c: round(profiler.total_cat.get(c, 0.0), 6) for c in CPU_CATEGORIES},
            "total_categories_scaled_s": {c: round(profiler.total_cat.get(c, 0.0) * scale, 6) for c in CPU_CATEGORIES},
            "total_categories_pct": {
                c: round(100.0 * profiler.total_cat.get(c, 0.0) / max(total_attributed, 1e-9), 2)
                for c in CPU_CATEGORIES
            },
            "per_route": per_route_profile,
            "per_cockpit_section": per_section_profile,
        },
        "owner_reads": {
            "server_counts": profiled_owner_counts,
            "total_recorded_owner_reads": len(owner_events),
            "inventory": owner_read_inventory,
            "duplicates_within_one_page_load": duplicate_owner_reads,
        },
        "payload_breakdowns": payload_breakdowns,
        "counterfactuals": counterfactuals,
    }
    Path(out_path).write_text(json.dumps(output_payload, indent=2, ensure_ascii=False), encoding="utf-8")
