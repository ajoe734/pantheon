"""The dev compose value of ``MARKET_SNAPSHOT_STORE``: dual, with journal as the no-data-step rollback.

The mode under test is read from ``docker-compose.yml`` itself, not written again here.
"""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import yaml

from services.source_ingestion.requirement_state import MARKET_SNAPSHOT_STORE_ENV, LatestMarketSnapshotStore
from services.source_ingestion.tests.test_snapshot_current_record_store import (
    CLOSES,
    DAYS,
    _record,
    _rich_records,
    _snapshot,
    _symbol,
)

COMPOSE_PATH = Path(__file__).resolve().parents[3] / "docker-compose.yml"
LIVE_KEYS = 7  # live snapshots on hosted dev


def _compose_value(override: str | None = None) -> str:
    """Resolve source-ingest's ``${MARKET_SNAPSHOT_STORE:-default}`` the way compose does."""
    services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
    raw = services["source-ingest"]["environment"][MARKET_SNAPSHOT_STORE_ENV]
    match = re.fullmatch(r"\$\{MARKET_SNAPSHOT_STORE:-(\w+)\}", raw)
    assert match, raw
    return override or match.group(1)


def _write_days(store: LatestMarketSnapshotStore, day_indexes) -> None:
    for day_index in day_indexes:
        store.append_normalized_records(
            [_record(i, day_index) for i in range(LIVE_KEYS)],
            ingest_run_id=f"r{day_index}",
            observed_at=f"{DAYS[day_index]}T10:00:00Z",
        )


def _public(store: LatestMarketSnapshotStore) -> dict:
    return {key: snapshot.to_public_dict() for key, snapshot in store.reload().items()}


def test_compose_passes_dual_by_default_and_journal_on_request():
    assert _compose_value() == "dual"
    assert _compose_value("journal") == "journal"
    services = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))["services"]
    # one writer process: no other service may select a mode for the shared journal
    setters = [name for name, spec in services.items() if MARKET_SNAPSHOT_STORE_ENV in (spec.get("environment") or {})]
    assert setters == ["source-ingest"]


def test_health_shows_the_store_mode_and_mismatch_count(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "svc"))
    monkeypatch.setenv(MARKET_SNAPSHOT_STORE_ENV, _compose_value())
    for name in [m for m in sys.modules if m.startswith("services.source_ingestion.main")]:
        sys.modules.pop(name)
    source_main = importlib.import_module("services.source_ingestion.main")
    client = TestClient(source_main.app)
    store = source_main.runtime.latest_market_snapshot_store
    _write_days(store, [3, 4])

    body = client.get("/health").json()
    journal = body["latest_market_snapshot_journal"]
    assert body["market_snapshot_store"] == journal["store_mode"] == "dual"
    assert journal["snapshot_current"]["record_count"] == LIVE_KEYS
    assert journal["snapshot_current"]["mismatch_count"] == 0

    # a real divergence has to reach the same field, so a 0 there means something
    divergent = _snapshot(1, last=CLOSES + 1)
    store._push_snapshots({(divergent.symbol, divergent.dataset): divergent})
    store.get(divergent.symbol, divergent.dataset)
    assert client.get("/health").json()["latest_market_snapshot_journal"]["snapshot_current"]["mismatch_count"] == 1


def test_the_journal_is_complete_after_a_dual_period_and_rollback_needs_no_data_step(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    _write_days(LatestMarketSnapshotStore(path, store_mode="journal"), [3])  # history before the switch

    monkeypatch.setenv(MARKET_SNAPSHOT_STORE_ENV, _compose_value())
    dual = LatestMarketSnapshotStore(path)
    assert dual.store_mode == "dual"
    _write_days(dual, [4, 5, 6])
    # open prices, calendar evidence and a collector-relayed provisional close
    dual.append_normalized_records(_rich_records(), ingest_run_id="rich", observed_at=f"{DAYS[7]}T10:00:00Z")
    dual.withdraw_symbols([_symbol(LIVE_KEYS - 1)])
    expected = _public(dual)
    assert len(expected) == LIVE_KEYS - 1
    for (symbol, dataset), public in expected.items():
        assert dual.get(symbol, dataset).to_public_dict() == public  # served from SQLite
    assert dual.snapshot_current_stats()["mismatch_count"] == 0

    # the rollback: only the flag changes; SQLite is removed to show the journal needs nothing from it
    before = path.read_bytes()
    for leftover in tmp_path.glob("s.jsonl.current.sqlite3*"):
        leftover.unlink()
    monkeypatch.setenv(MARKET_SNAPSHOT_STORE_ENV, _compose_value("journal"))
    back = LatestMarketSnapshotStore(path)
    assert back.store_mode == "journal"
    assert _public(back) == expected
    for (symbol, dataset), public in expected.items():
        assert back.get(symbol, dataset).to_public_dict() == public
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("s.jsonl.current.sqlite3*"))

    _write_days(back, [8])  # and the journal path keeps taking writes
    assert back.get(_symbol(0)).closes[-1] == _record_close(0, 8)

    # switching to dual again adopts what was written in between
    again = LatestMarketSnapshotStore(path, store_mode=_compose_value())
    assert _public(again) == _public(back)
    assert again.snapshot_current_stats()["mismatch_count"] == 0


def _record_close(index: int, day_index: int) -> float:
    return round(20 + index * 0.01 + day_index * 0.05, 2)
