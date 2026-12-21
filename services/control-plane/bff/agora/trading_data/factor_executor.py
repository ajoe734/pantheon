"""Bounded subprocess executor for canonical ``factor_rule_eval.v2`` evaluation.

Executes ``services.registry.factor_rule.evaluate_factor_series_detailed`` outside
the BFF request thread / asyncio event loop inside a bounded pool of isolated
child Python processes (no separate microservice, no durable job queue, no
persistent storage writer).

Runtime Budget (in-memory & ephemeral child processes only; 0 B/day persistent growth):
- Live child processes: hard-capped at ``profile.max_workers`` per replica
  (default 2; aggregate ``max_workers * replica_count``); each worker runs with
  bounded ``RLIMIT_AS`` (default 512 MiB) and recycles after
  ``worker_max_tasks_before_recycle`` (default 256) completions.
- Pending queue: hard-capped at ``profile.max_queue_size`` entries (default 16)
  and ``profile.max_queue_bytes`` serialized input bytes (default 8 MiB);
  rejected, expired, or cancelled items release their bytes immediately.
- Fairness state: per-tenant / per-user in-flight, queued, and rolling 60s
  weighted-cost tables prune empty entries and hard-cap principal keys at
  ``MAX_FAIRNESS_KEYS`` (4096), failing closed with ``COMPUTE_BUSY`` if saturated.
- Termination & cleanup: overrun or cancelled in-flight jobs terminate the child
  via ``SIGTERM`` -> grace -> ``SIGKILL`` and block on ``proc.wait()`` BEFORE
  releasing admission tokens, preventing zombie accumulation and phantom capacity.
  All live children are terminated and reaped on ``shutdown()`` / GC / ``atexit``.
"""
from __future__ import annotations

import asyncio
import atexit
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import resource
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, TypeVar
import weakref

_REPO_ROOT = Path(__file__).resolve().parents[5]
if __name__ == "__main__":
    try:
        from services.registry import factor_rule as fr
    except ImportError:
        sys.path.insert(0, str(_REPO_ROOT))
        from services.registry import factor_rule as fr
else:
    from services.registry import factor_rule as fr

FACTOR_EXEC_PROFILE_VERSION = "factor_exec_profile.v1"
MAX_FAIRNESS_KEYS = 4096
_FRAME_HEADER = struct.Struct(">I")
_READY_BANNER = b"RDY\n"

# Operator cost weights per bar*window (SD_FREEZE_DATA_FACTOR.md §5.2).
_SINGLE_PASS_ROLLING_OPS = frozenset({
    "ts_mean", "ts_sum", "ts_min", "ts_max", "ts_argmax", "ts_argmin", "ts_decay_linear",
})
_MULTI_PASS_ROLLING_OPS = frozenset({
    "ts_std", "ts_zscore", "ts_slope", "ts_rsquare", "ts_resi",
})
_COVARIANCE_ROLLING_OPS = frozenset({"ts_corr", "ts_cov"})
_SORT_ROLLING_OPS = frozenset({"ts_rank", "ts_quantile"})


@dataclass(frozen=True)
class FactorExecutionProfile:
    """Versioned calibrated resource profile for bounded Factor execution.

    Every bound must be finite and strictly positive (no implicit unlimited defaults).
    """

    profile_version: str = FACTOR_EXEC_PROFILE_VERSION
    replica_count: int = 1
    fairness_mode: str = "conservative_partition"  # "conservative_partition" | "coordinated"

    # Input & weighted AST admission caps
    max_ast_bytes: int = 32_768
    max_ast_nodes: int = 128
    max_ast_depth: int = fr.MAX_FACTOR_AST_DEPTH
    max_features: int = 16
    max_total_bars: int = 5_504  # 5,000 output + 504 max rolling warmup
    max_input_bytes: int = 2 * 1024 * 1024
    max_output_bytes: int = 4 * 1024 * 1024
    max_weighted_cost: int = 3_000_000

    # Subprocess worker pool capacity & memory cap
    max_workers: int = 2
    worker_memory_limit_bytes: int = 512 * 1024 * 1024
    worker_max_tasks_before_recycle: int = 256

    # Queue bounds
    max_queue_size: int = 16
    max_queue_bytes: int = 8 * 1024 * 1024

    # Aggregate principal fairness caps (partitioned by replica_count or coordinated)
    aggregate_tenant_max_in_flight: int = 1
    aggregate_tenant_max_queued: int = 4
    aggregate_user_max_in_flight: int = 1
    aggregate_user_max_queued: int = 2
    aggregate_tenant_cost_per_minute: int = 15_000_000
    aggregate_user_cost_per_minute: int = 8_000_000

    # Time budgets
    provider_deadline_seconds: float = 2.0
    queue_deadline_seconds: float = 2.0
    execution_deadline_seconds: float = 5.0
    worker_cpu_limit_seconds: float = 5.0
    total_deadline_seconds: float = 8.0

    # Termination & restart recovery bounds
    terminate_grace_seconds: float = 0.05
    max_restarts_per_minute: int = 12

    def __post_init__(self) -> None:
        if not isinstance(self.profile_version, str) or not self.profile_version.strip():
            raise ValueError("profile_version must be a non-empty string")
        if self.fairness_mode not in {"conservative_partition", "coordinated"}:
            raise ValueError("fairness_mode must be 'conservative_partition' or 'coordinated'")
        int_fields = (
            "replica_count", "max_ast_bytes", "max_ast_nodes", "max_ast_depth",
            "max_features", "max_total_bars", "max_input_bytes", "max_output_bytes",
            "max_weighted_cost", "max_workers", "worker_memory_limit_bytes",
            "worker_max_tasks_before_recycle", "max_queue_size", "max_queue_bytes",
            "aggregate_tenant_max_in_flight", "aggregate_tenant_max_queued",
            "aggregate_user_max_in_flight", "aggregate_user_max_queued",
            "aggregate_tenant_cost_per_minute", "aggregate_user_cost_per_minute",
            "max_restarts_per_minute",
        )
        for name in int_fields:
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise ValueError(f"{name} must be a positive integer, got {val!r}")
        float_fields = (
            "provider_deadline_seconds", "queue_deadline_seconds",
            "execution_deadline_seconds", "worker_cpu_limit_seconds",
            "total_deadline_seconds", "terminate_grace_seconds",
        )
        for name in float_fields:
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"{name} must be a finite positive number, got {val!r}")
        if self.max_workers > 1 and self.local_tenant_max_in_flight >= self.max_workers:
            # One tenant must never be able to consume all configured worker capacity.
            raise ValueError(
                "local_tenant_max_in_flight must be strictly less than max_workers when max_workers > 1"
            )

    def _partition(self, aggregate: int) -> int:
        if self.fairness_mode == "coordinated":
            return aggregate
        # Conservative integer division guarantees replica_count * local <= aggregate
        # whenever aggregate >= replica_count; otherwise caps at 1 only if aggregate >= 1.
        if aggregate < self.replica_count:
            raise ValueError(
                f"aggregate quota ({aggregate}) cannot be conservatively partitioned across "
                f"{self.replica_count} replicas without violating the aggregate bound"
            )
        return aggregate // self.replica_count

    @property
    def local_tenant_max_in_flight(self) -> int:
        return self._partition(self.aggregate_tenant_max_in_flight)

    @property
    def local_tenant_max_queued(self) -> int:
        return self._partition(self.aggregate_tenant_max_queued)

    @property
    def local_user_max_in_flight(self) -> int:
        return self._partition(self.aggregate_user_max_in_flight)

    @property
    def local_user_max_queued(self) -> int:
        return self._partition(self.aggregate_user_max_queued)

    @property
    def local_tenant_cost_per_minute(self) -> int:
        return self._partition(self.aggregate_tenant_cost_per_minute)

    @property
    def local_user_cost_per_minute(self) -> int:
        return self._partition(self.aggregate_user_cost_per_minute)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "profile_version": self.profile_version,
            "replica_count": self.replica_count,
            "fairness_mode": self.fairness_mode,
            "max_ast_bytes": self.max_ast_bytes,
            "max_ast_nodes": self.max_ast_nodes,
            "max_ast_depth": self.max_ast_depth,
            "max_features": self.max_features,
            "max_total_bars": self.max_total_bars,
            "max_input_bytes": self.max_input_bytes,
            "max_output_bytes": self.max_output_bytes,
            "max_weighted_cost": self.max_weighted_cost,
            "max_workers": self.max_workers,
            "worker_memory_limit_bytes": self.worker_memory_limit_bytes,
            "worker_max_tasks_before_recycle": self.worker_max_tasks_before_recycle,
            "max_queue_size": self.max_queue_size,
            "max_queue_bytes": self.max_queue_bytes,
            "aggregate_tenant_max_in_flight": self.aggregate_tenant_max_in_flight,
            "aggregate_tenant_max_queued": self.aggregate_tenant_max_queued,
            "aggregate_user_max_in_flight": self.aggregate_user_max_in_flight,
            "aggregate_user_max_queued": self.aggregate_user_max_queued,
            "aggregate_tenant_cost_per_minute": self.aggregate_tenant_cost_per_minute,
            "aggregate_user_cost_per_minute": self.aggregate_user_cost_per_minute,
            "local_tenant_max_in_flight": self.local_tenant_max_in_flight,
            "local_tenant_max_queued": self.local_tenant_max_queued,
            "local_user_max_in_flight": self.local_user_max_in_flight,
            "local_user_max_queued": self.local_user_max_queued,
            "local_tenant_cost_per_minute": self.local_tenant_cost_per_minute,
            "local_user_cost_per_minute": self.local_user_cost_per_minute,
            "provider_deadline_seconds": self.provider_deadline_seconds,
            "queue_deadline_seconds": self.queue_deadline_seconds,
            "execution_deadline_seconds": self.execution_deadline_seconds,
            "worker_cpu_limit_seconds": self.worker_cpu_limit_seconds,
            "total_deadline_seconds": self.total_deadline_seconds,
            "terminate_grace_seconds": self.terminate_grace_seconds,
            "max_restarts_per_minute": self.max_restarts_per_minute,
        }


