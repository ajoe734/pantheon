from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import socket
from typing import Any
import urllib.request

import pytest

from scripts import measure_active_universe_schedule as harness
from services.source_ingestion import active_universe as au
from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.security_listing import (
    HOSTED_STATE_FILENAME,
    ListingRow,
    ListingState,
    ParsedListing,
    _taipei_today,
)

pytest.importorskip("pyarrow")

RUN_DATE = "2026-12-23"


def _trading_days(n: int, end: str = RUN_DATE) -> list[str]:
    out: list[str] = []
    d = date.fromisoformat(end)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def _bar_row(symbol: str, day: str, close: float, traded_value: float) -> dict[str, Any]:
    ohlcv = {
        "open": close,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 1000.0,
        "adjusted": False,
        "traded_value": traded_value,
        "available_time": datetime.fromisoformat(day + "T11:00:00+00:00"),
        "trading_status": "traded",
    }
    return {
        "market": "TW",
        "symbol": symbol,
        "trade_date": day,
        **ohlcv,
        "source_id": "s",
        "ingest_run_id": "r",
        "lineage_ref": "r",
        "content_hash": dbs._sha(
            {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in ohlcv.items()}
        ),
    }


def _seed_hosted_like_data_dir(tmp_path: Path) -> tuple[Path, Path, Path]:
    data_dir = tmp_path / "source-ingest"
    store_root = data_dir / "market_data_store"
    data_dir.mkdir(parents=True)
    store = DailyBarsStore(store_root)
    filers = ["2330.TWSE", "2317.TWSE", "2454.TWSE", "2881.TWSE"]
    symbols_tv = {"0050.TWSE": 500_000_000.0}
    for rank, sym in enumerate(filers):
        symbols_tv[sym] = 400_000_000.0 - rank * 1_000_000.0
    for idx, day in enumerate(_trading_days(530, end=RUN_DATE)):
        store.write_day(
            day,
            [_bar_row(sym, day, 100.0 + idx * 0.1, tv) for sym, tv in symbols_tv.items()],
            ingest_run_id=f"seed-{day}",
        )
    listing_day = _taipei_today()
    state = ListingState()
    state.apply_listing(
        [
            ParsedListing(
                "TWSE",
                listing_day,
                (
                    *[ListingRow(s.split(".")[0], "TWSE", "股票", "ESVUFR", False) for s in filers],
                    ListingRow("0050", "TWSE", "ETF", "CEOGDU", False),
                ),
            ),
            ParsedListing("TPEX", listing_day, ()),
        ],
        listing_date=listing_day,
    )
    state.save(data_dir / HOSTED_STATE_FILENAME)

    schedule_store_path = data_dir / "ingest_schedule_store.jsonl"
    wm_monthly = json.dumps({"v": 1, "start": "2022-01", "backfilled": ["2330.TWSE"], "maint_after": None})
    wm_quarterly = json.dumps({"v": 1, "start": "2022-01", "backfilled": ["2317.TWSE"], "maint_after": None})
    rows = [
        {
            "schema_version": "ingest_schedule_store.v1",
            "record_type": "source_watermark",
            "record_id": "tw-finmind-monthly-revenue",
            "payload": {
                "connector_id": "tw-finmind-monthly-revenue",
                "source_type": "market",
                "value": wm_monthly,
                "updated_at": "2026-12-22T12:00:00Z",
            },
        },
        {
            "schema_version": "ingest_schedule_store.v1",
            "record_type": "source_watermark",
            "record_id": "tw-finmind-quarterly-statements",
            "payload": {
                "connector_id": "tw-finmind-quarterly-statements",
                "source_type": "market",
                "value": wm_quarterly,
                "updated_at": "2026-12-22T12:05:00Z",
            },
        },
    ]
    schedule_store_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    (data_dir / "connector_configs.jsonl").write_text("", encoding="utf-8")
    (data_dir / "connector_schedules.jsonl").write_text("", encoding="utf-8")
    return data_dir, store_root, schedule_store_path


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for p in sorted(root.rglob("*")):
        st = p.stat()
        out[p.relative_to(root).as_posix()] = (int(st.st_size), int(st.st_mtime_ns))
    return out


