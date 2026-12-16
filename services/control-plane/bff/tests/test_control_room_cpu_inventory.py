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
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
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

def _set_complete_read_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow full owner fan-out under CPU contention or profiler overhead."""
    from services.control_plane.bff.governance import service as gsvc
    from services.control_plane.bff.management_read_models import service as msvc

    monkeypatch.setenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("PANTHEON_BFF_DATA_SOURCES_READ_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("PANTHEON_BFF_MANAGEMENT_READ_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_TIMEOUT_SECONDS", "30")
    # The inbox budget is capped at one second. Patch both the definition and the imported alias.
    monkeypatch.setattr(msvc, "human_inbox_surface_timeout_seconds", lambda: 30.0)
    monkeypatch.setattr(gsvc, "human_inbox_surface_timeout_seconds", lambda: 30.0)


@pytest.fixture
def complete_read_budgets(monkeypatch):
    _set_complete_read_budgets(monkeypatch)


@pytest.mark.usefixtures("complete_read_budgets")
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


@pytest.mark.usefixtures("complete_read_budgets")
def test_six_read_page_load_duplicate_owner_reads_are_deterministic(calibrated_control_room_client):
    """Deterministic proof that cockpit and shell-summary share cold owner reads."""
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

    # Shared across the six-read page load, including shell-summary.
    assert counts["governance_approvals_collection"] == 1
    assert counts["evolution_decisions_collection"] == 1
    assert counts["incidents_collection"] == 1
    assert counts["deployment_plans_collection"] == 1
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
    # Raise deadlines ONLY during the heavily instrumented profiler pass (~15-20x overhead) so
    # every cockpit section (including meetings/research inside human_inbox) completes and
    # receives full CPU and owner-read attribution. Unprofiled and counterfactual passes keep
    # every production read budget completely unchanged.
    restore_hooks = _install_route_and_section_hooks(client, server)
    owner_events, restore_owner = _install_owner_read_recorder(server)
    profiler = ControlRoomCpuProfiler()
    try:
        with monkeypatch.context() as mp_prof:
            _set_complete_read_budgets(mp_prof)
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

    # 4. Counterfactual candidate-fix CPU savings measured on the calibrated fixture (no prod edits).
    # Every primary candidate runs interleaved paired cold rounds (baseline vs candidate) with
    # authoritative in-round computation (zero baseline answer reuse) and per-round semantic
    # equality assertions (normalizing only documented wall-clock timestamp keys) that fail pytest
    # on any mismatch. Explicit route-omission upper bounds are reported separately and labelled
    # with unmeasured retained-output costs.
    from services.control_plane.bff import persona_provisioning as pp_mod
    from services.control_plane.bff import source_management_client as smc_mod
    from services.control_plane.bff.management_read_models import trading_performance as tp_mod
    from services.control_plane.bff.personas.service import PersonaService
    from services.control_plane.bff.ports import lifecycle_telemetry_governance as ltg
    from services.control_plane.bff.ports import persona_capital_runtime as pcr

    DOCUMENTED_VOLATILE_KEYS = frozenset({
        "snapshot_at",
        "observed_time",
        "last_known_at",
        "last_confirmed_at",
        "checked_at",
        "computed_at",
    })

    def _normalize_volatile(obj: Any) -> Any:
        """Normalize only documented wall-clock timestamp fields before semantic equality checks."""
        if isinstance(obj, dict):
            return {
                k: ("<VOLATILE_TS>" if (k in DOCUMENTED_VOLATILE_KEYS and isinstance(v, str)) else _normalize_volatile(v))
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [_normalize_volatile(v) for v in obj]
        return obj

    def _first_diffs(a: Any, b: Any, path: str = "", limit: int = 10) -> List[Tuple[str, Any, Any]]:
        if len(path) > 256:
            return []
        if type(a) is not type(b):
            return [(path, a, b)]
        if isinstance(a, dict):
            out: List[Tuple[str, Any, Any]] = []
            for k in sorted(set(a) | set(b)):
                if len(out) >= limit:
                    break
                out.extend(_first_diffs(a.get(k), b.get(k), f"{path}.{k}" if path else str(k), limit - len(out)))
            return out
        if isinstance(a, list):
            if len(a) != len(b):
                return [(f"{path}[len]", len(a), len(b))]
            out = []
            for idx, (x, y) in enumerate(zip(a, b)):
                if len(out) >= limit:
                    break
                out.extend(_first_diffs(x, y, f"{path}[{idx}]", limit - len(out)))
            return out
        return [] if a == b else [(path, a, b)]

    def _assert_route_semantically_equal(
        route: str,
        base_body: Any,
        cf_body: Any,
        round_idx: int,
    ) -> None:
        norm_base = _normalize_volatile(base_body)
        norm_cf = _normalize_volatile(cf_body)
        if norm_cf != norm_base:
            diffs = _first_diffs(norm_base, norm_cf)
            raise AssertionError(
                f"Round {round_idx}: semantic equality failed on unchanged route {route}; "
                f"first diffs: {diffs!r}"
            )

    def _assert_all_unchanged_routes_equal(
        unchanged_routes: Sequence[str],
        b_bodies: Dict[str, Any],
        c_bodies: Dict[str, Any],
        round_idx: int,
    ) -> None:
        for route in unchanged_routes:
            _assert_route_semantically_equal(route, b_bodies[route], c_bodies[route], round_idx)

    def _qr_item_eligibility_label(item: Dict[str, Any]) -> str:
        explicit = str(item.get("eligibility") or "").strip().lower()
        if explicit in {"eligible", "insufficient_data", "disqualified"}:
            return explicit
        if item.get("eligible") is True:
            return "eligible"
        reason = str(item.get("exclusion_reason") or "").strip().lower()
        return "insufficient_data" if "telemetry" in reason else "disqualified"

    def _assert_cand1_retained_countdown(
        b_bodies: Dict[str, Any],
        c_bodies: Dict[str, Any],
        c_counts: Dict[str, int],
        round_idx: int,
    ) -> Dict[str, Any]:
        base_qr = b_bodies["/bff/management/quarterly-ranking"]["data"]
        base_formula = b_bodies["/bff/management/quarterly-ranking/formula"]["data"]
        cf_qr = c_bodies["/bff/management/quarterly-ranking"]["data"]
        base_items = list(base_qr["items"])
        cf_items = list(cf_qr["items"])

        assert cf_qr["quarter"] == base_qr["quarter"], f"Round {round_idx}: quarterly quarter mismatch"
        assert cf_qr["formula_version"] == base_formula["formula_version"], f"Round {round_idx}: formula_version mismatch"

        expected_tuples = sorted(
            (
                str(it.get("persona_id") or it.get("id") or ""),
                str(it.get("quarter") or ""),
                bool(it.get("eligible")),
                _qr_item_eligibility_label(it),
                it.get("exclusion_reason"),
                list(it.get("exclusion_codes") or []),
            )
            for it in base_items
        )
        actual_tuples = sorted(
            (
                str(it.get("persona_id") or ""),
                str(it.get("quarter") or ""),
                bool(it.get("eligible")),
                str(it.get("eligibility") or ""),
                it.get("exclusion_reason"),
                list(it.get("exclusion_codes") or []),
            )
            for it in cf_items
        )
        assert actual_tuples == expected_tuples, (
            f"Round {round_idx}: slim countdown items mismatch: actual={actual_tuples} expected={expected_tuples}"
        )
        expected_eligible = sum(1 for row in expected_tuples if row[2] is True)
        expected_disqualified = len(expected_tuples) - expected_eligible
        assert cf_qr["total_count"] == len(expected_tuples), f"Round {round_idx}: total_count mismatch"
        assert cf_qr["eligible_count"] == expected_eligible, f"Round {round_idx}: eligible_count mismatch"
        assert cf_qr["disqualified_count"] == expected_disqualified, f"Round {round_idx}: disqualified_count mismatch"
        assert c_counts.get("evidence_items_collection", 0) == 0, f"Round {round_idx}: evidence_items_collection still called"
        return {
            "quarter": cf_qr["quarter"],
            "formula_version": cf_qr["formula_version"],
            "total_count": cf_qr["total_count"],
            "eligible_count": cf_qr["eligible_count"],
            "disqualified_count": cf_qr["disqualified_count"],
            "evidence_items_calls_after": c_counts.get("evidence_items_collection", 0),
        }

    def _assert_cand5_retained_cockpit(
        b_bodies: Dict[str, Any],
        c_bodies: Dict[str, Any],
        round_idx: int,
    ) -> Dict[str, Any]:
        b_data = b_bodies["/bff/management/cockpit"]["data"]
        c_data = c_bodies["/bff/management/cockpit"]["data"]
        assert c_data["id"] == "management-cockpit", f"Round {round_idx}: cockpit id mismatch"
        assert isinstance(c_data.get("runtime_health"), dict), f"Round {round_idx}: adapter requires runtime_health object"
        assert isinstance(c_data.get("operator_home"), dict) and isinstance(c_data["operator_home"].get("cards"), list), (
            f"Round {round_idx}: adapter requires operator_home.cards array"
        )
        assert _normalize_volatile(c_data["system_health"]) == _normalize_volatile(b_data["system_health"]), (
            f"Round {round_idx}: cockpit system_health mismatch"
        )
        assert _normalize_volatile(c_data["trading_pulse"]["rankings"]) == _normalize_volatile(b_data["trading_pulse"]["rankings"]), (
            f"Round {round_idx}: cockpit trading_pulse.rankings mismatch"
        )
        assert _normalize_volatile(c_data["trading_pulse"]["summary"]) == _normalize_volatile(b_data["trading_pulse"]["summary"]), (
            f"Round {round_idx}: cockpit trading_pulse.summary mismatch"
        )
        assert _normalize_volatile(c_data["today"]) == _normalize_volatile(b_data["today"]), (
            f"Round {round_idx}: cockpit today mismatch"
        )
        assert _normalize_volatile(c_data["attention"]["items"]) == _normalize_volatile(b_data["attention"]["items"]), (
            f"Round {round_idx}: cockpit attention.items mismatch"
        )
        assert _normalize_volatile(c_data["attention"]["summary"]) == _normalize_volatile(b_data["attention"]["summary"]), (
            f"Round {round_idx}: cockpit attention.summary mismatch"
        )
        assert c_data["incomplete_sections"] == b_data["incomplete_sections"], (
            f"Round {round_idx}: cockpit incomplete_sections mismatch"
        )
        assert "runtime_rows" not in c_data["trading_pulse"], f"Round {round_idx}: runtime_rows not stripped"
        assert "active_items" not in c_data["attention"] and "stale_items" not in c_data["attention"], (
            f"Round {round_idx}: duplicate attention arrays not stripped"
        )
        assert c_data["human_inbox"]["data"]["items"] == [], f"Round {round_idx}: human_inbox not skipped"
        assert c_data["alerts"]["items"] == [], f"Round {round_idx}: alerts not skipped"
        assert c_data["anomalies"]["items"] == [], f"Round {round_idx}: anomalies not skipped"
        assert c_data["operator_home"]["cards"] == [], f"Round {round_idx}: operator_home not skipped"
        return {
            "rendered_rankings_count": len(c_data["trading_pulse"]["rankings"]),
            "rendered_today_count": len(c_data["today"]["items"]),
            "rendered_attention_count": len(c_data["attention"]["items"]),
            "operator_scope_status": c_data["trading_pulse"]["summary"]["operator_scope"]["status"],
        }

    def _assert_cand6_retained_capital(
        b_bodies: Dict[str, Any],
        c_bodies: Dict[str, Any],
        round_idx: int,
    ) -> Dict[str, Any]:
        # Unchanged cockpit fields must remain semantically equal to baseline cockpit
        cf_cockpit_without_fold = {
            **c_bodies["/bff/management/cockpit"],
            "data": {
                k: v for k, v in c_bodies["/bff/management/cockpit"]["data"].items()
                if k != "portfolio_book_summary"
            },
        }
        _assert_route_semantically_equal(
            "/bff/management/cockpit(without portfolio_book_summary)",
            b_bodies["/bff/management/cockpit"],
            cf_cockpit_without_fold,
            round_idx,
        )
        base_pb = b_bodies["/bff/management/portfolio-book"]["data"]
        folded = c_bodies["/bff/management/cockpit"]["data"]["portfolio_book_summary"]
        # Every field rendered by TotalCapitalSnapshot.tsx & adapted by adaptTradingCapital at execute-plans@026a5f390
        for scalar_key in (
            "totalNav",
            "totalCash",
            "grossExposure",
            "pnlToday",
            "total_pnl",
            "currency",
            "as_of",
            "unavailable_reasons",
        ):
            assert folded[scalar_key] == base_pb[scalar_key], (
                f"Round {round_idx}: portfolio_book_summary.{scalar_key} mismatch: "
                f"actual={folded[scalar_key]!r} expected={base_pb[scalar_key]!r}"
            )
        persona_keys = ("persona_id", "persona_name", "nav", "cash", "gross_exposure", "pnl", "pnl_today")
        expected_personas = [
            {k: row.get(k) for k in persona_keys}
            for row in (base_pb.get("persona_breakdown") or [])
        ]
        actual_personas = [
            {k: row.get(k) for k in persona_keys}
            for row in (folded.get("persona_breakdown") or [])
        ]
        assert actual_personas == expected_personas, (
            f"Round {round_idx}: portfolio_book_summary.persona_breakdown mismatch: "
            f"actual={actual_personas!r} expected={expected_personas!r}"
        )
        return {
            "retained_capital_fields_matched": [
                "totalNav", "totalCash", "grossExposure", "pnlToday",
                "total_pnl", "currency", "as_of", "unavailable_reasons", "persona_breakdown",
            ],
            "persona_breakdown_count": len(actual_personas),
            "persona_names": [p["persona_name"] for p in actual_personas],
            "currency": folded["currency"],
            "as_of": folded["as_of"],
        }

    svc = server.cockpit_service
    source_details_payload_bytes = json.dumps(server.dataset["data_sources"]["details_by_id"]).encode("utf-8")

    def _run_one_cold_round(routes_seq: Sequence[str]) -> Tuple[float, Dict[str, int], Dict[str, Any], Dict[str, int]]:
        hs._clear_all_caches(server)
        t0_c = time.process_time()
        t0_s = server.server_cpu_seconds
        with ThreadPoolExecutor(max_workers=len(routes_seq)) as pool:
            def _hit(r: str) -> Tuple[str, int, Dict[str, Any]]:
                resp = client.get(r, headers=auth)
                assert resp.status_code == 200, (r, resp.status_code, resp.text[:300])
                return r, len(resp.content), resp.json()
            rows = list(pool.map(_hit, routes_seq))
        cpu = max(0.0, (time.process_time() - t0_c) - (server.server_cpu_seconds - t0_s))
        route_bytes = {r: b for r, b, _ in rows}
        route_bodies = {r: body for r, _, body in rows}
        counts = server.snapshot_counts()
        return cpu, route_bytes, route_bodies, counts

    def _measure_paired_counterfactual(
        *,
        measurement_kind: str,
        description: str,
        apply_patch: Callable[[pytest.MonkeyPatch], None],
        routes: Sequence[str] = SIX_CONTROL_ROOM_ROUTES,
        repeats: int = 5,
        verify_round_fn: Optional[
            Callable[[int, Dict[str, int], Dict[str, Any], Dict[str, int], Dict[str, int], Dict[str, Any], Dict[str, int]], Dict[str, Any]]
        ] = None,
    ) -> Dict[str, Any]:
        base_cpus: List[float] = []
        cf_cpus: List[float] = []
        paired_deltas: List[float] = []
        last_cf_counts: Dict[str, int] = {}
        last_base_counts: Dict[str, int] = {}
        last_verified: Dict[str, Any] = {}
        verified_rounds = 0
        for round_idx in range(repeats):
            b_cpu, b_bytes, b_bodies, b_counts = _run_one_cold_round(SIX_CONTROL_ROOM_ROUTES)
            with monkeypatch.context() as mp:
                apply_patch(mp)
                c_cpu, c_bytes, c_bodies, c_counts = _run_one_cold_round(routes)
            if verify_round_fn is not None:
                last_verified = verify_round_fn(round_idx, b_bytes, b_bodies, b_counts, c_bytes, c_bodies, c_counts)
                verified_rounds += 1
            base_cpus.append(b_cpu)
            cf_cpus.append(c_cpu)
            paired_deltas.append(b_cpu - c_cpu)
            last_base_counts = b_counts
            last_cf_counts = c_counts
        base_med = statistics.median(base_cpus)
        cf_med = statistics.median(cf_cpus)
        delta_med = statistics.median(paired_deltas)
        if verify_round_fn is not None:
            assert verified_rounds == repeats
            verified_payload: Dict[str, Any] = {
                "all_rounds_semantically_verified": True,
                "verified_rounds": verified_rounds,
                "normalized_volatile_keys": sorted(DOCUMENTED_VOLATILE_KEYS),
                **last_verified,
            }
        else:
            verified_payload = {}
        return {
            "measurement_kind": measurement_kind,
            "description": description,
            "routes_executed": list(routes),
            "repeats": repeats,
            "baseline_median_bff_cpu_s": round(base_med, 6),
            "after_median_bff_cpu_s": round(cf_med, 6),
            "median_paired_delta_s": round(delta_med, 6),
            "median_diff_cpu_s": round(base_med - cf_med, 6),
            "removed_pct_of_paired_baseline": round(100.0 * delta_med / max(base_med, 1e-9), 2),
            "paired_deltas_s": [round(x, 6) for x in paired_deltas],
            "owner_calls_total_before": sum(last_base_counts.values()),
            "owner_calls_total_after": sum(last_cf_counts.values()),
            "retained_outputs_verified": verified_payload,
        }

    # Patch builders (composable for both single-candidate and combined retained-output runs)
    def _patch_cand1_slim_quarterly_countdown(mp: pytest.MonkeyPatch) -> None:
        def _slim_get_quarterly_ranking(
            self_svc: Any,
            *,
            quarter: Optional[str] = None,
            caller_tenant_id: str = "",
            snapshot_at: Optional[str] = None,
            **_kw: Any,
        ) -> Dict[str, Any]:
            # Authoritative in-round slim countdown: derives trading-scope membership,
            # quarter window, and full production eligibility from shared owner snapshots
            # (zero baseline answer reuse) without scanning 170-row Postgres provisioning
            # history or issuing 3x /api/source-ingest/evidence/items HTTP calls.
            token = ps._current_persona_service.set(self_svc)
            try:
                snap = snapshot_at or self_svc._utc_now()
                quarter_window = ps._pm12_quarter_window(quarter, snap)
                active_store = self_svc._read_store
                clean_tenant = str(caller_tenant_id or "").strip()

                raw_records = [
                    dict(item)
                    for item in (ps._fleet_persona_directory(active_store) or [])
                    if isinstance(item, dict)
                ]
                raw_records = [r for r in raw_records if not ps._fleet_cls.is_non_trading_persona(r)]
                if clean_tenant:
                    raw_records = [r for r in raw_records if ps._persona_record_tenant_id(r) == clean_tenant]

                all_bindings = [
                    r for r in (ps._fleet_capital_bindings(active_store) or []) if isinstance(r, dict)
                ]
                all_runtimes = [
                    r for r in (ps._fleet_runtime_bindings(active_store) or []) if isinstance(r, dict)
                ]

                sessions_by_persona: Optional[Dict[str, List[Dict[str, Any]]]] = None
                if clean_tenant and "get_sessions_for_persona" not in getattr(active_store, "__dict__", {}):
                    fn = getattr(active_store, "list_sessions_for_persona", None) or getattr(
                        active_store, "get_sessions_for_persona", None
                    )
                    bulk_sessions = fn(None) if callable(fn) else None
                    if bulk_sessions is not None:
                        sessions_by_persona = {}
                        for s in bulk_sessions:
                            if not isinstance(s, dict):
                                continue
                            s_tenant = str(s.get("tenant_id") or (s.get("metadata") or {}).get("tenant_id") or "").strip()
                            if s_tenant and s_tenant != clean_tenant:
                                continue
                            p_id = str(s.get("persona_id") or "").strip()
                            for alt_pid in ([p_id] if p_id else []) + [
                                str(a or "").strip()
                                for a in (s.get("personas") or [])
                                if str(a or "").strip() and str(a or "").strip() != p_id
                            ]:
                                sessions_by_persona.setdefault(alt_pid, []).append(s)

                any_binding_has_tenant = any(
                    r.get("tenant_id") not in (None, "")
                    or (isinstance(r.get("metadata"), dict) and r["metadata"].get("tenant_id") not in (None, ""))
                    for r in all_runtimes
                )
                any_persona_matches_tenant = bool(clean_tenant) and any(
                    str(p.get("tenant_id") or "").strip() == clean_tenant for p in raw_records
                )
                effective_scope_tenant = (
                    clean_tenant if (clean_tenant and (any_persona_matches_tenant or any_binding_has_tenant)) else None
                )
                trading_scope = ps._admit_trading_scope(
                    raw_records,
                    all_runtimes,
                    tenant_id=effective_scope_tenant,
                    require_binding_tenant=bool(effective_scope_tenant and any_binding_has_tenant),
                )
                admitted_trading_ids = trading_scope["admitted_persona_ids"]
                admitted_binding_by_persona: Dict[str, Dict[str, Any]] = {}
                for admitted_binding in trading_scope["admitted_bindings"]:
                    admitted_pid = str(admitted_binding.get("persona_id") or "").strip()
                    if admitted_pid:
                        admitted_binding_by_persona[admitted_pid] = admitted_binding

                bindings_by_persona: Dict[str, List[Dict[str, Any]]] = {}
                for binding in all_bindings:
                    bp_id = str(binding.get("persona_id") or "").strip()
                    if bp_id:
                        bindings_by_persona.setdefault(bp_id, []).append(binding)

                runtimes_by_persona: Dict[str, List[Dict[str, Any]]] = {}
                runtimes_by_binding: Dict[str, List[Dict[str, Any]]] = {}
                runtimes_by_identity: Dict[str, List[Dict[str, Any]]] = {}
                for runtime in all_runtimes:
                    rp_id = str(runtime.get("persona_id") or "").strip()
                    if rp_id:
                        runtimes_by_persona.setdefault(rp_id, []).append(runtime)
                    rb_id = str(
                        ps._persona_fleet_record_value(runtime, "persona_capital_binding_id", "binding_id") or ""
                    ).strip()
                    if rb_id:
                        runtimes_by_binding.setdefault(rb_id, []).append(runtime)
                    for val in (runtime.get("runtime_id"), runtime.get("runtime_binding_id"), runtime.get("id")):
                        ident = str(val or "").strip()
                        if ident:
                            runtimes_by_identity.setdefault(ident, []).append(runtime)

                enriched_rows: List[Dict[str, Any]] = []
                for raw in raw_records:
                    persona_id = str(raw.get("persona_id") or raw.get("id") or "").strip()
                    if persona_id not in admitted_trading_ids:
                        continue
                    persona_bindings = bindings_by_persona.get(persona_id, [])
                    persona_sessions = sessions_by_persona.get(persona_id, []) if sessions_by_persona is not None else None
                    projected = ps._project_persona_league_row(
                        raw,
                        runtime_bindings=all_runtimes,
                        persona_bindings=persona_bindings,
                        persona_sessions=persona_sessions,
                        include_route_policy=False,
                        include_health=False,
                        include_allowed_actions=False,
                        routed_strategies=0,
                    )
                    if projected.get("state") == "retired":
                        continue
                    runtime_candidates: Dict[str, Dict[str, Any]] = {}
                    for runtime in runtimes_by_persona.get(persona_id, []):
                        ident = str(runtime.get("runtime_id") or runtime.get("runtime_binding_id") or runtime.get("id") or "").strip()
                        if ident:
                            runtime_candidates[ident] = runtime
                    for rid in ps._pm12_persona_runtime_ids(projected):
                        for runtime in runtimes_by_identity.get(rid, []):
                            ident = str(runtime.get("runtime_id") or runtime.get("runtime_binding_id") or runtime.get("id") or "").strip()
                            if ident:
                                runtime_candidates[ident] = runtime
                    for binding in persona_bindings:
                        for val in (binding.get("id"), binding.get("binding_id"), binding.get("persona_capital_binding_id")):
                            bid = str(val or "").strip()
                            if bid:
                                for runtime in runtimes_by_binding.get(bid, []):
                                    ident = str(runtime.get("runtime_id") or runtime.get("runtime_binding_id") or runtime.get("id") or "").strip()
                                    if ident:
                                        runtime_candidates[ident] = runtime
                    enriched_row = ps._enrich_persona_item_with_bindings(
                        projected,
                        bindings=persona_bindings,
                        runtimes=list(runtime_candidates.values()),
                        persona=raw,
                        league_entry={},
                        persona_sessions=persona_sessions,
                    )
                    enriched_row["trading_scope_admitted"] = True
                    if persona_id in admitted_binding_by_persona and not enriched_row.get("runtime_binding_id"):
                        admitted_rb_id = tp_mod.binding_id_of(admitted_binding_by_persona[persona_id])
                        if admitted_rb_id:
                            enriched_row["runtime_binding_id"] = admitted_rb_id
                    enriched_rows.append(enriched_row)

                rows = sorted(enriched_rows, key=lambda row: str(row.get("name") or row.get("id") or ""))
                ranked_items = ps._pm12_quarterly_ranking_items(rows, quarter_window=quarter_window)
                formula = ps._pm12_quarter_formula_payload()
                slim_items = [
                    {
                        "persona_id": str(it.get("persona_id") or it.get("id") or ""),
                        "quarter": str(it.get("quarter") or quarter_window["quarter"]),
                        "eligible": bool(it.get("eligible")),
                        "eligibility": _qr_item_eligibility_label(it),
                        "exclusion_reason": it.get("exclusion_reason"),
                        "exclusion_codes": list(it.get("exclusion_codes") or []),
                    }
                    for it in ranked_items
                ]
                eligible_count = sum(1 for it in slim_items if it["eligible"] is True)
                disqualified_count = len(slim_items) - eligible_count
                return {
                    "data": {
                        "quarter": quarter_window["quarter"],
                        "formula_version": formula["formula_version"],
                        "eligible_count": eligible_count,
                        "disqualified_count": disqualified_count,
                        "total_count": len(slim_items),
                        "items": slim_items,
                    },
                    "meta": {
                        **self_svc._snapshot_meta(snap),
                        "surfaces": {"quarterly_ranking": {"status": "ok", "source": "slim_countdown_counterfactual"}},
                    },
                }
            finally:
                ps._current_persona_service.reset(token)

        mp.setattr(PersonaService, "get_quarterly_ranking", _slim_get_quarterly_ranking)

    def _patch_cand2a_snapshot_and_port_copies(mp: pytest.MonkeyPatch) -> None:
        mp.setattr(reads, "_snapshot_size", lambda _val: 1024)
        mp.setattr(ltg.DomainTelemetryPort, "_copy_json_value", staticmethod(lambda v: v))
        mp.setattr(pcr, "_deep_copy", lambda v: v)

    def _patch_cand2b_provisioning_deepcopy(mp: pytest.MonkeyPatch) -> None:
        mp.setattr(pp_mod, "deepcopy", lambda v: v)
        mp.setattr(server.provisioning_store, "_directory_size", lambda _val: 1024)

    def _patch_cand3_shell_summary_share_and_dedupe(mp: pytest.MonkeyPatch) -> None:
        from services.control_plane.bff.ports import ooda_management as om_mod
        mp.setattr(reads, "_COCKPIT_READ_PATHS", reads._COCKPIT_READ_PATHS | {"/bff/management/shell-summary"})
        store = svc._resolve_store()
        orig_dataset_source = getattr(store, "dataset_source", None)
        if callable(orig_dataset_source):
            def _fast_dataset_source(dataset: str) -> str:
                if dataset in {"approval_queue_items", "governance_review_queue_items", "incidents"}:
                    return "service"
                return orig_dataset_source(dataset)
            mp.setattr(store, "dataset_source", _fast_dataset_source)
        orig_cached = reads.cached_owner_call

        def _fetch_all_approvals() -> Any:
            return reads.approval_owner.list_decisions(reads.authorization.get())

        def _fetch_all_evo(extract_key: Any) -> Any:
            auth_val = reads.authorization.get() or ""
            tok = auth_val.removeprefix("Bearer ").strip()
            ct = reads.bound_tenant({}, tenant_id=reads.selected_tenant.get(), auth_token=tok)
            body = reads._evolution_http_get(f"http://127.0.0.1:{server.port}/api/evolution/proposals", tok, ct)
            return body.get(extract_key) if extract_key and isinstance(body, dict) else body

        def _shared_cached_owner_call(key: Any, fn: Callable[[], Any]) -> Any:
            if isinstance(key, tuple) and key:
                tag = str(key[0])
                if tag in {"approval_records", "pending_approval_records"}:
                    rows_all = reads.reusable_read_snapshot(("cf_shared", "approvals"), _fetch_all_approvals)
                    if tag == "pending_approval_records":
                        return [
                            r for r in (rows_all or [])
                            if str(r.get("decision_state") or r.get("state") or r.get("status") or "").strip().lower()
                            in {"proposed", "under_review", "reviewed", "pending", "in_review"}
                        ]
                    return rows_all
                if tag == "evo_records":
                    path = str(key[1]) if len(key) > 1 else ""
                    extract_key = key[3] if len(key) > 3 else None
                    rows_all = reads.reusable_read_snapshot(
                        ("cf_shared", "evolution_proposals"),
                        lambda: _fetch_all_evo(extract_key),
                    )
                    if "decision_state=" in path:
                        return [
                            r for r in (rows_all or [])
                            if str(r.get("decision_state") or r.get("state") or r.get("status") or "").strip().lower()
                            in {"reviewed", "under_review", "in_review"}
                        ]
                    return rows_all
                if "incident" in tag or (len(key) > 1 and "/api/incidents" in str(key[1])):
                    return reads.reusable_read_snapshot(("cf_shared", "incidents"), fn)
                if tag == "http_records" and len(key) > 1 and str(key[1]).split("?", 1)[0] == "/api/deployment/plans":
                    return reads.reusable_read_snapshot(("cf_shared", "deployment_plans"), fn)
            return orig_cached(key, fn)

        mp.setattr(reads, "cached_owner_call", _shared_cached_owner_call)
        mp.setattr(ltg, "cached_owner_call", _shared_cached_owner_call)
        if hasattr(om_mod, "cached_owner_call"):
            mp.setattr(om_mod, "cached_owner_call", _shared_cached_owner_call)

    def _patch_cand4_batch_data_sources(mp: pytest.MonkeyPatch) -> None:
        orig_list_sources = smc_mod.SourceManagementClient.list_sources
        batch_details_cache: Dict[int, Dict[str, Any]] = {}
        def _batch_list_sources(self_cli: Any, **kwargs: Any) -> Dict[str, Any]:
            res = orig_list_sources(self_cli, **kwargs)
            # Simulate single-response JSON decode of embedded details on the batch list endpoint
            batch_details_cache[id(self_cli)] = json.loads(source_details_payload_bytes)
            return res
        def _batch_get_source(self_cli: Any, source_instance_id: str) -> Dict[str, Any]:
            details = batch_details_cache.get(id(self_cli))
            if details is not None and source_instance_id in details:
                return details[source_instance_id]
            return server.dataset["data_sources"]["details_by_id"][source_instance_id]
        mp.setattr(smc_mod.SourceManagementClient, "list_sources", _batch_list_sources)
        mp.setattr(smc_mod.SourceManagementClient, "get_source", _batch_get_source)

    def _patch_cand5_overview_only_cockpit(mp: pytest.MonkeyPatch) -> None:
        empty_meta = lambda s: {"meta": {"surfaces": {s: {"status": "ok", "source": "skipped_overview_counterfactual"}}}}
        mp.setattr(svc, "get_human_inbox", lambda **kw: {"data": {"items": [], "summary": {}}, **empty_meta("human_inbox")})
        mp.setattr(svc, "get_operator_alerts", lambda **kw: {"alerts": [], "summary": {}, **empty_meta("alerts")})
        mp.setattr(svc, "get_management_anomalies", lambda **kw: {"items": [], "summary": {}, **empty_meta("management_anomalies")})
        mp.setattr(svc, "get_operator_home", lambda **kw: {"cards": [], **empty_meta("operator_home")})
        orig_cockpit = svc.get_management_cockpit
        def _overview_cockpit(**kw: Any) -> Dict[str, Any]:
            payload = orig_cockpit(**kw)
            data = payload.get("data")
            if isinstance(data, dict):
                tp = data.get("trading_pulse")
                if isinstance(tp, dict):
                    tp.pop("runtime_rows", None)
                    tp.pop("cards", None)
                att = data.get("attention")
                if isinstance(att, dict):
                    att.pop("active_items", None)
                    att.pop("stale_items", None)
            return payload
        mp.setattr(svc, "get_management_cockpit", _overview_cockpit)

    def _patch_cand6_fold_portfolio_book_into_cockpit(mp: pytest.MonkeyPatch) -> None:
        orig_cockpit = svc.get_management_cockpit
        def _cockpit_with_capital_totals(**kw: Any) -> Dict[str, Any]:
            payload = orig_cockpit(**kw)
            snap = str((payload.get("data") or {}).get("snapshot_at") or svc._utc_now())
            store = svc._resolve_store()
            raw_personas = [
                p
                for p in (reads.shared_persona_directory_list(store, lambda: store.list_personas()) or [])
                if isinstance(p, dict)
            ]
            all_runtimes = [
                r for r in (store.list_runtime_bindings() or []) if isinstance(r, dict)
            ]
            telemetry_summaries = [
                t for t in (store.list_telemetry_summaries() or []) if isinstance(t, dict)
            ]
            caller_tenant = reads.selected_tenant.get()
            if reads.authorization.get():
                try:
                    caller_tenant = reads.verified_caller_tenant()
                except Exception:
                    pass
            any_binding_has_tenant = any(
                r.get("tenant_id") not in (None, "")
                or (isinstance(r.get("metadata"), dict) and r["metadata"].get("tenant_id") not in (None, ""))
                for r in all_runtimes
            )
            any_persona_matches_tenant = bool(caller_tenant) and any(
                str(p.get("tenant_id") or "").strip() == str(caller_tenant) for p in raw_personas
            )
            effective_tenant = (
                str(caller_tenant)
                if (caller_tenant and (any_persona_matches_tenant or any_binding_has_tenant))
                else None
            )
            # Exact production trading-scope admission and ledger valuation from pm12/service.py
            trading_scope = tp_mod.admit_trading_scope(
                raw_personas,
                all_runtimes,
                tenant_id=effective_tenant,
                require_binding_tenant=bool(effective_tenant and any_binding_has_tenant),
            )
            admitted_bindings = trading_scope["admitted_bindings"]
            personas_by_id = trading_scope["personas_by_id"]

            telemetry_by_runtime_id: Dict[str, Dict[str, Any]] = {}
            telemetry_by_rb_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for rec in telemetry_summaries:
                r_rid = str(rec.get("runtime_id") or rec.get("id") or "").strip()
                r_bid = str(rec.get("runtime_binding_id") or rec.get("binding_id") or "").strip()
                if r_rid:
                    telemetry_by_runtime_id[r_rid] = rec
                if r_rid and r_bid:
                    telemetry_by_rb_key[(r_rid, r_bid)] = rec

            perf_rows: List[Dict[str, Any]] = []
            for binding in admitted_bindings:
                rid = tp_mod.runtime_id_of(binding)
                bid = tp_mod.binding_id_of(binding)
                pid = str(binding.get("persona_id") or "").strip()
                matched_tel = telemetry_by_rb_key.get((rid, bid)) if (rid and bid) else None
                if matched_tel is None and rid:
                    matched_tel = telemetry_by_runtime_id.get(rid)
                perf_rows.append(
                    tp_mod.extract_binding_ledger_performance(
                        binding,
                        matched_tel if isinstance(matched_tel, dict) else None,
                        snapshot_at=snap,
                        persona=personas_by_id.get(pid),
                    )
                )
            trading_totals = tp_mod.compute_trading_portfolio_totals(perf_rows)
            data = payload.get("data")
            if isinstance(data, dict):
                data["portfolio_book_summary"] = {
                    "totalNav": trading_totals["totalNav"],
                    "totalCash": trading_totals["totalCash"],
                    "grossExposure": trading_totals["grossExposure"],
                    "pnlToday": trading_totals["pnlToday"],
                    "total_pnl": trading_totals["total_pnl"],
                    "currency": trading_totals["currency"],
                    "as_of": trading_totals["as_of"],
                    "unavailable_reasons": trading_totals["unavailable_reasons"],
                    "persona_breakdown": [
                        {
                            "persona_id": row.get("persona_id"),
                            "persona_name": row.get("persona_name"),
                            "nav": row.get("nav"),
                            "cash": row.get("cash"),
                            "gross_exposure": row.get("gross_exposure"),
                            "pnl": row.get("pnl"),
                            "pnl_today": row.get("pnl_today"),
                        }
                        for row in (trading_totals.get("persona_breakdown") or [])
                    ],
                }
            return payload
        mp.setattr(svc, "get_management_cockpit", _cockpit_with_capital_totals)

    counterfactuals: Dict[str, Any] = {}

    def _verify_all_six_unchanged(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        _c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        _assert_all_unchanged_routes_equal(SIX_CONTROL_ROOM_ROUTES, b_bodies, c_bodies, round_idx)
        return {
            "unchanged_routes_verified": list(SIX_CONTROL_ROOM_ROUTES),
            "total_response_bytes_after": sum(c_bytes.values()),
        }

    def _verify_cand1_round(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        unchanged = tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/quarterly-ranking")
        _assert_all_unchanged_routes_equal(unchanged, b_bodies, c_bodies, round_idx)
        qr_info = _assert_cand1_retained_countdown(b_bodies, c_bodies, c_counts, round_idx)
        return {
            "unchanged_routes_verified": list(unchanged),
            "quarterly_ranking_bytes": c_bytes["/bff/management/quarterly-ranking"],
            **qr_info,
        }

    counterfactuals["cand1_slim_quarterly_ranking_countdown"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run; /quarterly-ranking derives trading-scope membership, quarter window, and full production eligibility in-round from shared snapshots (zero baseline answer reuse) without scanning 170-row Postgres provisioning history or 3x evidence_items HTTP fetches.",
        apply_patch=_patch_cand1_slim_quarterly_countdown,
        verify_round_fn=_verify_cand1_round,
    )

    counterfactuals["cand2a_snapshot_size_and_port_deep_copies"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with semantically identical responses; O(1) _snapshot_size charge and zero-copy borrowed reads on DomainTelemetryPort._copy_json_value and pcr._deep_copy.",
        apply_patch=_patch_cand2a_snapshot_and_port_copies,
        verify_round_fn=_verify_all_six_unchanged,
    )

    counterfactuals["cand2b_provisioning_directory_deepcopy_and_sizing"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with semantically identical responses; skip deepcopy + _directory_size graph walk in PostgresPersonaProvisioningStore.list_for_directory.",
        apply_patch=_patch_cand2b_provisioning_deepcopy,
        verify_round_fn=_verify_all_six_unchanged,
    )

    def _patch_cand2_combined(mp: pytest.MonkeyPatch) -> None:
        _patch_cand2a_snapshot_and_port_copies(mp)
        _patch_cand2b_provisioning_deepcopy(mp)

    counterfactuals["cand2_combined_copy_and_sizing_elimination"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with semantically identical responses; combines CAND-2a (_snapshot_size + port deep copies) and CAND-2b (provisioning directory deepcopy + sizing).",
        apply_patch=_patch_cand2_combined,
        verify_round_fn=_verify_all_six_unchanged,
    )

    def _verify_cand3_round(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        _assert_all_unchanged_routes_equal(SIX_CONTROL_ROOM_ROUTES, b_bodies, c_bodies, round_idx)
        assert c_counts.get("governance_approvals_collection", 0) <= 1, f"Round {round_idx}: approvals not deduped"
        assert c_counts.get("evolution_decisions_collection", 0) <= 1, f"Round {round_idx}: evolution not deduped"
        assert c_counts.get("incidents_collection", 0) <= 1, f"Round {round_idx}: incidents not deduped"
        assert c_counts.get("deployment_plans_collection", 0) <= 1, f"Round {round_idx}: plans not deduped"
        return {
            "unchanged_routes_verified": list(SIX_CONTROL_ROOM_ROUTES),
            "shell_summary_bytes": c_bytes["/bff/management/shell-summary"],
            "approvals_calls_after": c_counts.get("governance_approvals_collection", 0),
            "evolution_calls_after": c_counts.get("evolution_decisions_collection", 0),
            "incidents_calls_after": c_counts.get("incidents_collection", 0),
            "deployment_plans_calls_after": c_counts.get("deployment_plans_collection", 0),
        }

    counterfactuals["cand3_shell_summary_share_and_dedupe_owner_reads"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with semantically identical responses; /shell-summary added to _COCKPIT_READ_PATHS, redundant dataset_source() approval GET removed, and approvals/evolution/incidents/plans shared across cockpit and shell-summary.",
        apply_patch=_patch_cand3_shell_summary_share_and_dedupe,
        verify_round_fn=_verify_cand3_round,
    )

    def _verify_cand4_round(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        _assert_all_unchanged_routes_equal(SIX_CONTROL_ROOM_ROUTES, b_bodies, c_bodies, round_idx)
        assert c_counts.get("source_mgmt_list_sources", 0) == 1, f"Round {round_idx}: expected 1 list_sources call"
        assert c_counts.get("source_mgmt_get_source", 0) == 0, f"Round {round_idx}: expected 0 get_source calls"
        return {
            "unchanged_routes_verified": list(SIX_CONTROL_ROOM_ROUTES),
            "data_sources_items": len(c_bodies["/bff/management/data-sources/summary?page_size=200"]["data"]["items"]),
            "data_sources_bytes": c_bytes["/bff/management/data-sources/summary?page_size=200"],
            "list_sources_calls_after": c_counts.get("source_mgmt_list_sources", 0),
            "get_source_calls_after": c_counts.get("source_mgmt_get_source", 0),
        }

    counterfactuals["cand4_batch_data_sources_summary_owner_read"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with semantically identical responses; /data-sources/summary executes 1 list_sources HTTP call + 1 batch JSON decode of 35 details and full 35-item projection/serialization instead of 35 N+1 get_source HTTP calls.",
        apply_patch=_patch_cand4_batch_data_sources,
        verify_round_fn=_verify_cand4_round,
    )

    def _verify_cand5_round(
        round_idx: int,
        b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        _c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        unchanged = tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/cockpit")
        _assert_all_unchanged_routes_equal(unchanged, b_bodies, c_bodies, round_idx)
        cockpit_info = _assert_cand5_retained_cockpit(b_bodies, c_bodies, round_idx)
        return {
            "unchanged_routes_verified": list(unchanged),
            "cockpit_bytes_before": b_bytes["/bff/management/cockpit"],
            "cockpit_bytes_after": c_bytes["/bff/management/cockpit"],
            **cockpit_info,
        }

    counterfactuals["cand5_overview_only_cockpit_skip_unrendered"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run; /cockpit skips 4 unrendered sections (human_inbox/persona_readiness, alerts, anomalies, operator_home) and omits unrendered trading_pulse.runtime_rows + duplicate attention arrays while retaining all rendered fields verified against baseline.",
        apply_patch=_patch_cand5_overview_only_cockpit,
        verify_round_fn=_verify_cand5_round,
    )

    def _verify_cand6_round(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        _c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        unchanged = tuple(
            r for r in SIX_CONTROL_ROOM_ROUTES if r not in {"/bff/management/cockpit", "/bff/management/portfolio-book"}
        )
        _assert_all_unchanged_routes_equal(unchanged, b_bodies, c_bodies, round_idx)
        cap_info = _assert_cand6_retained_capital(b_bodies, c_bodies, round_idx)
        return {
            "unchanged_routes_verified": list(unchanged),
            "cockpit_bytes_after": c_bytes["/bff/management/cockpit"],
            **cap_info,
        }

    counterfactuals["cand6_fold_portfolio_book_totals_into_cockpit"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="5 concurrent routes (omitting standalone /portfolio-book) while /cockpit computes and returns all retained TotalCapitalSnapshot.tsx display values (totalNav, totalCash, grossExposure, pnlToday, total_pnl, currency, as_of, unavailable_reasons, persona_breakdown with persona names) using production trading-scope/valuation semantics on shared snapshots.",
        apply_patch=_patch_cand6_fold_portfolio_book_into_cockpit,
        routes=tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/portfolio-book"),
        verify_round_fn=_verify_cand6_round,
    )

    def _patch_combined_bff_internal(mp: pytest.MonkeyPatch) -> None:
        _patch_cand2_combined(mp)
        _patch_cand3_shell_summary_share_and_dedupe(mp)
        _patch_cand4_batch_data_sources(mp)

    def _verify_combined_internal_round(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        _assert_all_unchanged_routes_equal(SIX_CONTROL_ROOM_ROUTES, b_bodies, c_bodies, round_idx)
        assert c_counts.get("source_mgmt_get_source", 0) == 0, f"Round {round_idx}: get_source not batched"
        assert c_counts.get("governance_approvals_collection", 0) <= 1, f"Round {round_idx}: approvals not deduped"
        assert c_counts.get("evolution_decisions_collection", 0) <= 1, f"Round {round_idx}: evolution not deduped"
        assert c_counts.get("incidents_collection", 0) <= 1, f"Round {round_idx}: incidents not deduped"
        assert c_counts.get("deployment_plans_collection", 0) <= 1, f"Round {round_idx}: plans not deduped"
        return {
            "unchanged_routes_verified": list(SIX_CONTROL_ROOM_ROUTES),
            "total_response_bytes_after": sum(c_bytes.values()),
            "get_source_calls_after": c_counts.get("source_mgmt_get_source", 0),
        }

    counterfactuals["combined_bff_internal_only_cand_2_3_4"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with semantically identical responses (zero FE/schema changes): CAND-2 (copy/sizing) + CAND-3 (shell-summary sharing/dedupe) + CAND-4 (batched data-sources).",
        apply_patch=_patch_combined_bff_internal,
        verify_round_fn=_verify_combined_internal_round,
    )

    def _patch_combined_cand_1_to_5(mp: pytest.MonkeyPatch) -> None:
        _patch_cand1_slim_quarterly_countdown(mp)
        _patch_cand2_combined(mp)
        _patch_cand3_shell_summary_share_and_dedupe(mp)
        _patch_cand4_batch_data_sources(mp)
        _patch_cand5_overview_only_cockpit(mp)

    def _verify_combined_cand_1_to_5_round(
        round_idx: int,
        _b_bytes: Dict[str, int],
        b_bodies: Dict[str, Any],
        _b_counts: Dict[str, int],
        c_bytes: Dict[str, int],
        c_bodies: Dict[str, Any],
        c_counts: Dict[str, int],
    ) -> Dict[str, Any]:
        unchanged = (
            "/bff/management/portfolio-book",
            "/bff/management/quarterly-ranking/formula",
            "/bff/management/shell-summary",
            "/bff/management/data-sources/summary?page_size=200",
        )
        _assert_all_unchanged_routes_equal(unchanged, b_bodies, c_bodies, round_idx)
        qr_info = _assert_cand1_retained_countdown(b_bodies, c_bodies, c_counts, round_idx)
        cockpit_info = _assert_cand5_retained_cockpit(b_bodies, c_bodies, round_idx)
        assert c_counts.get("source_mgmt_get_source", 0) == 0, f"Round {round_idx}: get_source not batched"
        assert c_counts.get("governance_approvals_collection", 0) <= 1, f"Round {round_idx}: approvals not deduped"
        assert c_counts.get("evolution_decisions_collection", 0) <= 1, f"Round {round_idx}: evolution not deduped"
        assert c_counts.get("incidents_collection", 0) <= 1, f"Round {round_idx}: incidents not deduped"
        assert c_counts.get("deployment_plans_collection", 0) <= 1, f"Round {round_idx}: plans not deduped"
        return {
            "unchanged_routes_verified": list(unchanged),
            "total_response_bytes_after": sum(c_bytes.values()),
            "cockpit_bytes_after": c_bytes["/bff/management/cockpit"],
            "quarterly_ranking_bytes_after": c_bytes["/bff/management/quarterly-ranking"],
            "get_source_calls_after": c_counts.get("source_mgmt_get_source", 0),
            **qr_info,
            **cockpit_info,
        }

    counterfactuals["combined_retained_output_cand_1_to_5"] = _measure_paired_counterfactual(
        measurement_kind="retained_output_counterfactual",
        description="All 6 routes run with every rendered control-room output computed from authoritative inputs and semantically verified on every round: CAND-1 (in-round slim countdown) + CAND-2 (copy/sizing) + CAND-3 (shell-summary share/dedupe) + CAND-4 (batched data-sources) + CAND-5 (overview-only cockpit), plus full /portfolio-book and /formula.",
        apply_patch=_patch_combined_cand_1_to_5,
        verify_round_fn=_verify_combined_cand_1_to_5_round,
    )

    # Explicit optimistic route-omission upper bounds (retained-output costs unmeasured; NOT primary candidate savings)
    optimistic_route_omission_bounds: Dict[str, Any] = {
        "omit_quarterly_ranking_route": _measure_paired_counterfactual(
            measurement_kind="optimistic_route_omission_upper_bound",
            description="Optimistic upper bound: omits /quarterly-ranking completely; retained countdown computation/serialization cost is unmeasured.",
            apply_patch=lambda _mp: None,
            routes=tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/quarterly-ranking"),
            repeats=3,
        ),
        "omit_data_sources_summary_route": _measure_paired_counterfactual(
            measurement_kind="optimistic_route_omission_upper_bound",
            description="Optimistic upper bound: omits /data-sources/summary completely; retained 35-item projection/serialization cost is unmeasured.",
            apply_patch=lambda _mp: None,
            routes=tuple(r for r in SIX_CONTROL_ROOM_ROUTES if not r.startswith("/bff/management/data-sources/summary")),
            repeats=3,
        ),
        "omit_shell_summary_route": _measure_paired_counterfactual(
            measurement_kind="optimistic_route_omission_upper_bound",
            description="Optimistic upper bound: omits /shell-summary completely; retained shell-summary count/job cost is unmeasured.",
            apply_patch=lambda _mp: None,
            routes=tuple(r for r in SIX_CONTROL_ROOM_ROUTES if r != "/bff/management/shell-summary"),
            repeats=3,
        ),
        "combined_omit_quarterly_shell_datasources": _measure_paired_counterfactual(
            measurement_kind="optimistic_route_omission_upper_bound",
            description="Optimistic upper bound: combines CAND-2 + CAND-5 while omitting /quarterly-ranking, /shell-summary, and /data-sources/summary completely; retained-output costs for those 3 routes are unmeasured.",
            apply_patch=lambda mp: (_patch_cand2_combined(mp), _patch_cand5_overview_only_cockpit(mp)),
            routes=("/bff/management/cockpit", "/bff/management/portfolio-book", "/bff/management/quarterly-ranking/formula"),
            repeats=3,
        ),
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
        "optimistic_route_omission_bounds": optimistic_route_omission_bounds,
    }
    Path(out_path).write_text(json.dumps(output_payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _read_timeout_sections(value: Any, path: str = "$") -> Iterator[str]:
    """Include nested inbox contributors even when the aggregate has a different reason."""
    if isinstance(value, dict):
        reason = value.get("reason")
        if isinstance(reason, str) and ("read_timeout" in reason or "timed out" in reason):
            yield f"{path} ({reason})"
        for key, child in value.items():
            yield from _read_timeout_sections(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _read_timeout_sections(child, f"{path}[{index}]")


@pytest.mark.usefixtures("complete_read_budgets")
def test_one_owner_state_read_matches_legacy_on_five_paired_rounds(calibrated_control_room_client):
    """Real client + loopback owner; all six routes equal, no candidate production patches."""
    client, server = calibrated_control_room_client
    auth = {"Authorization": source._make_auth_header()}
    volatile = {"snapshot_at", "observed_time", "last_known_at", "last_confirmed_at", "checked_at", "computed_at"}

    def normalize(value):
        if isinstance(value, dict):
            return {k: ("<VOLATILE_TS>" if k in volatile and isinstance(v, str) else normalize(v))
                    for k, v in value.items()}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        return value

    paired = []
    measure_cpu = bool(os.getenv("DATA_SOURCES_ONE_OWNER_CPU_OUTPUT"))
    for round_index in range(5):
        samples = {}
        # Alternate order so the optimized pass does not always get warmed Python caches.
        for embedded in ((False, True) if round_index % 2 == 0 else (True, False)):
            server.embed_source_state = embedded
            result = _measure_unprofiled_concurrent(client, server, SIX_CONTROL_ROOM_ROUTES, auth, repeats=1)
            side = "embedded" if embedded else "legacy"
            for route in SIX_CONTROL_ROOM_ROUTES:
                timeouts = list(_read_timeout_sections(result["bodies"][route]))
                assert not timeouts, f"round {round_index + 1} {side} {route} read_timeout: {timeouts}"
            counts = result["owner_calls"]
            assert counts["source_mgmt_list_sources"] == 1
            assert counts.get("source_mgmt_get_source", 0) == (0 if embedded else 35)
            assert counts.get("source_mgmt_list_definitions", 0) == 0
            assert len(result["bodies"][SIX_CONTROL_ROOM_ROUTES[-1]]["data"]["items"]) == 35
            samples[embedded] = result
        for route in SIX_CONTROL_ROOM_ROUTES:
            assert normalize(samples[False]["bodies"][route]) == normalize(samples[True]["bodies"][route]), (round_index, route)
        paired.append({
            "round": round_index + 1, "six_routes_semantically_equal": True,
            "legacy_summary_owner_calls": 36, "embedded_summary_owner_calls": 1,
            **({"legacy_bff_cpu_seconds": samples[False]["median_bff_cpu_seconds"],
                "embedded_bff_cpu_seconds": samples[True]["median_bff_cpu_seconds"]} if measure_cpu else {}),
        })
    if measure_cpu:
        Path(os.environ["DATA_SOURCES_ONE_OWNER_CPU_OUTPUT"]).write_text(json.dumps({
            "paired_rounds": paired, "normalized_timestamp_keys": sorted(volatile),
            "legacy_median_bff_cpu_seconds": statistics.median(s["legacy_bff_cpu_seconds"] for s in paired),
            "embedded_median_bff_cpu_seconds": statistics.median(s["embedded_bff_cpu_seconds"] for s in paired),
            "measurement_only": True, "hosted_performance_claim": False,
        }, indent=2) + "\n")