@dataclass(frozen=True)
class ASTCostReport:
    ast_bytes: int
    ast_nodes: int
    ast_depth: int
    feature_count: int
    weighted_cost: int


def inspect_ast_and_cost(
    expression: Mapping[str, Any],
    parameters: Mapping[str, Any],
    n_bars: int,
) -> ASTCostReport:
    """Inspect serialized AST bytes, node count, depth, features, and weighted CPU cost."""
    ast_raw = json.dumps(
        {"expression": expression, "parameters": dict(parameters or {})},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    refs: set[str] = set()
    nodes = 0
    max_depth = 0

    def _walk(node: Any, depth: int) -> int:
        nonlocal nodes, max_depth
        if not isinstance(node, Mapping):
            return 0
        nodes += 1
        if depth > max_depth:
            max_depth = depth
        if "ref" in node:
            refs.add(str(node["ref"]))
            return n_bars
        if "const_param" in node or "const" in node:
            return 1
        op = str(node.get("op", ""))
        args = list(node.get("args", ()))
        own = n_bars
        if (
            op in _SINGLE_PASS_ROLLING_OPS
            or op in _MULTI_PASS_ROLLING_OPS
            or op in _COVARIANCE_ROLLING_OPS
            or op in _SORT_ROLLING_OPS
        ):
            w_arg = args[2] if op in _COVARIANCE_ROLLING_OPS and len(args) > 2 else (
                args[1] if len(args) > 1 else None
            )
            w_val = _resolve_window_int(w_arg, parameters)
            if op in _SINGLE_PASS_ROLLING_OPS:
                weight = 1
            elif op in _MULTI_PASS_ROLLING_OPS:
                weight = 2
            elif op in _COVARIANCE_ROLLING_OPS:
                weight = 3
            else:
                weight = max(2, int(math.ceil(math.log2(max(w_val, 2)))))
            own = n_bars * w_val * weight
        return own + sum(_walk(a, depth + 1) for a in args)

    weighted = _walk(expression, 1)
    return ASTCostReport(
        ast_bytes=len(ast_raw),
        ast_nodes=nodes,
        ast_depth=max_depth,
        feature_count=len(refs),
        weighted_cost=weighted,
    )


def _resolve_window_int(arg: Any, parameters: Mapping[str, Any]) -> int:
    if isinstance(arg, Mapping) and "const_param" in arg:
        pname = str(arg["const_param"])
        if pname not in parameters:
            raise fr.FactorRuleValidationError(f"unknown window parameter '{pname}'")
        raw = parameters[pname]
    elif isinstance(arg, Mapping) and "const" in arg:
        raw = arg["const"]
    else:
        raise fr.FactorRuleValidationError("rolling window is not a bounded integer")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        raise fr.FactorRuleValidationError("rolling window is not a bounded integer")
    val = int(raw)
    if val < 1:
        raise fr.FactorRuleValidationError("rolling window must be >= 1")
    return val


class CancellationToken:
    """Thread-safe cancellation signal propagated into queued and running worker jobs."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: List[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            cbs = list(self._callbacks)
            self._callbacks.clear()
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def on_cancel(self, callback: Callable[[], None]) -> None:
        run_now = False
        with self._lock:
            if self._event.is_set():
                run_now = True
            else:
                self._callbacks.append(callback)
        if run_now:
            try:
                callback()
            except Exception:
                pass


_T = TypeVar("_T")


async def await_cancellable(
    work: Awaitable[_T], token: CancellationToken, *, profile: FactorExecutionProfile
) -> _T:
    """Preserve the sync owner's completion signal even under repeated task cancellation."""
    future = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        token.cancel()
        # The sync owner alone reaps the child and returns permits. Bound the
        # caller's wait even if a foreign provider or thread pool stalls.
        loop = asyncio.get_running_loop()
        end = loop.time() + profile.total_deadline_seconds + profile.terminate_grace_seconds
        while not future.done():
            remaining = end - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait([future], timeout=remaining)
            except asyncio.CancelledError:
                continue  # another cancel must neither detach the owner nor reset the budget
        # Discard any late failure without replacing the caller's cancellation.
        future.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        raise


class FairnessCoordinator(Protocol):
    """Aggregate tenant/user fairness coordinator across one or more replicas."""

    def try_acquire_queue(
        self,
        *,
        tenant_id: str,
        user_id: str,
        weighted_cost: int,
        tenant_max_queued: int,
        user_max_queued: int,
        tenant_cost_per_minute: int,
        user_cost_per_minute: int,
        now: float,
    ) -> bool: ...

    def release_queue(self, *, tenant_id: str, user_id: str, weighted_cost: int = 0) -> None: ...

    def can_start_in_flight(
        self,
        *,
        tenant_id: str,
        user_id: str,
        tenant_max_in_flight: int,
        user_max_in_flight: int,
    ) -> bool: ...

    def try_transition_queue_to_in_flight(
        self,
        *,
        tenant_id: str,
        user_id: str,
        weighted_cost: int,
        tenant_max_in_flight: int,
        user_max_in_flight: int,
        tenant_cost_per_minute: int,
        user_cost_per_minute: int,
        now: float,
    ) -> bool: ...

    def release_in_flight(self, *, tenant_id: str, user_id: str) -> None: ...

    def snapshot(self) -> Dict[str, Any]: ...


class InMemoryFairnessCoordinator:
    """Thread-safe fairness coordinator usable per-replica (conservative partition)
    or shared across multiple executor instances in coordinated mode."""

    def __init__(self, *, max_keys: int = MAX_FAIRNESS_KEYS) -> None:
        self._lock = threading.Lock()
        self._max_keys = max_keys
        self._tenant_queued: Dict[str, int] = {}
        self._user_queued: Dict[Tuple[str, str], int] = {}
        self._tenant_queued_cost: Dict[str, int] = {}
        self._user_queued_cost: Dict[Tuple[str, str], int] = {}
        self._tenant_in_flight: Dict[str, int] = {}
        self._user_in_flight: Dict[Tuple[str, str], int] = {}
        self._tenant_cost: Dict[str, deque] = {}
        self._user_cost: Dict[Tuple[str, str], deque] = {}

    def _prune_cost(self, table: Dict[Any, deque], key: Any, now: float) -> int:
        q = table.get(key)
        if not q:
            return 0
        while q and now - q[0][0] >= 60.0:
            q.popleft()
        if not q:
            del table[key]
            return 0
        return sum(c for _, c in q)

    def _evict_expired_keys(self, table: Dict[Any, deque], now: float) -> None:
        for k in list(table.keys()):
            self._prune_cost(table, k, now)

    def try_acquire_queue(
        self,
        *,
        tenant_id: str,
        user_id: str,
        weighted_cost: int,
        tenant_max_queued: int,
        user_max_queued: int,
        tenant_cost_per_minute: int,
        user_cost_per_minute: int,
        now: float,
    ) -> bool:
        ukey = (tenant_id, user_id)
        with self._lock:
            if len(self._tenant_cost) >= self._max_keys and tenant_id not in self._tenant_cost:
                self._evict_expired_keys(self._tenant_cost, now)
                if len(self._tenant_cost) >= self._max_keys:
                    return False
            if len(self._user_cost) >= self._max_keys and ukey not in self._user_cost:
                self._evict_expired_keys(self._user_cost, now)
                if len(self._user_cost) >= self._max_keys:
                    return False

            if self._tenant_queued.get(tenant_id, 0) >= tenant_max_queued:
                return False
            if self._user_queued.get(ukey, 0) >= user_max_queued:
                return False

            t_cost = self._prune_cost(self._tenant_cost, tenant_id, now) + self._tenant_queued_cost.get(tenant_id, 0)
            u_cost = self._prune_cost(self._user_cost, ukey, now) + self._user_queued_cost.get(ukey, 0)
            if t_cost + weighted_cost > tenant_cost_per_minute:
                return False
            if u_cost + weighted_cost > user_cost_per_minute:
                return False

            self._tenant_queued[tenant_id] = self._tenant_queued.get(tenant_id, 0) + 1
            self._user_queued[ukey] = self._user_queued.get(ukey, 0) + 1
            self._tenant_queued_cost[tenant_id] = self._tenant_queued_cost.get(tenant_id, 0) + weighted_cost
            self._user_queued_cost[ukey] = self._user_queued_cost.get(ukey, 0) + weighted_cost
            return True

    def release_queue(self, *, tenant_id: str, user_id: str, weighted_cost: int = 0) -> None:
        ukey = (tenant_id, user_id)
        with self._lock:
            tv = self._tenant_queued.get(tenant_id, 0) - 1
            if tv <= 0:
                self._tenant_queued.pop(tenant_id, None)
            else:
                self._tenant_queued[tenant_id] = tv
            uv = self._user_queued.get(ukey, 0) - 1
            if uv <= 0:
                self._user_queued.pop(ukey, None)
            else:
                self._user_queued[ukey] = uv
            if weighted_cost > 0:
                tc = self._tenant_queued_cost.get(tenant_id, 0) - weighted_cost
                if tc <= 0:
                    self._tenant_queued_cost.pop(tenant_id, None)
                else:
                    self._tenant_queued_cost[tenant_id] = tc
                uc = self._user_queued_cost.get(ukey, 0) - weighted_cost
                if uc <= 0:
                    self._user_queued_cost.pop(ukey, None)
                else:
                    self._user_queued_cost[ukey] = uc

    def can_start_in_flight(
        self,
        *,
        tenant_id: str,
        user_id: str,
        tenant_max_in_flight: int,
        user_max_in_flight: int,
    ) -> bool:
        ukey = (tenant_id, user_id)
        with self._lock:
            return (
                self._tenant_in_flight.get(tenant_id, 0) < tenant_max_in_flight
                and self._user_in_flight.get(ukey, 0) < user_max_in_flight
            )

    def try_transition_queue_to_in_flight(
        self,
        *,
        tenant_id: str,
        user_id: str,
        weighted_cost: int,
        tenant_max_in_flight: int,
        user_max_in_flight: int,
        tenant_cost_per_minute: int,
        user_cost_per_minute: int,
        now: float,
    ) -> bool:
        ukey = (tenant_id, user_id)
        with self._lock:
            if self._tenant_in_flight.get(tenant_id, 0) >= tenant_max_in_flight:
                return False
            if self._user_in_flight.get(ukey, 0) >= user_max_in_flight:
                return False
            t_cost = self._prune_cost(self._tenant_cost, tenant_id, now)
            u_cost = self._prune_cost(self._user_cost, ukey, now)
            if t_cost + weighted_cost > tenant_cost_per_minute:
                return False
            if u_cost + weighted_cost > user_cost_per_minute:
                return False

            # Decrement queued & queued cost
            tv = self._tenant_queued.get(tenant_id, 0) - 1
            if tv <= 0:
                self._tenant_queued.pop(tenant_id, None)
            else:
                self._tenant_queued[tenant_id] = tv
            uv = self._user_queued.get(ukey, 0) - 1
            if uv <= 0:
                self._user_queued.pop(ukey, None)
            else:
                self._user_queued[ukey] = uv
            tc = self._tenant_queued_cost.get(tenant_id, 0) - weighted_cost
            if tc <= 0:
                self._tenant_queued_cost.pop(tenant_id, None)
            else:
                self._tenant_queued_cost[tenant_id] = tc
            uc = self._user_queued_cost.get(ukey, 0) - weighted_cost
            if uc <= 0:
                self._user_queued_cost.pop(ukey, None)
            else:
                self._user_queued_cost[ukey] = uc

            # Increment in-flight & record cost
            self._tenant_in_flight[tenant_id] = self._tenant_in_flight.get(tenant_id, 0) + 1
            self._user_in_flight[ukey] = self._user_in_flight.get(ukey, 0) + 1
            self._tenant_cost.setdefault(tenant_id, deque()).append((now, weighted_cost))
            self._user_cost.setdefault(ukey, deque()).append((now, weighted_cost))
            return True

    def release_in_flight(self, *, tenant_id: str, user_id: str) -> None:
        ukey = (tenant_id, user_id)
        with self._lock:
            tv = self._tenant_in_flight.get(tenant_id, 0) - 1
            if tv <= 0:
                self._tenant_in_flight.pop(tenant_id, None)
            else:
                self._tenant_in_flight[tenant_id] = tv
            uv = self._user_in_flight.get(ukey, 0) - 1
            if uv <= 0:
                self._user_in_flight.pop(ukey, None)
            else:
                self._user_in_flight[ukey] = uv

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "tenant_queued": dict(self._tenant_queued),
                "user_queued": {f"{t}:{u}": v for (t, u), v in self._user_queued.items()},
                "tenant_in_flight": dict(self._tenant_in_flight),
                "user_in_flight": {f"{t}:{u}": v for (t, u), v in self._user_in_flight.items()},
            }


