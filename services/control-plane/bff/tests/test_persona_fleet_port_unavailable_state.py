"""A failed persona directory read must not look like an empty directory."""
import time

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.ports.persona_capital_runtime import (
    PersonaCapitalRuntimeDomainPort,
    PersonaFleetPort,
)


class Store:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def list_personas(self):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def port_for(kind, result):
    owner = Store(result)
    if kind == "store":
        return PersonaFleetPort(store=owner), owner
    return PersonaFleetPort(records_provider=owner.list_personas), owner


@pytest.fixture
def request_cache():
    token = reads.request_read_cache.set(reads._RequestReadCache())
    yield
    reads.request_read_cache.reset(token)


@pytest.mark.parametrize("kind", ["store", "service"])
@pytest.mark.parametrize("error", [TimeoutError("owner timed out"), RuntimeError("owner 503")])
def test_failed_read_is_unavailable_and_list_stays_compatible(kind, error):
    port, _ = port_for(kind, error)

    read = port.read_personas()

    assert not read.available
    assert read.source == "unavailable"
    assert read.error is error
    assert read.personas == []
    assert port.list_personas() == []


def test_exhausted_read_budget_is_unavailable(request_cache):
    port, owner = port_for("store", [{"persona_id": "p1"}])
    token = reads.management_read_deadline.set(time.monotonic() - 1)
    try:
        with reads.capture_narrow_port_unavailable() as sink:
            read = port.read_personas()
    finally:
        reads.management_read_deadline.reset(token)

    assert not read.available
    assert isinstance(read.error, TimeoutError)
    assert read.personas == []
    assert owner.calls == 0
    assert [key for key, _ in sink] == ["pcr_personas"]


@pytest.mark.parametrize("kind", ["store", "service"])
def test_empty_directory_is_available(kind):
    port, _ = port_for(kind, [])

    read = port.read_personas()

    assert read.available
    assert read.source == kind
    assert read.error is None
    assert read.personas == []


@pytest.mark.parametrize(
    "port",
    [
        PersonaFleetPort(),
        port_for("store", RuntimeError("persona owner is not configured"))[0],
    ],
)
def test_unwired_source_is_missing(port):
    read = port.read_personas()

    assert not read.available
    assert read.source == "missing"
    assert read.error is None


def test_read_applies_the_same_filters_as_list(request_cache):
    port, owner = port_for("store", [
        {"persona_id": "p1", "lifecycle_state": "paper"},
        {"persona_id": "p2", "lifecycle_state": "draft"},
        {"lifecycle_state": "paper"},
    ])

    read = port.read_personas(operational_only=True)

    assert read.available
    assert read.personas == port.list_personas(operational_only=True)
    assert [p["persona_id"] for p in read.personas] == ["p1"]
    assert owner.calls == 1


def test_cached_failure_stays_unavailable_within_a_request(request_cache):
    port, owner = port_for("store", TimeoutError("owner timed out"))

    assert port.list_personas() == []
    read = port.read_personas()

    assert not read.available
    assert owner.calls == 1


def test_domain_port_exposes_the_typed_read():
    port, _ = port_for("store", TimeoutError("owner timed out"))

    read = PersonaCapitalRuntimeDomainPort(persona_port=port).read_personas()

    assert not read.available