def test_measure_harness_readonly_no_network_and_all_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir, store_root, schedule_store_path = _seed_hosted_like_data_dir(tmp_path)

    def _forbid_network(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("measurement harness must not perform network I/O")

    def _forbid_repair(_root: Any) -> None:
        raise AssertionError("measurement harness must not invoke DailyBarsStore repair")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(dbs, "_repair_keyed_broker_top_if_needed", _forbid_repair)

    before = _snapshot_tree(data_dir)
    # Mark data_dir and store_root read-only to prove no .lock or temp writes occur.
    ro_dirs = [data_dir, store_root]
    orig_modes = {d: d.stat().st_mode for d in ro_dirs}
    for d in ro_dirs:
        d.chmod(0o555)
    try:
        rc = harness.main(
            [
                "--data-dir",
                str(data_dir),
                "--market-data-root",
                str(store_root),
                "--schedule-store-path",
                str(schedule_store_path),
                "--run-date",
                RUN_DATE,
            ]
        )
    finally:
        for d, mode in orig_modes.items():
            d.chmod(mode)

    assert rc == 0
    after = _snapshot_tree(data_dir)
    assert after == before

    report = json.loads(capsys.readouterr().out)
    assert report["schema_version"] == harness.SCHEMA_VERSION
    assert report["read_only"] is True
    assert report["network_used"] is False
    assert report["has_builtin_phase_timing"] is True

    wm = report["watermarks"]
    assert wm["exists"] is True
    assert wm["line_count"] == 2
    assert wm["watermark_rows_seen"] == 2
    assert wm["connectors"]["tw-finmind-monthly-revenue"]["present"] is True
    assert wm["connectors"]["tw-finmind-monthly-revenue"]["value_bytes"] > 0
    assert wm["connectors"]["tw-finmind-quarterly-statements"]["present"] is True
    assert wm["connectors"]["tw-finmind-quarterly-statements"]["value_bytes"] > 0

    assert report["store_fingerprint"]["listing_present"] is True
    assert report["store_fingerprint"]["manifest_count"] == 530
    assert report["store_fingerprint"]["latest_trade_date"] == RUN_DATE

    profiles = report["profile_calls"]
    assert [(p["connector_id"], p["dataset"]) for p in profiles] == list(harness.FUNDAMENTALS_PROFILES)
    assert profiles[0]["gate_coverage"]["status"] == "ok"
    assert profiles[0]["phase_timing"]["ranking_cache_state"] == "miss"
    assert profiles[1]["gate_coverage"]["status"] == "ok"
    assert profiles[1]["phase_timing"]["ranking_cache_state"] == "hit"
    assert profiles[2]["gate_coverage"] is None
    assert profiles[2]["phase_timing"]["ranking_cache_state"] == "not_applicable"

    all_rules = report["all_rules_fanout"]
    assert all_rules["rule_count"] == len(au.DEFAULT_SOURCE_UPDATE_RULES)
    assert all_rules["per_rule_source"] == "fanout_phase_timing"
    assert len(all_rules["per_rule_ms"]) == len(au.DEFAULT_SOURCE_UPDATE_RULES)
    assert report["memory_end"]["peak_rss_mb"] > 0


def test_measure_harness_compatible_with_deployed_active_universe_without_phase_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir, store_root, schedule_store_path = _seed_hosted_like_data_dir(tmp_path)
    real_fanout = au.build_active_universe_job_fanout

    def _legacy_fanout(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = dict(real_fanout(*args, **kwargs))
        result.pop("phase_timing", None)
        return result

    monkeypatch.setattr(au, "build_active_universe_job_fanout", _legacy_fanout)
    report = harness.measure_active_universe_schedule(
        data_dir=data_dir,
        market_data_root=store_root,
        schedule_store_path=schedule_store_path,
        run_date=RUN_DATE,
        active_symbols=("2330.TW", "2330.TWSE", "2317.TWSE", "0050.TWSE"),
    )
    assert report["has_builtin_phase_timing"] is False
    assert len(report["profile_calls"]) == 3
    assert all(p["phase_timing"] is None for p in report["profile_calls"])
    all_rules = report["all_rules_fanout"]
    assert all_rules["per_rule_source"] == "individual_rule_calls"
    assert len(all_rules["per_rule_ms"]) == len(au.DEFAULT_SOURCE_UPDATE_RULES)
    assert all(isinstance(row["elapsed_ms"], float) and row["elapsed_ms"] >= 0.0 for row in all_rules["per_rule_ms"])


def test_cgroup_memory_snapshot_numeric_and_max(tmp_path: Path) -> None:
    cgroup_num = tmp_path / "cgroup_num"
    cgroup_num.mkdir()
    (cgroup_num / "memory.current").write_text(str(2048 * 1024 * 1024) + "\n", encoding="utf-8")
    (cgroup_num / "memory.max").write_text(str(6144 * 1024 * 1024) + "\n", encoding="utf-8")
    (cgroup_num / "memory.peak").write_text(str(4096 * 1024 * 1024) + "\n", encoding="utf-8")
    snap_num = harness._cgroup_memory_snapshot(cgroup_num)
    assert snap_num == {
        "cgroup_memory_current_mb": 2048.0,
        "cgroup_memory_max_mb": 6144.0,
        "cgroup_memory_peak_mb": 4096.0,
        "cgroup_memory_headroom_mb": 4096.0,
    }

    cgroup_max = tmp_path / "cgroup_max"
    cgroup_max.mkdir()
    (cgroup_max / "memory.current").write_text(str(1024 * 1024 * 1024) + "\n", encoding="utf-8")
    (cgroup_max / "memory.max").write_text("max\n", encoding="utf-8")
    snap_max = harness._cgroup_memory_snapshot(cgroup_max)
    assert snap_max == {
        "cgroup_memory_current_mb": 1024.0,
        "cgroup_memory_max_mb": None,
        "cgroup_memory_peak_mb": None,
        "cgroup_memory_headroom_mb": None,
    }