@dataclass(frozen=True)
class FactorExecutionResult:
    ok: bool
    evaluation: Optional[fr.FactorSeriesEvaluation] = None
    error_code: Optional[str] = None
    cancelled: bool = False
    worker_pid: Optional[int] = None
    queue_wait_ms: float = 0.0
    exec_ms: float = 0.0
    weighted_cost: int = 0
    input_bytes: int = 0


class _QueuedJob:
    __slots__ = (
        "job_id",
        "tenant_id",
        "user_id",
        "payload_raw",
        "payload_bytes",
        "weighted_cost",
        "enqueued_at",
        "queue_deadline_at",
        "total_deadline_at",
        "cancel_token",
        "ready_event",
        "dispatched",
        "aborted_code",
        "aborted_cancelled",
    )

    def __init__(
        self,
        *,
        job_id: int,
        tenant_id: str,
        user_id: str,
        payload_raw: bytes,
        weighted_cost: int,
        enqueued_at: float,
        queue_deadline_at: float,
        total_deadline_at: float,
        cancel_token: Optional[CancellationToken],
    ) -> None:
        self.job_id = job_id
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.payload_raw = payload_raw
        self.payload_bytes = len(payload_raw)
        self.weighted_cost = weighted_cost
        self.enqueued_at = enqueued_at
        self.queue_deadline_at = queue_deadline_at
        self.total_deadline_at = total_deadline_at
        self.cancel_token = cancel_token
        self.ready_event = threading.Event()
        self.dispatched = False
        self.aborted_code: Optional[str] = None
        self.aborted_cancelled = False


