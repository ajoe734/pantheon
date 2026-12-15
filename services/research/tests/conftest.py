"""Shared Research integration fixtures."""

import pytest


def pin_template_search_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pair the stand-in limit with a cold process independent of xdist file order."""
    from services.research import template_demand_search as search

    rss = 128 * 1024**2
    monkeypatch.setenv("RESEARCH_TEMPLATE_SEARCH_MEMORY_LIMIT_BYTES", str(2 * 1024**3))
    monkeypatch.setattr(search, "process_rss_bytes", lambda statm_path=search.PROC_STATM_PATH: rss)


@pytest.fixture
def template_search_memory(monkeypatch):
    pin_template_search_memory(monkeypatch)


@pytest.fixture
def isolated_search_memory(request):
    # The statm test needs the real reader for its files and live RSS check.
    if "live_process_rss" not in request.fixturenames:
        request.getfixturevalue("template_search_memory")


def run_search_inline(module, monkeypatch):
    """Keep existing owner mocks and spies local. Process tests use the real launcher."""
    monkeypatch.setattr(module, "_launch_template_search",
                        lambda request: module._run_template_search_body(request, service_statm_path=None))
