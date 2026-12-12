"""BFF-PERSONA-FLEET-CURRENT-LATENCY-20261106: fleet owner reads overlap.

The slim Fleet list used to read league-with-market-defaults and the capital
pools on the request thread after the directory read. Those are independent
owner reads, so a slow owner added its full latency serially. These tests delay
each owner and prove the reads overlap, are issued once per request, stay after
the Paper rank snapshot, and surface owner failures truthfully.
"""
from __future__ import annotations

import threading
import time
from typing import Any, List

import pytest

from services.control_plane.bff.personas import service as persona_service_module
from services.control_plane.bff.tests import test_persona_archived_lifecycle as lifecycle


def _record_calls(
    ports: Any,
    name: str,
    log: List[str],
    *,
    defaults_barrier: threading.Barrier | None = None,
    barrier_passed: List[bool] | None = None,
) -> None:
    original = getattr(ports, name)

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        is_defaults = bool(kwargs.get("include_market_persona_defaults"))
        log.append(f"{name}:{is_defaults}")
        if is_defaults and defaults_barrier is not None:
            if defaults_barrier.wait() == 0 and barrier_passed is not None:
                barrier_passed.append(True)
        return original(*args, **kwargs)

    setattr(ports, name, _wrapped)


def test_delayed_defaults_league_and_pools_overlap_instead_of_serializing() -> None:
    ports = lifecycle._archived_ports()
    log: List[str] = []
    # records -> league -> (directory | defaults league | pools):
    # All three post-rank include_market_persona_defaults=True reads must reach
    # the 3-party barrier concurrently; serializing any of them breaks the barrier.
    overlap_barrier = threading.Barrier(3, timeout=5.0)
    barrier_passed: List[bool] = []
    _record_calls(ports, "list_persona_league", log, defaults_barrier=overlap_barrier, barrier_passed=barrier_passed)
    _record_calls(ports, "list_capital_pools", log, defaults_barrier=overlap_barrier, barrier_passed=barrier_passed)
    _record_calls(ports, "list_personas", log, defaults_barrier=overlap_barrier, barrier_passed=barrier_passed)

    items = lifecycle._run_with_persona_service(ports, lifecycle._fleet_items)

    assert items
    assert barrier_passed == [True]
    assert log.count("list_persona_league:True") == 1
    assert log.count("list_capital_pools:True") == 1
    assert log.count("list_personas:True") == 1


def test_defaults_reads_are_issued_once_per_request_and_after_rank_snapshot() -> None:
    ports = lifecycle._archived_ports()
    log: List[str] = []
    _record_calls(ports, "list_persona_league", log)
    _record_calls(ports, "list_capital_pools", log)

    rows = lifecycle._run_with_persona_service(ports, lifecycle._fleet_items)

    assert rows
    assert log.index("list_persona_league:False") < log.index("list_persona_league:True")
    assert log.count("list_persona_league:False") == 1
    assert log.count("list_persona_league:True") == 1
    assert log.count("list_capital_pools:True") == 1


def test_owner_failure_in_overlapped_read_is_not_masked() -> None:
    ports = lifecycle._archived_ports()

    def _boom(**_kwargs: Any) -> Any:
        raise RuntimeError("capital pools owner unavailable")

    ports.list_capital_pools = _boom

    with pytest.raises(RuntimeError, match="capital pools owner unavailable"):
        lifecycle._run_with_persona_service(ports, lifecycle._fleet_items)


def test_overlapped_reads_run_in_caller_request_context() -> None:
    ports = lifecycle._archived_ports()
    threads: List[str] = []
    original = ports.list_capital_pools

    def _record(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread().name)
        return original(*args, **kwargs)

    ports.list_capital_pools = _record
    items = lifecycle._run_with_persona_service(ports, lifecycle._fleet_items)

    assert items
    assert threads == [t for t in threads if t != threading.main_thread().name]
    assert len(threads) == 1