class _WorkerProcess:
    __slots__ = ("proc", "pid", "tasks_completed", "alive")

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.proc = proc
        self.pid = proc.pid
        self.tasks_completed = 0
        self.alive = True


def _write_frame(stream: Any, payload: bytes) -> None:
    stream.write(_FRAME_HEADER.pack(len(payload)))
    stream.write(payload)
    stream.flush()


def _read_exact_fd(
    fd: int,
    n: int,
    *,
    deadline: float,
    cancel_token: Optional[CancellationToken],
    clock: Callable[[], float],
) -> Tuple[Optional[bytes], Optional[str]]:
    """Read exactly ``n`` bytes from ``fd`` respecting deadline and cancellation."""
    buf = bytearray()
    sel = selectors.DefaultSelector()
    try:
        sel.register(fd, selectors.EVENT_READ)
        while len(buf) < n:
            if cancel_token is not None and cancel_token.cancelled:
                return None, "CANCELLED"
            rem = deadline - clock()
            if rem <= 0:
                return None, "DEADLINE"
            events = sel.select(timeout=min(rem, 0.01))
            if not events:
                continue
            chunk = os.read(fd, n - len(buf))
            if not chunk:
                return None, "EOF"
            buf.extend(chunk)
        return bytes(buf), None
    finally:
        try:
            sel.unregister(fd)
        except Exception:
            pass
        sel.close()


def _terminate_and_reap(proc: subprocess.Popen[bytes], grace_seconds: float) -> None:
    """Forcefully terminate a child process and wait for OS reap (zero zombies)."""
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
    if proc.poll() is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        except Exception:
            pass
        try:
            proc.wait(timeout=max(grace_seconds, 0.005))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except Exception:
                pass
            proc.wait()
    else:
        proc.wait()


def _shutdown_worker_registry(workers_set: "set[_WorkerProcess]", lock: threading.Lock, grace: float) -> None:
    with lock:
        workers = list(workers_set)
        workers_set.clear()
    for w in workers:
        w.alive = False
        _terminate_and_reap(w.proc, grace)


def _apply_worker_rlimits(memory_limit_bytes: int, cpu_limit_seconds: float) -> None:
    """Apply OS memory and CPU limits inside the child process before evaluation."""
    if memory_limit_bytes > 0:
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            target = memory_limit_bytes
            if hard != resource.RLIM_INFINITY:
                target = min(target, hard)
            # Never lower below current address space so Python runtime can operate cleanly.
            if soft == resource.RLIM_INFINITY or target < soft:
                resource.setrlimit(resource.RLIMIT_AS, (target, hard))
        except (ValueError, OSError):
            pass
    if cpu_limit_seconds > 0:
        # Per-process RLIMIT_CPU caps cumulative CPU time across tasks in a worker;
        # set a generous multiple here while per-request wall deadlines enforce single-task limits.
        pass


def _serialize_input_lags(
    input_lags: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Dict[str, Any]]]:
    if input_lags is None:
        return None
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in input_lags.items():
        if isinstance(v, fr.InputPITPolicy):
            out[str(k)] = {
                "lag_value": v.lag_value,
                "lag_unit": v.lag_unit,
                "dataset": v.dataset,
                "field": v.field,
                "projection": v.projection,
                "cross_session": v.cross_session,
            }
        elif isinstance(v, fr.FeatureDefinition):
            out[str(k)] = {
                "lag_value": int(v.min_availability_lag or 0),
                "lag_unit": v.availability_lag_unit,
                "dataset": v.dataset,
                "field": v.field,
                "projection": "exact_bar",
                "cross_session": v.cross_session if v.availability_lag_unit == "minutes" else True,
            }
        elif isinstance(v, Mapping):
            out[str(k)] = dict(v)
        else:
            out[str(k)] = v  # let canonical validator reject unsupported policy shapes
    return out


