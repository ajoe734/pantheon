"""Shared Research integration fixtures."""

import pytest


def pin_template_search_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pair the stand-in limit with a cold process independent of xdist file order."""
    from services.research import template_demand_search as search

    rss = 128 * 1024**2
    monkeypatch.setenv("RESEARCH_TEMPLATE_SEARCH_MEMORY_LIMIT_BYTES", str(2 * 1024**3))
    monkeypatch.setattr(search, "_SEARCH_MEMORY", search._SearchMemory())
    monkeypatch.setattr(search, "process_rss_bytes", lambda statm_path=search.PROC_STATM_PATH: rss)
    monkeypatch.setattr(search, "_peak_bytes", lambda: rss)


@pytest.fixture
def template_search_memory(monkeypatch):
    pin_template_search_memory(monkeypatch)


@pytest.fixture(autouse=True)
def pin_isolated_search_readings(request):
    # Both setup_search suites opt in via isolated_search_memory. The statm
    # guard test needs the real reader for its files and its live RSS check.
    if "isolated_search_memory" in request.fixturenames and "live_process_rss" not in request.fixturenames:
        request.getfixturevalue("template_search_memory")