class BoundedFactorExecutor:
    """Bounded subprocess pool + fair admission queue for canonical Factor evaluation."""

    def __init__(
        self,
        profile: Optional[FactorExecutionProfile] = None,
        *,
        fairness: Optional[FairnessCoordinator] = None,
        clock: Callable[[], float] = time.monotonic,
        worker_command: Optional[Sequence[str]] = None,
    ) -> None:
        self._profile = profile or FactorExecutionProfile()
        self._fairness: FairnessCoordinator = fairness or InMemoryFairnessCoordinator()
        self._clock = clock
        self._worker_command = list(worker_command) if worker_command is not None else [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
        ]

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._closed = False
        self._next_job_id = 1
        self._queue: deque[_QueuedJob] = deque()
        self._queued_bytes = 0
        self._in_flight = 0
        self._rr_cursor = 0

        self._idle_workers: deque[_WorkerProcess] = deque()
        self._all_workers: set[_WorkerProcess] = set()
        self._restart_timestamps: deque[float] = deque()

        # Bounded provider threadpool (prevents hung providers from leaking threads)
        self._provider_pool_size = max(2, self._profile.max_workers * 2)
        self._provider_pool = ThreadPoolExecutor(
            max_workers=self._provider_pool_size,
            thread_name_prefix="factor-provider",
        )
        self._provider_in_flight = 0

        # Observable in-memory metrics (zero persistent writers)
        self._completed_count = 0
        self._rejected_budget_count = 0
        self._rejected_busy_count = 0
        self._deadline_exceeded_count = 0
        self._cancelled_count = 0
        self._terminated_worker_count = 0
        self._reaped_worker_count = 0
        self._restarted_worker_count = 0
        self._reaped_pids: deque[int] = deque(maxlen=128)

        # Ensure child processes are always reaped on GC or process exit.
        self._finalizer = weakref.finalize(
            self,
            _shutdown_worker_registry,
            self._all_workers,
            self._lock,
            self._profile.terminate_grace_seconds,
        )
        atexit.register(self._finalizer)

    @property
    def profile(self) -> FactorExecutionProfile:
        return self._profile

    def run_provider_call(
        self,
        fn: Callable[[], Any],
        *,
        deadline_seconds: Optional[float] = None,
        cancel_token: Optional[CancellationToken] = None,
    ) -> Tuple[str, Any]:
        """Execute a bounded provider I/O call under ``provider_deadline_seconds``.

        Returns ``("ok", value)``, ``("permission_error", exc)``, ``("deadline", None)``,
        ``("busy", None)``, ``("cancelled", None)``, or ``("error", exc)``.
        """
        if cancel_token is not None and cancel_token.cancelled:
            return "cancelled", None
        timeout = (
            self._profile.provider_deadline_seconds
            if deadline_seconds is None
            else min(deadline_seconds, self._profile.provider_deadline_seconds)
        )
        if timeout <= 0:
            return "deadline", None
        with self._lock:
            if self._closed:
                return "busy", None
            if self._provider_in_flight >= self._provider_pool_size:
                self._rejected_busy_count += 1
                return "busy", None
            self._provider_in_flight += 1

        done = threading.Event()
        box: Dict[str, Any] = {}

        def _runner() -> None:
            try:
                box["value"] = fn()
                box["status"] = "ok"
            except PermissionError as exc:
                box["exc"] = exc
                box["status"] = "permission_error"
            except Exception as exc:
                box["exc"] = exc
                box["status"] = "error"
            finally:
                with self._lock:
                    self._provider_in_flight -= 1
                done.set()

        try:
            self._provider_pool.submit(_runner)
        except RuntimeError:
            with self._lock:
                self._provider_in_flight -= 1
            return "busy", None

        # The bounded wait below checks cancellation every 10 ms. Do not
        # retain this provider's Event on a reusable caller token.
        end_at = self._clock() + timeout
        while True:
            if cancel_token is not None and cancel_token.cancelled:
                return "cancelled", None
            if done.is_set() and "status" in box:
                st = box["status"]
                return st, box.get("value") if st == "ok" else box.get("exc")
            rem = end_at - self._clock()
            if rem <= 0:
                with self._lock:
                    self._deadline_exceeded_count += 1
                return "deadline", None
            done.wait(timeout=min(rem, 0.01))

    def execute(
        self,
        *,
        tenant_id: str,
        user_id: str,
        expression: Mapping[str, Any],
        inputs: Mapping[str, Sequence[Any]],
        parameters: Mapping[str, Any],
        timestamps: Sequence[str],
        input_timestamps: Optional[Mapping[str, Sequence[str]]] = None,
        evaluator_semantics_version: str = fr.EVALUATOR_SEMANTICS_V2,
        available_at: Any = None,
        input_lags: Optional[Mapping[str, Any]] = None,
        cutoff: Optional[str] = None,
        pit_policy_version: Optional[str] = None,
        calendar_id: Optional[str] = None,
        calendar_version: Optional[str] = None,
        require_pit_metadata: bool = True,
        cancel_token: Optional[CancellationToken] = None,
        remaining_total_deadline_seconds: Optional[float] = None,
    ) -> FactorExecutionResult:
        """Validate budgets, enforce aggregate fairness + queue bounds, and evaluate in a subprocess."""
        p = self._profile
        start_mono = self._clock()

        if cancel_token is not None and cancel_token.cancelled:
            with self._lock:
                self._cancelled_count += 1
            return FactorExecutionResult(ok=False, error_code="COMPUTE_CANCELLED", cancelled=True)

        n_bars = len(timestamps)
        if n_bars > p.max_total_bars:
            with self._lock:
                self._rejected_budget_count += 1
            return FactorExecutionResult(ok=False, error_code="WINDOW_TOO_LARGE")

        try:
            cost_report = inspect_ast_and_cost(expression, parameters, n_bars)
        except fr.FactorRuleValidationError as exc:
            return FactorExecutionResult(ok=False, error_code=exc.code or "INVALID_RULE")

        if cost_report.ast_depth > p.max_ast_depth:
            with self._lock:
                self._rejected_budget_count += 1
            return FactorExecutionResult(ok=False, error_code="INVALID_RULE")

        if (
            cost_report.ast_bytes > p.max_ast_bytes
            or cost_report.ast_nodes > p.max_ast_nodes
            or cost_report.feature_count > p.max_features
            or cost_report.weighted_cost > p.max_weighted_cost
        ):
            with self._lock:
                self._rejected_budget_count += 1
            return FactorExecutionResult(
                ok=False,
                error_code="COMPUTE_BUDGET_EXCEEDED",
                weighted_cost=cost_report.weighted_cost,
            )

        # Serialize canonical JSON payload once and enforce max_input_bytes BEFORE enqueueing.
        payload_obj = {
            "expression": expression,
            "inputs": inputs,
            "parameters": dict(parameters or {}),
            "timestamps": list(timestamps),
            "input_timestamps": (
                {str(k): list(v) for k, v in input_timestamps.items()}
                if input_timestamps is not None else None
            ),
            "evaluator_semantics_version": evaluator_semantics_version,
            "available_at": available_at,
            "input_lags": _serialize_input_lags(input_lags),
            "cutoff": cutoff,
            "pit_policy_version": pit_policy_version,
            "calendar_id": calendar_id,
            "calendar_version": calendar_version,
            "require_pit_metadata": bool(require_pit_metadata),
        }
        try:
            payload_raw = json.dumps(
                payload_obj, separators=(",", ":"), allow_nan=True
            ).encode("utf-8")
        except (TypeError, ValueError):
            return FactorExecutionResult(ok=False, error_code="INVALID_REQUEST")

        payload_bytes = len(payload_raw)
        if payload_bytes > p.max_input_bytes:
            with self._lock:
                self._rejected_budget_count += 1
            return FactorExecutionResult(
                ok=False,
                error_code="COMPUTE_BUDGET_EXCEEDED",
                weighted_cost=cost_report.weighted_cost,
                input_bytes=payload_bytes,
            )

        total_budget = (
            p.total_deadline_seconds
            if remaining_total_deadline_seconds is None
            else min(remaining_total_deadline_seconds, p.total_deadline_seconds)
        )
        if total_budget <= 0:
            with self._lock:
                self._deadline_exceeded_count += 1
            return FactorExecutionResult(
                ok=False,
                error_code="COMPUTE_DEADLINE_EXCEEDED",
                weighted_cost=cost_report.weighted_cost,
                input_bytes=payload_bytes,
            )

        total_deadline_at = start_mono + total_budget
        queue_deadline_at = min(start_mono + p.queue_deadline_seconds, total_deadline_at)

        # Atomic admission to bounded queue + aggregate fairness coordinator.
        with self._cond:
            if self._closed:
                self._rejected_busy_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_BUSY",
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )
            self._prune_queue_locked(self._clock())

            if (
                len(self._queue) >= p.max_queue_size
                or self._queued_bytes + payload_bytes > p.max_queue_bytes
            ):
                self._rejected_busy_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_BUSY",
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            acquired = self._fairness.try_acquire_queue(
                tenant_id=tenant_id,
                user_id=user_id,
                weighted_cost=cost_report.weighted_cost,
                tenant_max_queued=p.local_tenant_max_queued,
                user_max_queued=p.local_user_max_queued,
                tenant_cost_per_minute=p.local_tenant_cost_per_minute,
                user_cost_per_minute=p.local_user_cost_per_minute,
                now=start_mono,
            )
            if not acquired:
                self._rejected_busy_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_BUSY",
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            job = _QueuedJob(
                job_id=self._next_job_id,
                tenant_id=tenant_id,
                user_id=user_id,
                payload_raw=payload_raw,
                weighted_cost=cost_report.weighted_cost,
                enqueued_at=start_mono,
                queue_deadline_at=queue_deadline_at,
                total_deadline_at=total_deadline_at,
                cancel_token=cancel_token,
            )
            self._next_job_id += 1
            self._queue.append(job)
            self._queued_bytes += payload_bytes

            # Dispatch prunes cancelled jobs under the admission lock. A
            # queued waiter rechecks within 20 ms, so no token callback needs
            # to acquire this lock (including on the event-loop thread).
            self._try_dispatch_locked(self._clock())

            # Wait until dispatched, cancelled, expired, or executor closed.
            while not job.dispatched and job.aborted_code is None:
                now = self._clock()
                if cancel_token is not None and cancel_token.cancelled:
                    self._remove_queued_job_locked(job, code="COMPUTE_CANCELLED", cancelled=True)
                    break
                if self._closed:
                    self._remove_queued_job_locked(job, code="COMPUTE_BUSY", cancelled=False)
                    break
                rem_q = job.queue_deadline_at - now
                if rem_q <= 0:
                    self._remove_queued_job_locked(
                        job, code="COMPUTE_DEADLINE_EXCEEDED", cancelled=False
                    )
                    break
                self._try_dispatch_locked(now)
                if job.dispatched or job.aborted_code is not None:
                    break
                self._cond.wait(timeout=min(rem_q, 0.02))

            if not job.dispatched:
                if job.aborted_cancelled:
                    self._cancelled_count += 1
                elif job.aborted_code == "COMPUTE_DEADLINE_EXCEEDED":
                    self._deadline_exceeded_count += 1
                elif job.aborted_code == "COMPUTE_BUSY":
                    self._rejected_busy_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code=job.aborted_code or "COMPUTE_BUSY",
                    cancelled=job.aborted_cancelled,
                    queue_wait_ms=(self._clock() - start_mono) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

        # Job is now in-flight (admission tokens held until worker exits or returns cleanly).
        dispatched_at = self._clock()
        queue_wait_ms = (dispatched_at - start_mono) * 1000.0
        worker: Optional[_WorkerProcess] = None
        must_kill_worker = False
        try:
            if cancel_token is not None and cancel_token.cancelled:
                with self._lock:
                    self._cancelled_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_CANCELLED",
                    cancelled=True,
                    queue_wait_ms=queue_wait_ms,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            worker, spawn_err = self._acquire_or_spawn_worker(
                deadline=total_deadline_at,
                cancel_token=cancel_token,
            )
            if worker is None:
                return FactorExecutionResult(
                    ok=False,
                    error_code=spawn_err or "COMPUTE_BUSY",
                    cancelled=(spawn_err == "COMPUTE_CANCELLED"),
                    queue_wait_ms=queue_wait_ms,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            exec_start = self._clock()
            exec_deadline = min(exec_start + p.execution_deadline_seconds, total_deadline_at)
            if exec_deadline <= exec_start:
                with self._lock:
                    self._deadline_exceeded_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_DEADLINE_EXCEEDED",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            assert worker.proc.stdin is not None and worker.proc.stdout is not None
            try:
                _write_frame(worker.proc.stdin, payload_raw)
            except (BrokenPipeError, OSError):
                must_kill_worker = True
                return FactorExecutionResult(
                    ok=False,
                    error_code="SOURCE_UNAVAILABLE",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            stdout_fd = worker.proc.stdout.fileno()
            hdr, err = _read_exact_fd(
                stdout_fd,
                _FRAME_HEADER.size,
                deadline=exec_deadline,
                cancel_token=cancel_token,
                clock=self._clock,
            )
            if err == "CANCELLED":
                must_kill_worker = True
                with self._lock:
                    self._cancelled_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_CANCELLED",
                    cancelled=True,
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )
            if err == "DEADLINE":
                must_kill_worker = True
                with self._lock:
                    self._deadline_exceeded_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_DEADLINE_EXCEEDED",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )
            if err is not None or hdr is None:
                must_kill_worker = True
                return FactorExecutionResult(
                    ok=False,
                    error_code="SOURCE_UNAVAILABLE",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            (resp_len,) = _FRAME_HEADER.unpack(hdr)
            if resp_len > p.max_output_bytes:
                must_kill_worker = True
                with self._lock:
                    self._rejected_budget_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_BUDGET_EXCEEDED",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            body, err = _read_exact_fd(
                stdout_fd,
                resp_len,
                deadline=exec_deadline,
                cancel_token=cancel_token,
                clock=self._clock,
            )
            if err == "CANCELLED":
                must_kill_worker = True
                with self._lock:
                    self._cancelled_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_CANCELLED",
                    cancelled=True,
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )
            if err == "DEADLINE":
                must_kill_worker = True
                with self._lock:
                    self._deadline_exceeded_count += 1
                return FactorExecutionResult(
                    ok=False,
                    error_code="COMPUTE_DEADLINE_EXCEEDED",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )
            if err is not None or body is None:
                must_kill_worker = True
                return FactorExecutionResult(
                    ok=False,
                    error_code="SOURCE_UNAVAILABLE",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            try:
                reply = json.loads(body.decode("utf-8"))
            except Exception:
                must_kill_worker = True
                return FactorExecutionResult(
                    ok=False,
                    error_code="SOURCE_UNAVAILABLE",
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=(self._clock() - dispatched_at) * 1000.0,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            worker.tasks_completed += 1
            exec_ms = (self._clock() - dispatched_at) * 1000.0

            if reply.get("ok"):
                pts = tuple(
                    fr.FactorSeriesPoint(
                        timestamp=pt["timestamp"],
                        value=pt["value"],
                        validity_reason=pt["validity_reason"],
                    )
                    for pt in reply["points"]
                )
                evaluation = fr.FactorSeriesEvaluation(
                    evaluator_semantics_version=reply["evaluator_semantics_version"],
                    points=pts,
                    warmup_count=int(reply["warmup_count"]),
                    pit_policy_version=reply.get("pit_policy_version"),
                    calendar_id=reply.get("calendar_id"),
                    calendar_version=reply.get("calendar_version"),
                )
                with self._lock:
                    self._completed_count += 1
                return FactorExecutionResult(
                    ok=True,
                    evaluation=evaluation,
                    worker_pid=worker.pid,
                    queue_wait_ms=queue_wait_ms,
                    exec_ms=exec_ms,
                    weighted_cost=cost_report.weighted_cost,
                    input_bytes=payload_bytes,
                )

            err_code = str(reply.get("error_code") or "INVALID_RULE")
            return FactorExecutionResult(
                ok=False,
                error_code=err_code,
                worker_pid=worker.pid,
                queue_wait_ms=queue_wait_ms,
                exec_ms=exec_ms,
                weighted_cost=cost_report.weighted_cost,
                input_bytes=payload_bytes,
            )
        finally:
            # CRITICAL (SD §5.3): Terminate & reap any aborted/crashed/recycled worker
            # BEFORE releasing admission tokens so capacity is never freed while an
            # abandoned subprocess continues burning CPU/memory.
            if worker is not None:
                recycle = (
                    must_kill_worker
                    or worker.proc.poll() is not None
                    or worker.tasks_completed >= p.worker_max_tasks_before_recycle
                )
                if recycle:
                    worker.alive = False
                    _terminate_and_reap(worker.proc, p.terminate_grace_seconds)
                    with self._lock:
                        self._all_workers.discard(worker)
                        if must_kill_worker:
                            self._terminated_worker_count += 1
                        self._reaped_worker_count += 1
                        self._reaped_pids.append(worker.pid)
                else:
                    with self._lock:
                        if self._closed:
                            worker.alive = False
                            self._all_workers.discard(worker)
                            _terminate_and_reap(worker.proc, p.terminate_grace_seconds)
                        else:
                            self._idle_workers.append(worker)

            # Release admission tokens ONLY AFTER worker has exited or cleanly returned idle.
            self._fairness.release_in_flight(tenant_id=tenant_id, user_id=user_id)
            with self._cond:
                self._in_flight -= 1
                self._try_dispatch_locked(self._clock())
                self._cond.notify_all()

    async def execute_async(
        self,
        *,
        cancel_token: Optional[CancellationToken] = None,
        **kwargs: Any,
    ) -> FactorExecutionResult:
        """Run ``execute()`` off the asyncio event loop and propagate asyncio cancellation."""
        token = cancel_token or CancellationToken()
        return await await_cancellable(
            asyncio.to_thread(self.execute, cancel_token=token, **kwargs),
            token,
            profile=self.profile,
        )

    def _remove_queued_job_locked(self, job: _QueuedJob, *, code: str, cancelled: bool) -> None:
        try:
            self._queue.remove(job)
        except ValueError:
            return
        self._queued_bytes = max(0, self._queued_bytes - job.payload_bytes)
        job.aborted_code = code
        job.aborted_cancelled = cancelled
        self._fairness.release_queue(
            tenant_id=job.tenant_id, user_id=job.user_id, weighted_cost=job.weighted_cost
        )
        job.ready_event.set()
        self._cond.notify_all()

    def _prune_queue_locked(self, now: float) -> None:
        to_abort: List[Tuple[_QueuedJob, str, bool]] = []
        for job in self._queue:
            if job.cancel_token is not None and job.cancel_token.cancelled:
                to_abort.append((job, "COMPUTE_CANCELLED", True))
            elif now >= job.queue_deadline_at:
                to_abort.append((job, "COMPUTE_DEADLINE_EXCEEDED", False))
        for job, code, cancelled in to_abort:
            self._remove_queued_job_locked(job, code=code, cancelled=cancelled)

    def _try_dispatch_locked(self, now: float) -> None:
        """Dispatch eligible queued jobs fairly across tenants (round-robin tenant fairness)."""
        self._prune_queue_locked(now)
        p = self._profile
        while self._in_flight < p.max_workers and self._queue:
            n = len(self._queue)
            chosen_idx: Optional[int] = None
            # Round-robin across queued jobs so one tenant with queued work never starves others.
            start = self._rr_cursor % n
            for step in range(n):
                idx = (start + step) % n
                cand = self._queue[idx]
                if not self._fairness.can_start_in_flight(
                    tenant_id=cand.tenant_id,
                    user_id=cand.user_id,
                    tenant_max_in_flight=p.local_tenant_max_in_flight,
                    user_max_in_flight=p.local_user_max_in_flight,
                ):
                    continue
                if self._fairness.try_transition_queue_to_in_flight(
                    tenant_id=cand.tenant_id,
                    user_id=cand.user_id,
                    weighted_cost=cand.weighted_cost,
                    tenant_max_in_flight=p.local_tenant_max_in_flight,
                    user_max_in_flight=p.local_user_max_in_flight,
                    tenant_cost_per_minute=p.local_tenant_cost_per_minute,
                    user_cost_per_minute=p.local_user_cost_per_minute,
                    now=now,
                ):
                    chosen_idx = idx
                    break
            if chosen_idx is None:
                break
            job = self._queue[chosen_idx]
            del self._queue[chosen_idx]
            self._queued_bytes = max(0, self._queued_bytes - job.payload_bytes)
            self._in_flight += 1
            self._rr_cursor = chosen_idx + 1
            job.dispatched = True
            job.ready_event.set()
            self._cond.notify_all()

    def _acquire_or_spawn_worker(
        self,
        *,
        deadline: float,
        cancel_token: Optional[CancellationToken] = None,
    ) -> Tuple[Optional[_WorkerProcess], Optional[str]]:
        p = self._profile
        with self._lock:
            while self._idle_workers:
                w = self._idle_workers.popleft()
                if w.alive and w.proc.poll() is None:
                    return w, None
                self._all_workers.discard(w)
                _terminate_and_reap(w.proc, p.terminate_grace_seconds)
                self._reaped_worker_count += 1
                self._reaped_pids.append(w.pid)

            now = self._clock()
            while self._restart_timestamps and now - self._restart_timestamps[0] >= 60.0:
                self._restart_timestamps.popleft()
            if len(self._restart_timestamps) >= p.max_restarts_per_minute:
                self._rejected_busy_count += 1
                return None, "COMPUTE_BUSY"
            self._restart_timestamps.append(now)
            self._restarted_worker_count += 1

        env = os.environ.copy()
        env["PANTHEON_FACTOR_WORKER_MEM_BYTES"] = str(p.worker_memory_limit_bytes)
        env["PANTHEON_FACTOR_WORKER_CPU_SECS"] = str(p.worker_cpu_limit_seconds)
        try:
            proc = subprocess.Popen(
                self._worker_command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                close_fds=True,
            )
        except OSError:
            return None, "SOURCE_UNAVAILABLE"

        assert proc.stdout is not None
        banner, err = _read_exact_fd(
            proc.stdout.fileno(),
            len(_READY_BANNER),
            deadline=deadline,
            cancel_token=cancel_token,
            clock=self._clock,
        )
        if err is not None or banner != _READY_BANNER:
            _terminate_and_reap(proc, p.terminate_grace_seconds)
            with self._lock:
                self._reaped_worker_count += 1
                self._reaped_pids.append(proc.pid)
                if err == "CANCELLED":
                    self._cancelled_count += 1
                elif err == "DEADLINE":
                    self._deadline_exceeded_count += 1
            if err == "CANCELLED":
                return None, "COMPUTE_CANCELLED"
            if err == "DEADLINE":
                return None, "COMPUTE_DEADLINE_EXCEEDED"
            return None, "SOURCE_UNAVAILABLE"

        w = _WorkerProcess(proc)
        with self._lock:
            if self._closed:
                _terminate_and_reap(proc, p.terminate_grace_seconds)
                self._reaped_worker_count += 1
                self._reaped_pids.append(proc.pid)
                return None, "COMPUTE_BUSY"
            self._all_workers.add(w)
        return w, None

    def shutdown(self) -> None:
        """Abort queued requests, terminate and reap all child workers, and stop provider pool."""
        with self._cond:
            self._closed = True
            for job in list(self._queue):
                self._remove_queued_job_locked(job, code="COMPUTE_BUSY", cancelled=False)
            self._idle_workers.clear()
            workers = list(self._all_workers)
            self._all_workers.clear()
            self._cond.notify_all()
        for w in workers:
            w.alive = False
            _terminate_and_reap(w.proc, self._profile.terminate_grace_seconds)
            with self._lock:
                self._reaped_worker_count += 1
                self._reaped_pids.append(w.pid)
        self._provider_pool.shutdown(wait=False, cancel_futures=True)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            live_pids = sorted(w.pid for w in self._all_workers if w.proc.poll() is None)
            return {
                "profile_version": self._profile.profile_version,
                "max_workers": self._profile.max_workers,
                "live_worker_count": len(live_pids),
                "live_worker_pids": live_pids,
                "idle_worker_count": len(self._idle_workers),
                "queued_count": len(self._queue),
                "queued_bytes": self._queued_bytes,
                "in_flight_count": self._in_flight,
                "completed_count": self._completed_count,
                "rejected_budget_count": self._rejected_budget_count,
                "rejected_busy_count": self._rejected_busy_count,
                "deadline_exceeded_count": self._deadline_exceeded_count,
                "cancelled_count": self._cancelled_count,
                "terminated_worker_count": self._terminated_worker_count,
                "reaped_worker_count": self._reaped_worker_count,
                "restarted_worker_count": self._restarted_worker_count,
                "reaped_pids": list(self._reaped_pids),
                "fairness": self._fairness.snapshot(),
            }


def _worker_read_exact(stream: Any, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _worker_main() -> None:
    """Subprocess entrypoint: reads length-prefixed JSON requests, evaluates canonical
    ``factor_rule.evaluate_factor_series_detailed``, writes length-prefixed JSON replies."""
    # Ensure immediate clean exit on SIGTERM from parent deadline/cancellation enforcement.
    signal.signal(signal.SIGTERM, lambda _sig, _frame: os._exit(143))

    mem_bytes = int(os.environ.get("PANTHEON_FACTOR_WORKER_MEM_BYTES", "0") or "0")
    cpu_secs = float(os.environ.get("PANTHEON_FACTOR_WORKER_CPU_SECS", "0") or "0")
    _apply_worker_rlimits(mem_bytes, cpu_secs)

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    stdout.write(_READY_BANNER)
    stdout.flush()

    while True:
        hdr = _worker_read_exact(stdin, _FRAME_HEADER.size)
        if hdr is None:
            break
        (length,) = _FRAME_HEADER.unpack(hdr)
        raw = _worker_read_exact(stdin, length)
        if raw is None:
            break

        try:
            req = json.loads(raw.decode("utf-8"))
            res = fr.evaluate_factor_series_detailed(
                req["expression"],
                req["inputs"],
                req["parameters"],
                req["timestamps"],
                req.get("input_timestamps"),
                evaluator_semantics_version=req["evaluator_semantics_version"],
                available_at=req.get("available_at"),
                input_lags=req.get("input_lags"),
                cutoff=req.get("cutoff"),
                pit_policy_version=req.get("pit_policy_version"),
                calendar_id=req.get("calendar_id"),
                calendar_version=req.get("calendar_version"),
                require_pit_metadata=bool(req.get("require_pit_metadata", True)),
            )
            reply = {
                "ok": True,
                "evaluator_semantics_version": res.evaluator_semantics_version,
                "points": res.to_point_dicts(),
                "warmup_count": res.warmup_count,
                "pit_policy_version": res.pit_policy_version,
                "calendar_id": res.calendar_id,
                "calendar_version": res.calendar_version,
            }
        except fr.FactorRuleValidationError as exc:
            reply = {
                "ok": False,
                "error_code": exc.code or "INVALID_RULE",
            }
        except MemoryError:
            reply = {
                "ok": False,
                "error_code": "COMPUTE_BUDGET_EXCEEDED",
            }
        except Exception:
            reply = {
                "ok": False,
                "error_code": "SOURCE_UNAVAILABLE",
            }

        encoded = json.dumps(reply, separators=(",", ":"), allow_nan=False).encode("utf-8")
        _write_frame(stdout, encoded)


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _worker_main()
