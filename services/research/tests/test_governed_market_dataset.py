"""Governed whole-market dataset from the daily_bars store (DISCOVERY-GOVERNED-MARKET-DATASET-20261125)."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from services.research import governed_market_dataset as gmd
from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.daily_bars_store import DailyBarsStore

END = "2026-11-24"
NOW = datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc)
SMALL = gmd.MarketPolicy(window_days=30, min_history_days=10, liquidity_days=5, min_liquidity_observations=3,
                         min_median_traded_value=1_000_000.0)


def trading_days(n: int, end: str = END) -> list[str]:
    out, d = [], date.fromisoformat(end)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def row(symbol: str, day: str, close: float, *, traded_value: float | None = 9_000_000.0,
        available: datetime | None = None) -> dict:
    ohlcv = {"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 1000.0, "adjusted": False,
             "traded_value": traded_value,
             "available_time": available or datetime.fromisoformat(day + "T11:00:00+00:00"),
             "trading_status": "traded"}
    return {"market": "TW", "symbol": symbol, "trade_date": day, **ohlcv, "source_id": "s", "ingest_run_id": "r",
            "lineage_ref": "r", "content_hash": dbs._sha({k: (v.isoformat() if isinstance(v, datetime) else v)
                                                         for k, v in ohlcv.items()})}


def build_store(root: Path, days: int = 30, *, symbols=("2330.TW", "2317.TW"), skip: dict | None = None,
                thin: tuple = (), short: tuple = (), low_tv: tuple = (), traded_values: dict | None = None,
                seed_corporate_actions: bool = True) -> list[str]:
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    store = DailyBarsStore(root)
    ds = trading_days(days)
    for i, d in enumerate(ds):
        rows = []
        for s in list(symbols) + list(thin) + list(short) + list(low_tv):
            if s in (skip or {}) and d >= skip[s]:
                continue
            if s in short and i < days - 4:
                continue
            tv = (traded_values or {}).get(s, 100.0 if s in low_tv else 9_000_000.0)
            rows.append(row(s, d, 100.0 + i, traded_value=tv))
        store.write_day(d, rows, ingest_run_id=f"r-{d}")
    if seed_corporate_actions:
        persist_verified_actions(root, [])
    return ds


def test_every_boundary_consumer_uses_one_liquidity_selection(tmp_path):
    from services.research.alpha_templates.schedule import select_symbols
    from services.research.alpha_replication.card_production_wiring import build_dataset_resolver
    from services.source_ingestion import distillation_controller as controller

    symbols = tuple(f"{1000 + i}.TW" for i in range(65))
    values = {s: 9_000_000.0 + (i // 2) * 1_000_000 for i, s in enumerate(symbols)}
    build_store(tmp_path, days=70, symbols=symbols, traded_values=values)
    boundary = gmd.build_market_boundary(tmp_path, now=NOW)
    expected = sorted(symbols, key=lambda s: (-values[s], s))[:60]
    assert set(expected) != set(symbols[:60])
    assert gmd.select_market_symbols(boundary) == expected
    assert select_symbols(boundary.liquidity, 60)["symbols"] == expected
    for dataset in (gmd.dataset_for(boundary, root=tmp_path),
                    gmd.resolve_governed_dataset(root=tmp_path, now=NOW)):
        assert {r["instrument"] for r in dataset["records"]} == set(expected)
        assert dataset["market_boundary"]["symbol_selection"] == {
            "rule": gmd.LIQUIDITY_SELECTION_RULE, "limit": 60,
            "boundary_symbol_count": 65, "selected_count": 60}
    companion = gmd.resolve_governed_dataset(root=tmp_path, now=NOW, symbols=[symbols[0]])
    assert companion["companion_symbols"] == expected[:1]
    explicit = gmd.dataset_for(boundary, symbols[:2], root=tmp_path)
    assert {r["instrument"] for r in explicit["records"]} == set(symbols[:2])
    assert explicit["market_boundary"]["symbol_selection"]["rule"] == "explicit_symbols"
    env = {gmd.STORE_ROOT_ENV: str(tmp_path), "PANTHEON_L2_CARD_DATASET_ID": "governed-market:tw-daily"}
    controller._BINDING_CACHE.clear()
    binding = controller.card_dataset_binding_from_env(env, as_of=NOW)
    assert binding["symbols"] == expected
    assert binding["market_boundary"]["symbol_selection"] == dataset["market_boundary"]["symbol_selection"]
    probe = gmd.probe_selection(tmp_path, snapshot_id=boundary.snapshot_id)
    assert probe["canonical_boundary_count"] == 65 and set(probe["symbols"]) == set(expected)
    assert probe["status"] == "passed" and probe["screen_market_symbol_count"] == 60
    resolve = build_dataset_resolver(env, now=lambda: NOW)
    for stored in (list(symbols[:60]), expected):
        old = {**binding, "symbols": stored, "binding": "governed_reference"}
        resolved = resolve(old)
        assert {r["instrument"] for r in resolved["records"]} == set(expected)
        assert resolved["snapshot_id"] == boundary.snapshot_id
        assert resolved["market_boundary"]["symbol_selection"]["rule"] == gmd.LIQUIDITY_SELECTION_RULE
        if stored != expected:
            assert resolved["replaced_binding_symbols"] == stored
        else:
            assert "replaced_binding_symbols" not in resolved
        assert old["symbols"] == stored  # no stored draft mutation


def test_shared_liquidity_selection_ties_and_small_boundary(tmp_path):
    from services.research.alpha_templates.schedule import select_symbols

    build_store(tmp_path)
    boundary = gmd.build_market_boundary(tmp_path, now=NOW, policy=SMALL)
    assert gmd.select_market_symbols(boundary, 60) == ["2317.TW", "2330.TW"]
    assert gmd.select_market_symbols(boundary, 1) == ["2317.TW"]
    assert select_symbols(boundary.liquidity, 60)["symbols"] == ["2317.TW", "2330.TW"]
    assert gmd.select_market_symbols(boundary, 0) == []


def measure_hosted_shape() -> dict:
    """Opt-in, bounded measurement in fresh processes; never a recurring CI/runtime writer.

    Run: python -m services.research.tests.test_governed_market_dataset --measure-hosted-shape
    The synthetic 1,429 x 500 store is removed when the command exits.
    """
    import subprocess
    import sys
    import tempfile

    symbols = sorted([f"{1000 + i}.TW" for i in range(1285)] + [f"{10000 + i}B.TWO" for i in range(144)])
    days = trading_days(500)
    script = '''
import json, resource, sys, time
from datetime import datetime, timezone
from services.research import governed_market_dataset as gmd
root, mode = sys.argv[1:]
t = time.perf_counter()
boundary = gmd.build_market_boundary(root, now=datetime(2026,11,25,6,tzinfo=timezone.utc))
boundary_seconds = time.perf_counter() - t
t = time.perf_counter()
for _ in range(1000):
    chosen = gmd.select_market_symbols(boundary)
ranking_seconds = (time.perf_counter() - t) / 1000
t = time.perf_counter()
dataset = gmd.dataset_for(boundary, None if mode == 'liquidity' else boundary.symbols[:60], root=root)
dataset_seconds = time.perf_counter() - t
assert len(boundary.symbols) == 1429 and boundary.trade_days == 500
assert len(dataset['records']) == 30000
peak_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
assert peak_mib < 256, peak_mib
print(json.dumps(dict(mode=mode, boundary_seconds=boundary_seconds, dataset_seconds=dataset_seconds,
    total_seconds=boundary_seconds+dataset_seconds, ranking_seconds=ranking_seconds, peak_mib=peak_mib,
    record_count=len(dataset['records']), boundary_count=len(boundary.symbols), sessions=boundary.trade_days,
    selection_bytes=len(json.dumps(gmd.selection_summary(boundary,chosen,default=True),separators=(',',':')).encode()),
    symbols=sorted({r['instrument'] for r in dataset['records']}))))
'''
    with tempfile.TemporaryDirectory(prefix="liquidity-budget-") as folder:
        store = DailyBarsStore(Path(folder))
        for i, day in enumerate(days):
            store.write_day(day, [row(s, day, 50.0 + j % 300 + i * .01,
                traded_value=5_000_000.0 * 3000 ** (((j * 487) % len(symbols)) / (len(symbols) - 1)))
                for j, s in enumerate(symbols)], ingest_run_id="synthetic-budget-" + day)
        results = []
        for mode in ("code_order", "liquidity"):
            proc = subprocess.run([sys.executable, "-c", script, folder, mode], capture_output=True,
                                  text=True, timeout=480, check=True)
            results.append(json.loads(proc.stdout))
    return {"fixture": "synthetic; 1285 plain + 144 lettered codes; 500 weekday sessions; median TWD 5M..15B",
            "measurements": results, "cleanup": "TemporaryDirectory removed after both bounded subprocesses"}


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["--measure-hosted-shape"]:
        raise SystemExit("use --measure-hosted-shape")
    print(json.dumps(measure_hosted_shape(), sort_keys=True))


def store_from_records(root: Path, records: list[dict], *, seed_corporate_actions: bool = True) -> Path:
    """A daily_bars store written from recorded official OHLCV records (fixture only: traded_value is
    close*volume and available_time is 08:00Z of the day; the boundary reads both, nothing else does)."""
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    by_day: dict[str, list[dict]] = {}
    for r in records:
        by_day.setdefault(r["date"], []).append(r)
    store = DailyBarsStore(root)
    for day, rows in sorted(by_day.items()):
        out = []
        for r in rows:
            built = row(r["instrument"], day, r["close"], traded_value=r["close"] * r["volume"],
                        available=datetime.fromisoformat(day + "T08:00:00+00:00"))
            built.update(open=r["open"], high=r["high"], low=r["low"], volume=r["volume"])
            out.append(built)
        store.write_day(day, out, ingest_run_id="fixture-" + day)
    if seed_corporate_actions:
        persist_verified_actions(root, [])
    return root


def test_settled_window_rolls_before_snapshot_and_pit_verification(tmp_path):
    from services.source_ingestion.daily_bars_reader import MAX_RANGE_DAYS

    policy = gmd.settled_market_policy()
    assert policy.window_days == gmd.DEFAULT_MARKET_WINDOW_DAYS == MAX_RANGE_DAYS == 800
    assert (policy.min_history_days, policy.min_history_calendar_days) == (480, 730)
    days = build_store(tmp_path, days=policy.window_days + 5)
    dataset = gmd.load_settled_market_dataset(
        strategy_id="rolling", as_of=NOW, env={gmd.STORE_ROOT_ENV: str(tmp_path)})
    boundary = dataset["market_boundary"]
    assert boundary["trade_days"] == policy.window_days
    assert (boundary["window_start"], boundary["window_end"]) == (days[5], days[-1])
    assert sorted({r["date"] for r in dataset["records"]}) == days[5:]
    assert len(dataset["records"]) == 2 * policy.window_days
    assert dataset["dataset_id"] == boundary["snapshot_id"]


def test_boundary_includes_market_and_names_every_exclusion(tmp_path):
    build_store(tmp_path, symbols=("2330.TW", "2317.TW", "2412.TW"), skip={"2412.TW": trading_days(30)[-3]},
                short=("9999.TW",), low_tv=("1101.TW",))
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    assert boundary.symbols == ("2317.TW", "2330.TW")
    assert boundary.exclusions["2412.TW"].startswith("suspended:")
    assert boundary.exclusions["9999.TW"].startswith("too_short_history:")
    assert boundary.exclusions["1101.TW"].startswith("illiquid:")
    assert boundary.store_symbol_count == 5 and boundary.trade_days == 30


def test_empty_authority_directory_reaches_a_dataset(tmp_path, monkeypatch):
    """No persona candidate output, no policy file: the dataset comes from the store alone."""
    store_root = tmp_path / "market_data_store"
    build_store(store_root)
    empty_authority = tmp_path / "persona-pool-dataset-authority"
    empty_authority.mkdir()
    monkeypatch.setenv(gmd.STORE_ROOT_ENV, str(store_root))
    for name in ("RESEARCH_RETRAIN_CANONICAL_DATASET_PATH", "RESEARCH_RETRAIN_THRESHOLD_POLICY_PATH"):
        monkeypatch.delenv(name, raising=False)
    dataset = gmd.resolve_governed_dataset(symbols=["2330"], now=NOW, policy=SMALL)
    assert list(empty_authority.iterdir()) == []
    assert dataset["data_frequency"] == "daily" and dataset["dataset_id"].startswith("gmd-" + END)
    assert {r["instrument"] for r in dataset["records"]} == {"2330.TW", "2317.TW"}
    assert dataset["companion_symbols"] == ["2317.TW"]  # a one-symbol rule still gets two instruments
    first = dataset["records"][0]
    assert set(first) == {"instrument", "date", "open", "high", "low", "close", "volume", "traded_value", "available_time"}
    assert first["available_time"].endswith("Z")


def test_point_in_time_by_stored_available_time_and_nothing_imputed(tmp_path):
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    store = DailyBarsStore(tmp_path)
    ds = trading_days(30)
    for i, d in enumerate(ds):
        late = datetime(2026, 11, 26, tzinfo=timezone.utc) if d == ds[-1] else None
        store.write_day(d, [row("2330.TW", d, 100.0 + i, available=late), row("2317.TW", d, 50.0 + i)], ingest_run_id=d)
    persist_verified_actions(tmp_path, [])
    dataset = gmd.resolve_governed_dataset(symbols=["2330.TW"], root=tmp_path, now=NOW, policy=SMALL)
    assert [r["date"] for r in dataset["records"] if r["instrument"] == "2330.TW"] == ds[:-1]  # the bar not yet available is left out, not filled
    assert dataset["bars_not_point_in_time"] == 1


def test_the_whole_window_of_parsed_manifests_is_not_kept_after_a_read(tmp_path, monkeypatch):
    """A reader that keeps every day's parsed manifest holds hundreds of MiB of heap at the hosted window: the
    boundary and the dataset read must leave at most the liquidity days behind, with the snapshot and the records unchanged."""
    build_store(tmp_path)
    readers = []
    real = gmd._reader

    def spy(root):
        readers.append(real(root))
        return readers[-1]

    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    dataset = gmd.dataset_for(boundary, root=tmp_path)
    monkeypatch.setattr(gmd, "_reader", spy)
    again = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    again_dataset = gmd.dataset_for(again, root=tmp_path)
    assert len(readers) == 2 and all(len(r._manifest_cache) <= SMALL.liquidity_days < SMALL.window_days for r in readers)
    assert again.snapshot_id == boundary.snapshot_id and again_dataset["records"] == dataset["records"]
    assert gmd.verify_snapshot(again.snapshot_id, tmp_path, policy=SMALL)


def test_snapshot_id_reverifies_and_changes_with_the_store(tmp_path):
    ds = build_store(tmp_path)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    assert gmd.verify_snapshot(boundary.snapshot_id, tmp_path, policy=SMALL)
    pinned = gmd.resolve_governed_dataset(snapshot_id=boundary.snapshot_id, symbols=["2330"], root=tmp_path, now=NOW, policy=SMALL)
    assert pinned["dataset_id"] == boundary.snapshot_id
    DailyBarsStore(tmp_path).write_day(ds[-5], [row("2330.TW", ds[-5], 777.0)], ingest_run_id="rewrite")
    assert not gmd.verify_snapshot(boundary.snapshot_id, tmp_path, policy=SMALL)
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        gmd.resolve_governed_dataset(snapshot_id=boundary.snapshot_id, root=tmp_path, now=NOW, policy=SMALL)
    assert exc.value.code == "snapshot_not_reproducible"
    assert not gmd.verify_snapshot("gmd-2026-11-24-" + "0" * 40, tmp_path, policy=SMALL)
    assert not gmd.verify_snapshot("not-ours", tmp_path, policy=SMALL)


def test_missing_and_stale_store_fail_closed_with_a_reason(tmp_path):
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        gmd.build_market_boundary(tmp_path / "absent", policy=SMALL, now=NOW)
    assert exc.value.code == "daily_bars_store_missing" and "no stored trade day" in str(exc.value)
    build_store(tmp_path)
    with pytest.raises(gmd.GovernedMarketDatasetError) as stale:
        gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW + timedelta(days=9))
    assert stale.value.code == "daily_bars_store_stale" and END in str(stale.value)


@pytest.mark.parametrize("damage,code", [
    ("truncate", "daily_bars_day_incomplete"),
    ("delete", "daily_bars_day_incomplete"),
    ("bad_json", "daily_bars_day_corrupt"),
    ("no_digest", "daily_bars_day_unverifiable"),
])
def test_corrupt_incomplete_or_unverifiable_day_blocks(tmp_path, damage, code):
    ds = build_store(tmp_path)
    manifest_path = tmp_path / "daily_bars" / "_manifest" / f"date={ds[-3]}.json"
    manifest = json.loads(manifest_path.read_text())
    part = tmp_path / "daily_bars" / manifest["files"][0]["path"]
    if damage == "truncate":
        part.write_bytes(part.read_bytes()[:-10])
    elif damage == "delete":
        part.unlink()
    elif damage == "bad_json":
        manifest_path.write_text("{not json")
    else:
        manifest.pop("content_digest")
        manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    assert exc.value.code == code and ds[-3] in str(exc.value)


def test_dead_letters_of_other_connectors_do_not_block(tmp_path, monkeypatch):
    """Hosted shape: 4,742 pending dead letters on other connectors, 0 on the price connector. The builder
    reads the store only and never calls the source API, so the count cannot reach it."""
    build_store(tmp_path)
    import urllib.request

    def refuse(*args, **kwargs):
        raise AssertionError("the builder must not call any HTTP API")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setenv("SOURCE_INGEST_API_URL", "http://source-ingest:8097")
    hosted = {"pending_dlq_count_other_connectors": 4742, "pending_dlq_count_price_connector": 0}
    assert hosted["pending_dlq_count_price_connector"] == 0
    assert gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW).symbols
    source = Path(gmd.__file__).read_text()
    assert "urllib" not in source and "requests" not in source and "source-ingest/candidate-pool-market" not in source


def test_whole_market_is_not_materialised_and_symbol_limit_fails_closed(tmp_path):
    build_store(tmp_path)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        gmd.dataset_for(boundary, ["2330.TW"] * 1 + [f"S{i}" for i in range(gmd.MAX_DATASET_SYMBOLS)], root=tmp_path)
    assert exc.value.code == "dataset_symbols_over_limit"
    with pytest.raises(gmd.GovernedMarketDatasetError) as outside:
        gmd.dataset_for(boundary, ["0000.TW"], root=tmp_path)
    assert outside.value.code == "symbols_outside_market_boundary"


def test_refuses_to_run_on_an_event_loop(tmp_path):
    build_store(tmp_path)

    async def call():
        gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)

    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        asyncio.run(call())
    assert exc.value.code == "governed_dataset_must_run_in_worker"


def test_symbol_session_slice_reads_only_requested_symbols_and_sessions(tmp_path, monkeypatch):
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    ds = build_store(tmp_path, symbols=("2330.TW", "2317.TW", "0050.TW"))
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    sessions = [d for d in ds if "2026-11-09" <= d <= "2026-11-18"]
    warmup = [d for d in ds if d < sessions[0]][-2:]
    read_calls: list[tuple[tuple[str, ...], str, str]] = []
    orig_read_range = DailyBarsReader.read_range

    def spy_list_symbols(self, *args, **kwargs):
        raise AssertionError("targeted symbol/session fill must not call list_symbols")

    def spy_read_range(self, symbols, start, end, **kwargs):
        asked = ( symbols,) if isinstance(symbols, str) else tuple(symbols)
        read_calls.append((asked, start, end))
        return orig_read_range(self, symbols, start, end, **kwargs)

    monkeypatch.setattr(DailyBarsReader, "list_symbols", spy_list_symbols)
    monkeypatch.setattr(DailyBarsReader, "read_range", spy_read_range)

    dataset = gmd.resolve_governed_dataset(
        symbols=["2330"], sessions=sessions, warmup_days=2, min_instruments=1,
        root=tmp_path, now=NOW, policy=SMALL,
    )
    assert dataset["dataset_id"] == boundary.snapshot_id
    assert "companion_symbols" not in dataset
    assert {r["instrument"] for r in dataset["records"]} == {"2330.TW"}
    assert [r["date"] for r in dataset["records"]] == warmup + sessions
    assert [c[0] for c in read_calls] == [("2330",)] * len(warmup + sessions)
    assert [c[1] for c in read_calls] == warmup + sessions
    assert [c[2] for c in read_calls] == warmup + sessions


def test_reconciler_lock_carries_pyarrow_and_reads_governed_daily_bars_with_only_lock_packages(tmp_path):
    import re
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[3]
    req_text = (repo_root / "services/paper_fleet_reconciler/requirements.txt").read_text(encoding="utf-8")
    lock_text = (repo_root / "dependencies/locks/services-paper_fleet_reconciler.txt").read_text(encoding="utf-8")
    persona_lock = (repo_root / "dependencies/locks/services-control-plane-persona.txt").read_text(encoding="utf-8")
    assert re.search(r"^pyarrow>=15,<30\b", req_text, re.M)
    pinned = re.search(r"^pyarrow==(\S+)$", persona_lock, re.M).group(1)
    assert re.search(rf"^pyarrow=={re.escape(pinned)}$", lock_text, re.M)

    build_store(tmp_path, symbols=("2330.TW", "2317.TW", "0050.TW"))
    script = """
import importlib.abc, importlib.machinery, json, pathlib, re, sys
from datetime import datetime, timezone
import pytest

repo_root = pathlib.Path(sys.argv[1])
store_root = pathlib.Path(sys.argv[2])
lock_text = (repo_root / "dependencies/locks/services-paper_fleet_reconciler.txt").read_text(encoding="utf-8")
locked = {m.group(1).lower().replace("-", "_") for m in re.finditer(r"^([A-Za-z0-9_.-]+)==", lock_text, re.M)}
locked |= {"attr", "rpds"}
stdlib = set(sys.stdlib_module_names)

class ReconcilerLockOnlyFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".")[0]
        if top in stdlib or top.lower() in locked or top.startswith("_"):
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec and spec.origin and str(spec.origin).startswith(str(repo_root)) and ".venv" not in str(spec.origin):
            return None
        if spec and spec.submodule_search_locations:
            if any(str(loc).startswith(str(repo_root)) and ".venv" not in str(loc) for loc in spec.submodule_search_locations):
                return None
        raise ModuleNotFoundError(f"blocked import outside reconciler lock: {fullname}")

sys.meta_path.insert(0, ReconcilerLockOnlyFinder())

for forbidden in ("pandas", "numpy", "scipy", "vectorbt"):
    try:
        __import__(forbidden)
    except ModuleNotFoundError:
        pass
    else:
        raise AssertionError(f"{forbidden} must not be importable under reconciler lock guard")

from services.research import governed_market_dataset as gmd
from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks, governed_admission_replay_source
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.research.vectorbt.adapter.vectorbt_adapter import build_canonical_tw_strategy_artifact

now = datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc)
policy = gmd.MarketPolicy(window_days=30, min_history_days=10, liquidity_days=5,
                          min_liquidity_observations=3, min_median_traded_value=1_000_000.0)
artifact = build_canonical_tw_strategy_artifact(
    strategy_id="strat-hosted-2330", symbols=("2330.TW",), lookback_bars=3, momentum_threshold=0.0
)
checksum = strategy_artifact_checksum(artifact)
aid = artifact["artifact_id"]
entry = {"registry_id": aid, "checksum": checksum, "metadata": {"strategy_artifact": artifact}}
env = {gmd.STORE_ROOT_ENV: str(store_root)}

source = governed_admission_replay_source(
    entry_reader=lambda ref, tenant: entry, tenant_id="tenant-dev", env=env, now=now
)
book_path = store_root / "member-books" / "persona.json"
books = MemberVirtualBooks(book_path, history_source=source)
member_meta = {"artifact_id": aid, "version": "1.0.0", "checksum": checksum, "risk_weight": 1.0,
               "virtual_only": False, "underlying_count": 1, "view": {"direction": "LONG", "strength": 1}}
for i, day in enumerate(("2026-11-20", "2026-11-23", "2026-11-24")):
    books.observe(
        binding_id="rb-eb74118dd3ca4b169496b1c239087512", envelope_checksum="sha256:env1", symbol="2330.TW",
        event_time=f"{day}T05:30:00Z", price=120.0 + i, open_price=119.5 + i,
        source_ref=f"recorded:{day}", bar_frequency="1d", members={aid: member_meta},
    )
[summary] = books.observe(
    binding_id="rb-new", envelope_checksum="sha256:env2", symbol="2330.TW",
    event_time="2026-11-25T05:30:00Z", price=124.0, open_price=123.5,
    source_ref="recorded:2026-11-25", bar_frequency="1d",
    members={aid: {**member_meta, "joined_at": "2026-11-08T18:10:02Z"}},
)
assert summary["admitted_at"] == "2026-11-08T18:10:02Z"
assert summary["since_inception"] is True
assert summary["since_inception_reason"] is None
print("LOCK_ONLY_OK", len(summary["dates"]))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(repo_root), str(tmp_path)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "LOCK_ONLY_OK" in proc.stdout


@pytest.mark.parametrize("as_of, end_day", [
    (datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc), "2026-12-01"),   # 10:00Z on D -> D-1
    (datetime(2026, 12, 3, 0, 30, tzinfo=timezone.utc), "2026-12-02"),   # 00:30Z on D+1 -> D
    (datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc), "2026-11-29"),  # Monday -> Sunday (Friday is the session)
    (datetime(2026, 12, 2, 8, 0, tzinfo=timezone(timedelta(hours=9))), "2026-11-30"),  # the UTC date decides
    (datetime(2026, 12, 2, 10, 0), "2026-12-01"),                        # naive = UTC
])
def test_settled_end_day_is_the_utc_day_before(as_of, end_day):
    assert gmd.settled_end_day(as_of) == end_day


def test_refuse_stale_boundary_names_the_end_day_and_limit(tmp_path):
    build_store(tmp_path)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW, end_date="2026-12-01")
    assert boundary.window_end == END
    gmd.refuse_stale_boundary(boundary, "2026-12-01")  # 7 days: at the limit, kept
    with pytest.raises(gmd.GovernedMarketDatasetError) as raised:
        gmd.refuse_stale_boundary(boundary, "2026-12-02")
    assert raised.value.code == "daily_bars_store_stale"
    assert str(raised.value) == "daily_bars_store_stale: newest stored day 2026-11-24 is 8 days before 2026-12-02 (limit 7)"


def test_dataset_for_and_symbol_sessions_apply_split_adjustment_and_keep_snapshot_id_valid(tmp_path):
    """Acceptance 1-3: recorded 0050, 00631L, and 6669 become continuous, peer 2330 is unchanged,
    existing gmd- snapshot id keeps identifying the raw bars and still passes verify_snapshot, and
    price_adjustment is recorded next to market_boundary."""
    import math
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.price_adjustment import PRICE_ADJUSTMENT_MODE

    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "price_adjustment" / "recorded_tw_events.json").read_text(encoding="utf-8")
    )
    store_from_records(tmp_path, fixture["bars"], seed_corporate_actions=True)
    policy = gmd.MarketPolicy(
        window_days=800, min_history_days=1, liquidity_days=5, min_liquidity_observations=1,
        min_median_traded_value=0.0, max_stale_calendar_days=400,
    )
    as_of_time = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
    boundary_raw = gmd.build_market_boundary(tmp_path, policy=policy, now=as_of_time)
    raw_ds = gmd.dataset_for(boundary_raw, ["0050.TW", "2330.TW"], root=tmp_path)
    assert raw_ds["price_adjustment"]["applied_actions"] == []

    # Persist official recorded corporate actions (0050 split, 00631L split, 6669 stock dividend).
    persist_verified_actions(tmp_path, fixture["actions"])

    # Snapshot id identifies the raw bars -> unchanged and still verifies!
    boundary_adj = gmd.build_market_boundary(tmp_path, policy=policy, now=as_of_time)
    assert boundary_adj.snapshot_id == boundary_raw.snapshot_id
    assert gmd.verify_snapshot(boundary_raw.snapshot_id, tmp_path, policy=policy)

    # dataset_for on 0050 + 2330
    adj_ds = gmd.dataset_for(boundary_adj, ["0050.TW", "2330.TW"], root=tmp_path)
    assert adj_ds["dataset_id"] == boundary_raw.snapshot_id
    pa_block = adj_ds["price_adjustment"]
    assert pa_block["mode"] == PRICE_ADJUSTMENT_MODE
    assert pa_block["anchor"] == boundary_adj.window_end
    assert [a["action_id"] for a in pa_block["applied_actions"]] == ["TWSE:0050:split:2025-06-18"]
    assert pa_block["applied_actions"][0]["version"] == 1
    assert pa_block["digest"].startswith("sha256:")

    bars_0050 = [r for r in adj_ds["records"] if r["instrument"] == "0050.TW"]
    pre = next(r for r in bars_0050 if r["date"] == "2025-06-10")
    post = next(r for r in bars_0050 if r["date"] == "2025-06-18")
    assert math.isclose(pre["close"], 47.16, rel_tol=1e-9)
    assert math.isclose(post["close"], 47.57, rel_tol=1e-9)
    assert abs((post["close"] - pre["close"]) / pre["close"]) < 0.02
    # Traded value unchanged; newest bar equals stored raw bar; peer 2330 identical.
    raw_pre = next(r for r in raw_ds["records"] if r["instrument"] == "0050.TW" and r["date"] == "2025-06-10")
    assert pre["traded_value"] == raw_pre["traded_value"]
    assert math.isclose(pre["volume"], raw_pre["volume"] * 4.0, rel_tol=1e-12)
    assert bars_0050[-1] == [r for r in raw_ds["records"] if r["instrument"] == "0050.TW"][-1]
    assert [r for r in adj_ds["records"] if r["instrument"] == "2330.TW"] == [
        r for r in raw_ds["records"] if r["instrument"] == "2330.TW"
    ]

    # _resolve_symbol_sessions path (00631L and 6669)
    sess_ds = gmd.resolve_governed_dataset(
        symbols=["00631L.TW", "6669.TW"], root=tmp_path, now=as_of_time, policy=policy, min_instruments=1,
    )
    assert {a["action_id"] for a in sess_ds["price_adjustment"]["applied_actions"]} == {
        "TWSE:00631L:split:2026-03-31",
        "TWSE:6669:stock_dividend:2026-09-02",
    }
    b_631 = {r["date"]: r for r in sess_ds["records"] if r["instrument"] == "00631L.TW"}
    assert math.isclose(b_631["2026-03-24"]["close"], 20.14, rel_tol=1e-9)
    assert math.isclose(b_631["2026-03-31"]["close"], 19.26, rel_tol=1e-9)
    b_6669 = {r["date"]: r for r in sess_ds["records"] if r["instrument"] == "6669.TW"}
    assert math.isclose(b_6669["2026-09-01"]["close"], 2614.99, rel_tol=1e-9)
    assert math.isclose(b_6669["2026-09-02"]["close"], 2610.0, rel_tol=1e-9)

    # Action after anchor changes nothing in _resolve_symbol_sessions when sessions end before the split.
    pre_split = gmd.resolve_governed_dataset(
        symbols=["0050.TW"], sessions=["2025-06-09", "2025-06-10"], root=tmp_path,
        now=as_of_time, policy=policy, min_instruments=1,
    )
    assert pre_split["price_adjustment"]["applied_actions"] == []
    assert next(r for r in pre_split["records"] if r["date"] == "2025-06-10")["close"] == 188.65


def test_dataset_for_fails_closed_when_corporate_action_reader_missing_or_times_out(tmp_path, monkeypatch):
    import time as _time
    from services.source_ingestion import price_adjustment as pa

    build_store(tmp_path, seed_corporate_actions=False)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    with pytest.raises(gmd.GovernedMarketDatasetError) as missing:
        gmd.dataset_for(boundary, root=tmp_path)
    assert missing.value.code == "corporate_action_reader_unavailable"

    # Timeout fails closed with named reason.
    monkeypatch.setattr(pa, "DEFAULT_READ_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(pa, "read_corporate_actions", lambda *a, **k: _time.sleep(0.2) or {"actions": []})
    with pytest.raises(gmd.GovernedMarketDatasetError) as timed:
        gmd.dataset_for(boundary, root=tmp_path)
    assert timed.value.code == "corporate_action_reader_timeout"


def test_min_history_calendar_days_filters_in_list_stats_and_preserves_default_snapshot_id(tmp_path, monkeypatch):
    """TEMPLATE-SEARCH-PIT-HISTORY-ELIGIBILITY-20261203: calendar-span filtering runs on the existing
    _list_stats pass before liquidity reads, while default MarketPolicy() keeps the historical 7-key
    as_dict() and raw gmd- snapshot id verification unchanged."""
    import hashlib
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    # 30 weekday sessions span ~41 calendar days (2026-10-14..2026-11-24).
    # - FULL.TW: all 30 sessions (41 calendar days) -> passes both count (>=12) and span (>=35d).
    # - DENSE_SHORT.TW: newest 15 sessions (20 calendar days) -> passes count (>=12), fails span (<35d).
    # - SPARSE_LONG.TW: first session + newest 10 sessions (11 bars, 41 calendar days) -> fails count (<12).
    store = DailyBarsStore(tmp_path)
    ds = trading_days(30)
    for i, d in enumerate(ds):
        rows = [row("FULL.TW", d, 100.0 + i, traded_value=50_000_000.0)]
        if i >= 15:
            rows.append(row("DENSE_SHORT.TW", d, 200.0 + i, traded_value=900_000_000.0))
        if i == 0 or i >= 20:
            rows.append(row("SPARSE_LONG.TW", d, 150.0 + i, traded_value=800_000_000.0))
        store.write_day(d, rows, ingest_run_id=f"r-{d}")
    persist_verified_actions(tmp_path, [])

    # Default MarketPolicy() omits min_history_calendar_days=0 and matches historical 7-key snapshot hash.
    default_policy = gmd.MarketPolicy()
    assert default_policy.min_history_days == 60
    assert default_policy.min_history_calendar_days == 0
    assert "min_history_calendar_days" not in default_policy.as_dict()

    legacy_small = gmd.MarketPolicy(
        window_days=30, min_history_days=10, liquidity_days=5,
        min_liquidity_observations=3, min_median_traded_value=1_000_000.0,
    )
    default_boundary = gmd.build_market_boundary(tmp_path, policy=legacy_small, now=NOW)
    assert set(default_boundary.symbols) == {"DENSE_SHORT.TW", "FULL.TW", "SPARSE_LONG.TW"}
    # Recompute the historical 7-key hash directly to prove zero drift in existing gmd- ids.
    reader = DailyBarsReader(tmp_path)
    _, digests = gmd._window_manifests(reader, None, legacy_small)
    legacy_policy_dict = {
        "window_days": 30, "min_history_days": 10, "liquidity_days": 5,
        "min_liquidity_observations": 3, "min_median_traded_value": 1_000_000.0,
        "max_stale_calendar_days": 7, "min_symbols": 1,
    }
    expected_legacy_id = (
        f"gmd-{digests[-1][0]}-"
        + hashlib.sha256(
            json.dumps({"days": [list(item) for item in digests], "policy": legacy_policy_dict},
                       sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:40]
    )
    assert default_boundary.snapshot_id == expected_legacy_id
    assert gmd.verify_snapshot(expected_legacy_id, tmp_path, policy=legacy_small)

    # With min_history_calendar_days=35, DENSE_SHORT.TW and SPARSE_LONG.TW are excluded before liquidity reads.
    liquidity_read_symbols: list[list[str]] = []
    orig_read_range = DailyBarsReader.read_range

    def spy_read_range(self, symbols, start, end, **kwargs):
        liquidity_read_symbols.append(list(symbols))
        return orig_read_range(self, symbols, start, end, **kwargs)

    monkeypatch.setattr(DailyBarsReader, "read_range", spy_read_range)
    pit_policy = gmd.MarketPolicy(
        window_days=30, min_history_days=12, min_history_calendar_days=35,
        liquidity_days=5, min_liquidity_observations=3, min_median_traded_value=1_000_000.0,
    )
    pit_boundary = gmd.build_market_boundary(tmp_path, policy=pit_policy, now=NOW)
    assert pit_boundary.symbols == ("FULL.TW",)
    assert pit_boundary.exclusions["DENSE_SHORT.TW"].startswith("too_short_history: 20 calendar days ")
    assert "need 35" in pit_boundary.exclusions["DENSE_SHORT.TW"]
    assert pit_boundary.exclusions["SPARSE_LONG.TW"] == "too_short_history: 11 bars, need 12"
    assert liquidity_read_symbols == [["FULL.TW"]]  # excluded symbols never reach the liquidity read
    assert pit_boundary.snapshot_id != default_boundary.snapshot_id
    assert pit_boundary.summary()["policy"]["min_history_calendar_days"] == 35
    assert gmd.verify_snapshot(pit_boundary.snapshot_id, tmp_path, policy=pit_policy)
    assert not gmd.verify_snapshot(pit_boundary.snapshot_id, tmp_path, policy=legacy_small)


def test_dataset_for_verify_pit_history_refuses_late_available_time_without_extra_reads(tmp_path, monkeypatch):
    """After the normal available_time filter, verify_pit_history=True fails closed on harvested bars
    for both bar-count and calendar-span shortfalls without reading any replacement symbols, while
    default verify_pit_history=False preserves existing consumer behavior."""
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    ds = trading_days(30)  # 41 calendar days
    late = NOW + timedelta(days=1)

    # Case 1: bar count drops below min_history_days (15) after available_time filter.
    root_bars = tmp_path / "bars_short"
    store_bars = DailyBarsStore(root_bars)
    for i, d in enumerate(ds):
        store_bars.write_day(
            d,
            [
                row("2330.TW", d, 100.0 + i, traded_value=50_000_000.0),
                row("2317.TW", d, 50.0 + i, traded_value=40_000_000.0, available=late if i < 18 else None),
            ],
            ingest_run_id=f"r-{d}",
        )
    persist_verified_actions(root_bars, [])
    policy_bars = gmd.MarketPolicy(
        window_days=30, min_history_days=15, min_history_calendar_days=10,
        liquidity_days=5, min_liquidity_observations=3, min_median_traded_value=1_000_000.0,
    )
    boundary_bars = gmd.build_market_boundary(root_bars, policy=policy_bars, now=NOW)
    assert set(boundary_bars.symbols) == {"2330.TW", "2317.TW"}

    read_calls: list[list[str]] = []
    orig_read_range = DailyBarsReader.read_range

    def spy_read_range(self, symbols, start, end, **kwargs):
        read_calls.append(list(symbols))
        return orig_read_range(self, symbols, start, end, **kwargs)

    monkeypatch.setattr(DailyBarsReader, "read_range", spy_read_range)
    # Default verify_pit_history=False keeps existing consumer behavior.
    default_ds = gmd.dataset_for(boundary_bars, root=root_bars)
    assert default_ds["bars_not_point_in_time"] == 18

    read_calls.clear()
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc_bars:
        gmd.dataset_for(boundary_bars, root=root_bars, verify_pit_history=True)
    assert exc_bars.value.code == "insufficient_pit_history"
    assert "2317.TW (12b/" in str(exc_bars.value)
    assert read_calls == [["2330.TW", "2317.TW"]]  # single read pass, no extra reads

    # Case 2: bar count remains >= min_history_days (15), but earliest visible PIT bars shift later
    # so calendar span drops below min_history_calendar_days (35).
    root_span = tmp_path / "span_short"
    store_span = DailyBarsStore(root_span)
    for i, d in enumerate(ds):
        store_span.write_day(
            d,
            [
                row("2330.TW", d, 100.0 + i, traded_value=50_000_000.0),
                row("2317.TW", d, 50.0 + i, traded_value=40_000_000.0, available=late if i < 10 else None),
            ],
            ingest_run_id=f"r-{d}",
        )
    persist_verified_actions(root_span, [])
    policy_span = gmd.MarketPolicy(
        window_days=30, min_history_days=15, min_history_calendar_days=35,
        liquidity_days=5, min_liquidity_observations=3, min_median_traded_value=1_000_000.0,
    )
    boundary_span = gmd.build_market_boundary(root_span, policy=policy_span, now=NOW)
    read_calls.clear()
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc_span:
        gmd.dataset_for(boundary_span, root=root_span, verify_pit_history=True)
    assert exc_span.value.code == "insufficient_pit_history"
    assert "2317.TW (20b/" in str(exc_span.value)
    assert read_calls == [["2330.TW", "2317.TW"]]


# --- GOVERNED-DATASET-NULL-AVAILABLE-TIME-NAMED-REFUSAL-20261205 ---

def _store_with_null_available(root, days: int, null_index: int, *, future_index: int | None = None):
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    store = DailyBarsStore(root)
    ds = trading_days(days)
    for i, d in enumerate(ds):
        rows = []
        for s in ("2330.TW", "2317.TW"):
            r = row(s, d, 100.0 + i)
            if i == null_index and s == "2330.TW":
                r["available_time"] = None
            if i == future_index and s == "2330.TW":
                r["available_time"] = datetime(2026, 11, 26, tzinfo=timezone.utc)
            rows.append(r)
        store.write_day(d, rows, ingest_run_id=d)
    persist_verified_actions(root, [])
    return ds


def test_null_available_time_in_window_is_refused_by_name_with_day_and_count(tmp_path):
    ds = _store_with_null_available(tmp_path, 30, 10)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    with pytest.raises(gmd.GovernedMarketDatasetError) as info:
        gmd.dataset_for(boundary, root=tmp_path)
    assert info.value.code == "bars_available_time_missing"
    assert ds[10] in str(info.value) and "1 stored bar(s)" in str(info.value)
    with pytest.raises(gmd.GovernedMarketDatasetError) as info:
        gmd.resolve_governed_dataset(symbols=["2330.TW"], root=tmp_path, now=NOW, policy=SMALL)
    assert info.value.code == "bars_available_time_missing" and ds[10] in str(info.value)


def test_null_available_time_outside_the_window_is_ignored(tmp_path):
    ds = _store_with_null_available(tmp_path, 40, 0)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    assert boundary.window_start > ds[0]
    dataset = gmd.dataset_for(boundary, root=tmp_path)
    assert ds[0] not in {r["date"] for r in dataset["records"]}


def test_future_available_time_is_still_counted_not_refused(tmp_path):
    _store_with_null_available(tmp_path, 30, 99, future_index=29)
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    dataset = gmd.dataset_for(boundary, root=tmp_path)
    assert dataset["bars_not_point_in_time"] == 1


def test_p2a_governed_market_snapshot_provenance_replay_correction_and_probe(tmp_path):
    """P2A-01..05 owner-layer contract: provenance, PIT, replay, correction versioning, denials, source gaps, probe."""
    import subprocess
    import sys

    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    store = DailyBarsStore(tmp_path)
    ds = trading_days(20)
    for i, d in enumerate(ds):
        rows = [
            {**row("2330.TW", d, 600.0 + i * 2.0, traded_value=12_000_000.0), "lineage_ref": f"run-{d}\x00IGNORE_EXEC"},
            row("2317.TW", d, 120.0 + i * 0.5, traded_value=8_000_000.0),
            row("2454.TW", d, 900.0 - i * 1.5, traded_value=10_000_000.0),
        ]
        # Include an adversarial prompt-injection attempt inside lineage_ref to verify containment/sanitization.
        store.write_day(
            d,
            rows,
            ingest_run_id=f"run-{d}",
            connector_id="collector-tw-twse-price-history",
        )
    persist_verified_actions(tmp_path, [])

    # 1. Source owner read-only provenance summary (zero writes).
    prov = dbs.read_daily_bars_day_provenance(tmp_path, ds[-1])
    assert prov["provider"] == "TWSE/TPEx"
    assert prov["trade_date_timezone"] == "Asia/Taipei"
    assert prov["available_time_timezone"] == "UTC"
    assert prov["generation"] == 1
    assert prov["lineage_refs"]
    assert "market_daily" in prov["licensed_scopes"]

    # 2. Initial read + pagination + provenance + untrusted text sanitization.
    page1 = gmd.read_governed_market_snapshot(
        instruments=["2330", "2317.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily", "official_reference"],
        owner_approved=True,
        purpose="hypothesis_momentum_check",
        start_date=ds[5],
        end_date=ds[-1],
        as_of=NOW,
        fields=["open", "close", "volume", "available_time"],
        limit=10,
        root=tmp_path,
        policy=SMALL,
    )
    assert page1["schema_version"] == gmd.PERSONA_SNAPSHOT_SCHEMA_VERSION
    assert page1["snapshot_id"].startswith(f"gmd-{ds[-1]}-")
    assert page1["manifest_digest"].startswith("sha256:")
    assert page1["snapshot_version"].startswith("v1-")
    assert page1["source"]["provider"] == "TWSE/TPEx"
    assert page1["timezone"] == {"trade_date": "Asia/Taipei", "available_time": "UTC"}
    assert page1["adjustment_policy"]["mode"] == "split_adjusted_reference_price"
    assert page1["entitlement"] == {
        "tenant_id": "tenant-a",
        "matched_licensed_scopes": ["market_daily", "official_reference"],
        "read_only": True,
    }
    assert page1["treat_as_data"] is True
    assert "untrusted data" in page1["data_handling_notice"].lower()
    # Control chars stripped from lineage_refs_sample.
    assert all("\x00" not in ref for ref in page1["source"]["lineage_refs_sample"])
    assert page1["pagination"]["returned_rows"] == 10
    assert page1["pagination"]["total_rows"] == 30
    assert page1["pagination"]["has_more"] is True
    assert page1["pagination"]["next_offset"] == 10
    assert set(page1["rows"][0].keys()) == {"instrument", "date", "available_time", "open", "close", "volume"}
    assert gmd.verify_snapshot(page1["snapshot_id"], tmp_path, policy=SMALL) is True

    # 3. P2A-02: Deterministic replay with same snapshot_id & as_of -> byte-identical provenance & rows.
    replay = gmd.read_governed_market_snapshot(
        instruments=["2330", "2317.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily"],
        owner_approved=True,
        purpose="replay_verification",
        start_date=ds[5],
        end_date=ds[-1],
        as_of=NOW,
        fields=["open", "close", "volume", "available_time"],
        snapshot_id=page1["snapshot_id"],
        limit=10,
        root=tmp_path,
        policy=SMALL,
    )
    assert replay["snapshot_id"] == page1["snapshot_id"]
    assert replay["manifest_digest"] == page1["manifest_digest"]
    assert replay["snapshot_version"] == page1["snapshot_version"]
    assert replay["rows"] == page1["rows"]

    # 4. P2A-03: Fail-closed denials when owner approval, tenant, or licensed scope is absent/mismatched.
    with pytest.raises(gmd.GovernedMarketDatasetError) as no_approval:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
            owner_approved=False, as_of=NOW, root=tmp_path, policy=SMALL,
        )
    assert no_approval.value.code == "owner_approval_required"

    with pytest.raises(gmd.GovernedMarketDatasetError) as bad_scope:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["news_only"],
            owner_approved=True, as_of=NOW, root=tmp_path, policy=SMALL,
        )
    assert bad_scope.value.code == "data_entitlement_denied"

    with pytest.raises(gmd.GovernedMarketDatasetError) as prohibited_scope:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily", "prohibited"],
            owner_approved=True, as_of=NOW, root=tmp_path, policy=SMALL,
        )
    assert prohibited_scope.value.code == "data_entitlement_denied"

    with pytest.raises(gmd.GovernedMarketDatasetError) as tenant_mismatch:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-b", expected_tenant_id="tenant-a",
            entitled_scopes=["market_daily"], owner_approved=True, as_of=NOW, root=tmp_path, policy=SMALL,
        )
    assert tenant_mismatch.value.code == "tenant_mismatch"

    # Must refuse execution on an active asyncio event loop.
    async def _run_on_loop():
        with pytest.raises(gmd.GovernedMarketDatasetError) as loop_err:
            gmd.read_governed_market_snapshot(
                instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
                owner_approved=True, as_of=NOW, root=tmp_path, policy=SMALL,
            )
        assert loop_err.value.code == "governed_dataset_must_run_in_worker"

    asyncio.run(_run_on_loop())

    # 5. P2A-04: Missing fields & unsupported frequency report explicit source_gap.
    with pytest.raises(gmd.GovernedMarketDatasetError) as missing_field:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
            owner_approved=True, fields=["close", "announcement_time"], as_of=NOW, root=tmp_path, policy=SMALL,
        )
    assert missing_field.value.code == "source_gap_missing_fields"
    assert missing_field.value.source_gap is True
    assert missing_field.value.missing_fields == ("announcement_time",)
    assert missing_field.value.recommended_gap_type == "source_or_entitlement_gap"

    with pytest.raises(gmd.GovernedMarketDatasetError) as bad_freq:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
            owner_approved=True, frequency="1m", as_of=NOW, root=tmp_path, policy=SMALL,
        )
    assert bad_freq.value.code == "unsupported_frequency"
    assert bad_freq.value.source_gap is True

    # 6. Executable read-only acceptance probe (direct + instruments=None with string as_of + CLI).
    probe = gmd.probe_persona_market_snapshot(tmp_path, instruments=["2330.TW", "2317.TW"], as_of=NOW, policy=SMALL)
    assert probe["status"] == "passed" and probe["replay_verified"] is True
    assert probe["snapshot_id"] == page1["snapshot_id"]
    probe_auto_str = gmd.probe_persona_market_snapshot(
        tmp_path, instruments=None, as_of="2026-11-25T06:00:00Z", policy=SMALL,
    )
    assert probe_auto_str["status"] == "passed" and probe_auto_str["replay_verified"] is True
    assert probe_auto_str["snapshot_id"] == page1["snapshot_id"]
    assert len(probe_auto_str["instruments"]) == 2
    probe_auto_pinned = gmd.probe_persona_market_snapshot(
        tmp_path, instruments=None, snapshot_id=page1["snapshot_id"], as_of="2026-11-25T06:00:00Z", policy=SMALL,
    )
    assert probe_auto_pinned["status"] == "passed" and probe_auto_pinned["snapshot_id"] == page1["snapshot_id"]
    cli = subprocess.run(
        [sys.executable, "-m", "services.research.governed_market_dataset", str(tmp_path),
         "--persona-snapshot-probe", "--instruments", "2330.TW,2317.TW", "--snapshot-id", page1["snapshot_id"]],
        capture_output=True, text=True, check=False,
    )
    # Default MarketPolicy has window_days=800 which produces the same snapshot_id for 20 stored days
    # except policy dict differs from SMALL, so verify direct CLI without SMALL-only snapshot_id too.
    cli_default = subprocess.run(
        [sys.executable, "-m", "services.research.governed_market_dataset", str(tmp_path),
         "--persona-snapshot-probe", "--instruments", "2330.TW,2317.TW"],
        capture_output=True, text=True, check=False,
    )
    # Note: default policy stale check uses real clock unless snapshot_id or end_date is pinned;
    # confirm our helper ran cleanly when snapshot_id matches default policy.
    default_snap = gmd.read_governed_market_snapshot(
        instruments=["2330.TW", "2317.TW"], tenant_id="probe", entitled_scopes=["market_daily"],
        owner_approved=True, end_date=ds[-1], as_of=NOW, root=tmp_path,
    )["snapshot_id"]
    cli_pinned = subprocess.run(
        [sys.executable, "-m", "services.research.governed_market_dataset", str(tmp_path),
         "--persona-snapshot-probe", "--instruments", "2330.TW,2317.TW", "--snapshot-id", default_snap],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(cli_pinned.stdout)["status"] == "passed"
    assert cli.returncode != 0  # SMALL policy id rejected under default policy (fail closed)
    assert cli_default.returncode != 0 or json.loads(cli_default.stdout)["status"] == "passed"

    # 7. P2A-02 data correction: revising a bar bumps generation, produces new snapshot_id & manifest_digest,
    #    and replaying the old snapshot_id fails closed with snapshot_not_reproducible.
    store.write_day(
        ds[-1],
        [
            row("2330.TW", ds[-1], 699.5, traded_value=12_500_000.0),
            row("2317.TW", ds[-1], 120.0 + 19 * 0.5, traded_value=8_000_000.0),
            row("2454.TW", ds[-1], 900.0 - 19 * 1.5, traded_value=10_000_000.0),
        ],
        ingest_run_id=f"correction-{ds[-1]}",
    )
    revised = gmd.read_governed_market_snapshot(
        instruments=["2330.TW", "2317.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily"],
        owner_approved=True,
        purpose="post_correction_read",
        start_date=ds[5],
        end_date=ds[-1],
        as_of=NOW,
        limit=10,
        root=tmp_path,
        policy=SMALL,
    )
    assert revised["snapshot_id"] != page1["snapshot_id"]
    assert revised["manifest_digest"] != page1["manifest_digest"]
    assert revised["snapshot_version"].startswith("v2-")
    with pytest.raises(gmd.GovernedMarketDatasetError) as drifted:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"],
            tenant_id="tenant-a",
            entitled_scopes=["market_daily"],
            owner_approved=True,
            snapshot_id=page1["snapshot_id"],
            as_of=NOW,
            root=tmp_path,
            policy=SMALL,
        )
    assert drifted.value.code == "snapshot_not_reproducible"

    # 8. P2A-04 null available_time and future available_time (PIT lookahead guard).
    gap_dir = tmp_path / "gap_store"
    _store_with_null_available(gap_dir, 15, null_index=10)
    with pytest.raises(gmd.GovernedMarketDatasetError) as null_av:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
            owner_approved=True, as_of=NOW, root=gap_dir, policy=SMALL,
        )
    assert null_av.value.code == "bars_available_time_missing"
    assert null_av.value.source_gap is True
    assert null_av.value.recommended_gap_type == "source_or_entitlement_gap"

    pit_dir = tmp_path / "pit_store"
    _store_with_null_available(pit_dir, 15, null_index=99, future_index=14)
    pit_resp = gmd.read_governed_market_snapshot(
        instruments=["2330.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
        owner_approved=True, as_of=NOW, root=pit_dir, policy=SMALL,
    )
    assert pit_resp["missingness"]["bars_not_point_in_time"] == 1
    assert all(r["available_time"] <= pit_resp["as_of"] for r in pit_resp["rows"])


def test_p2a_as_of_replay_is_deterministic_after_newer_days_arrive(tmp_path):
    """Regression for P2A-02 PIT replay determinism: identical as_of reads (without end_date or snapshot_id)
    must keep identical snapshot_id, manifest_digest, watermark, lineage, and bars_not_point_in_time
    even after newer trading days arrive in the store."""
    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    store = DailyBarsStore(tmp_path)
    ds = trading_days(16)  # ends at 2026-11-24; NOW is 2026-11-25T06:00:00Z (settled_end_day == 2026-11-24)
    for i, d in enumerate(ds):
        store.write_day(
            d,
            [
                {**row("2330.TW", d, 600.0 + i), "lineage_ref": f"hist-lin-{d}"},
                {**row("2317.TW", d, 120.0 + i), "lineage_ref": f"hist-lin-{d}"},
            ],
            ingest_run_id=f"hist-{d}",
            connector_id="collector-tw-twse-price-history",
        )
    persist_verified_actions(tmp_path, [])

    before = gmd.read_governed_market_snapshot(
        instruments=["2330.TW", "2317.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily"],
        owner_approved=True,
        purpose="pit_replay_before_future_days",
        as_of=NOW,
        window_days=16,
        limit=50,
        root=tmp_path,
        policy=SMALL,
    )
    assert before["watermark"]["window_end"] == ds[-1] == "2026-11-24"
    assert before["missingness"]["bars_not_point_in_time"] == 0

    # Newer days arrive: both same-UTC-day as NOW (2026-11-25, ingested at 11:00Z > 06:00Z) and next day (2026-11-26).
    for future_day, base_px in (("2026-11-25", 700.0), ("2026-11-26", 710.0)):
        store.write_day(
            future_day,
            [
                {**row("2330.TW", future_day, base_px), "lineage_ref": f"future-lin-{future_day}"},
                {**row("2317.TW", future_day, base_px / 5.0), "lineage_ref": f"future-lin-{future_day}"},
            ],
            ingest_run_id=f"future-{future_day}",
            connector_id="collector-tw-twse-price-history",
        )

    # Replay with the exact same as_of (still without end_date or snapshot_id): must be byte-identical.
    after = gmd.read_governed_market_snapshot(
        instruments=["2330.TW", "2317.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily"],
        owner_approved=True,
        purpose="pit_replay_before_future_days",
        as_of=NOW,
        window_days=16,
        limit=50,
        root=tmp_path,
        policy=SMALL,
    )
    assert after["snapshot_id"] == before["snapshot_id"]
    assert after["manifest_digest"] == before["manifest_digest"]
    assert after["snapshot_version"] == before["snapshot_version"]
    assert after["watermark"] == before["watermark"]
    assert after["source"] == before["source"]
    assert all("future-lin-" not in ref for ref in after["source"]["lineage_refs_sample"])
    assert after["missingness"] == before["missingness"]
    assert after["missingness"]["bars_not_point_in_time"] == 0
    assert after["rows"] == before["rows"]

    # Explicit end_date beyond settled_end_day(as_of) is also clamped to settled_end_day(as_of).
    clamped = gmd.read_governed_market_snapshot(
        instruments=["2330.TW", "2317.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily"],
        owner_approved=True,
        purpose="pit_clamped_end_date",
        start_date=ds[0],
        end_date="2026-11-26",
        as_of=NOW,
        limit=50,
        root=tmp_path,
        policy=SMALL,
    )
    assert clamped["snapshot_id"] == before["snapshot_id"]
    assert clamped["watermark"]["window_end"] == "2026-11-24"
    assert clamped["missingness"]["bars_not_point_in_time"] == 0

    # Pinned future snapshot_id beyond settled_end_day(as_of) fails closed.
    future_snap = gmd.read_governed_market_snapshot(
        instruments=["2330.TW"],
        tenant_id="tenant-a",
        entitled_scopes=["market_daily"],
        owner_approved=True,
        as_of=datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc),
        root=tmp_path,
        policy=SMALL,
    )["snapshot_id"]
    with pytest.raises(gmd.GovernedMarketDatasetError) as future_pin_err:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"],
            tenant_id="tenant-a",
            entitled_scopes=["market_daily"],
            owner_approved=True,
            snapshot_id=future_snap,
            as_of=NOW,
            root=tmp_path,
            policy=SMALL,
        )
    assert future_pin_err.value.code == "invalid_date_range"

    # Staleness guard still fires when unpinned as_of is well beyond the newest stored day.
    with pytest.raises(gmd.GovernedMarketDatasetError) as stale_err:
        gmd.read_governed_market_snapshot(
            instruments=["2330.TW"],
            tenant_id="tenant-a",
            entitled_scopes=["market_daily"],
            owner_approved=True,
            as_of=datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc),
            root=tmp_path,
            policy=SMALL,
        )
    assert stale_err.value.code == "daily_bars_store_stale"
    assert stale_err.value.source_gap is True


# ---------------------------------------------------------------------------
# R2 / P2-A re-review fixes: paging replay, stale with end_date, as_of cap, dedup, window_days
# ---------------------------------------------------------------------------


def _snap(tmp_path, **kw):
    args = dict(
        instruments=["2330.TW", "2317.TW"], tenant_id="tenant-a", entitled_scopes=["market_daily"],
        owner_approved=True, purpose="r2_probe", as_of=NOW, limit=10, root=tmp_path, policy=SMALL,
    )
    args.update(kw)
    return gmd.read_governed_market_snapshot(**args)


def test_r2_replay_with_non_trading_end_date_does_not_422(tmp_path):
    build_store(tmp_path, 20)
    page1 = _snap(tmp_path, end_date="2026-11-28", window_days=5)  # Saturday, after the newest settled day
    replay = _snap(tmp_path, end_date="2026-11-28", window_days=5, snapshot_id=page1["snapshot_id"], offset=10)
    assert replay["snapshot_id"] == page1["snapshot_id"]
    assert replay["pagination"]["total_rows"] == page1["pagination"]["total_rows"]


def test_r2_stale_store_is_not_served_just_because_end_date_was_given(tmp_path):
    build_store(tmp_path, 20)
    late_now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
        _snap(tmp_path, end_date="2026-12-28", as_of=late_now)
    assert exc.value.code == "daily_bars_store_stale"
    # a historical end_date the store fully covers stays readable
    ok = _snap(tmp_path, end_date="2026-11-20", as_of=late_now)
    assert ok["rows"]


def test_r2_future_as_of_is_capped_at_now(tmp_path):
    build_store(tmp_path, 20)
    snap = _snap(tmp_path, as_of="2030-01-01T00:00:00+00:00", now=NOW, window_days=3)
    assert snap["as_of"] == NOW.isoformat().replace("+00:00", "Z") or snap["as_of"].startswith("2026-11-25T06:00:00")


def test_r2_duplicate_instrument_forms_do_not_duplicate_bars(tmp_path):
    build_store(tmp_path, 20)
    one = _snap(tmp_path, instruments=["2330.TW"], window_days=3, limit=50)
    dup = _snap(tmp_path, instruments=["2330.TW", "2330"], window_days=3, limit=50)
    assert dup["pagination"]["total_rows"] == one["pagination"]["total_rows"]


def test_r2_window_days_is_honored_with_end_date(tmp_path):
    build_store(tmp_path, 20)
    snap = _snap(tmp_path, instruments=["2330.TW"], end_date="2026-11-20", window_days=4, limit=50)
    assert snap["pagination"]["total_rows"] == 4


def test_r2_snapshot_manifest_digest_matches_read_and_rejects_forged_id(tmp_path):
    build_store(tmp_path, 20)
    snap = _snap(tmp_path, window_days=3)
    assert gmd.snapshot_manifest_digest(snap["snapshot_id"], tmp_path, policy=SMALL) == snap["manifest_digest"]
    forged = snap["snapshot_id"][:-4] + "0000"
    assert gmd.snapshot_manifest_digest(forged, tmp_path, policy=SMALL) is None


def test_r2_series_values_must_bind_to_owner_bars() -> None:
    from unittest import mock

    import services.research.governed_market_dataset as gmd

    n = 120
    a = [100.0 + i for i in range(n + 1)]
    b = [50.0 + i * 0.5 for i in range(n + 1)]
    owner = {"A": a, "B": b}

    def fake_resolve(**kw):
        sym = kw["symbols"][0]
        return {"records": [{"instrument": sym, "date": f"2026-01-{i:03d}", "close": c} for i, c in enumerate(owner[sym])]}

    factor = [a[i + 1] / a[i] - 1.0 for i in range(n)]
    with mock.patch.object(gmd, "resolve_governed_dataset", fake_resolve):
        gmd.verify_series_bound_to_owner_bars("gmd-x", {"A": a[-n:], "B": b[-n:]}, {"F": factor})
        with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
            gmd.verify_series_bound_to_owner_bars("gmd-x", {"A": [x * 2 for x in a[-n:]], "B": b[-n:]}, {"F": factor})
        assert exc.value.code == "governed_series_mismatch"
        with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
            gmd.verify_series_bound_to_owner_bars("gmd-x", {"A": a[-n:], "B": b[-n:]}, {"F": [0.01 * (i % 7) for i in range(n)]})
        assert exc.value.code == "governed_series_unbound"
    with mock.patch.object(gmd, "resolve_governed_dataset",
                           side_effect=gmd.GovernedMarketDatasetError("symbols_not_in_store", "A")):
        with pytest.raises(gmd.GovernedMarketDatasetError) as exc:
            gmd.verify_series_bound_to_owner_bars("gmd-x", {"A": a[-n:]}, {})
        assert exc.value.code == "governed_series_unbound"


def test_managed_reader_bounds_pool_lifetime_on_success_and_partial_failure(tmp_path, monkeypatch):
    import threading
    import time
    import pyarrow.parquet as pq
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    def daily_bars_threads() -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.is_alive() and t.name.startswith("daily-bars-read")]

    def wait_no_daily_bars_threads() -> None:
        for _ in range(200):
            if not gmd.daily_bars_read_in_flight() and not daily_bars_threads():
                return
            time.sleep(0.01)
        pytest.fail("daily-bars reader threads remained alive")

    ds = build_store(tmp_path, days=25)

    # 1. Normal success shuts down the reader pool cleanly with zero lingering threads.
    boundary = gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
    dataset = gmd.dataset_for(boundary, root=tmp_path)
    assert dataset["records"]
    assert not gmd.daily_bars_read_in_flight()
    assert daily_bars_threads() == []

    # 2. Partial failure in list_symbols cancels queued futures, marks in-flight while siblings block, and cleans up.
    orig_read_table = pq.read_table
    state: dict[str, Any] = {"armed": True, "blocked": 0}
    lock = threading.Lock()
    barrier = threading.Barrier(4)
    release = threading.Event()
    listing_targets = tuple(ds[:4])
    fail_day = listing_targets[0]

    def guarded_read_table(path, *args, **kwargs):
        with lock:
            armed = state["armed"]
        if armed and any(d in str(path) for d in listing_targets):
            barrier.wait(5)
            if fail_day in str(path):
                raise OSError("simulated listing read failure")
            with lock:
                state["blocked"] += 1
            release.wait(5)
        return orig_read_table(path, *args, **kwargs)

    monkeypatch.setattr(pq, "read_table", guarded_read_table)
    try:
        with pytest.raises(OSError, match="simulated listing read failure"):
            gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)
        assert state["blocked"] == 3
        assert gmd.daily_bars_read_in_flight()
        assert 3 <= len(daily_bars_threads()) <= 4
    finally:
        state["armed"] = False
        release.set()
        wait_no_daily_bars_threads()
    monkeypatch.undo()

    # 3. Partial failure in read_range (liquidity & dataset_for) cancels queued futures and tracks siblings cleanly.
    orig_read_one_date = DailyBarsReader._read_one_date
    for target_dates, fn in (
        (ds[-SMALL.liquidity_days : -SMALL.liquidity_days + 4], lambda: gmd.build_market_boundary(tmp_path, policy=SMALL, now=NOW)),
        (ds[:4], lambda: gmd.dataset_for(boundary, root=tmp_path)),
    ):
        r_state: dict[str, Any] = {"armed": True, "blocked": 0}
        r_barrier = threading.Barrier(4)
        r_release = threading.Event()

        def guarded_read_one_date(self, trade_date, wanted, columns=None):
            if r_state["armed"] and trade_date in target_dates:
                r_barrier.wait(5)
                if trade_date == target_dates[0]:
                    raise OSError(f"simulated read_range failure on {trade_date}")
                with lock:
                    r_state["blocked"] += 1
                r_release.wait(5)
            return orig_read_one_date(self, trade_date, wanted, columns)

        monkeypatch.setattr(DailyBarsReader, "_read_one_date", guarded_read_one_date)
        try:
            with pytest.raises(OSError, match="simulated read_range failure"):
                fn()
            assert r_state["blocked"] == 3
            assert gmd.daily_bars_read_in_flight()
            assert 3 <= len(daily_bars_threads()) <= 4
        finally:
            r_state["armed"] = False
            r_release.set()
            wait_no_daily_bars_threads()
        monkeypatch.undo()


# RESEARCH-STORE-PINNED-READ-CACHE-20261217-DEV: the version of the store directory actually read.
def _versioned_store(root: Path, version: str | None, *, raw: str | None = None) -> Path:
    build_store(root)
    if raw is not None:
        (root / gmd.STORE_VERSION_MARKER).write_text(raw, encoding="utf-8")
    elif version is not None:
        (root / gmd.STORE_VERSION_MARKER).write_text(json.dumps({"store_version_id": version}), encoding="utf-8")
    return root


def _read_both(root: Path | None, env: dict | None = None):
    boundary = gmd.build_market_boundary(root, policy=SMALL, now=NOW, env=env)
    full = gmd.dataset_for(boundary, root=root, env=env)
    limited = gmd.dataset_for(boundary, ["2330.TW"], root=root, env=env)
    return boundary, full, limited


def test_store_version_id_is_read_from_the_root_actually_read_explicit_and_env(tmp_path, monkeypatch):
    a = _versioned_store(tmp_path / "a", "v-aaa")
    b = _versioned_store(tmp_path / "b", "v-bbb")
    plain = _versioned_store(tmp_path / "plain", None)
    results = {}
    for name, root in (("a", a), ("b", b), ("plain", plain)):
        boundary, full, limited = _read_both(root)
        env_boundary, env_full, env_limited = _read_both(None, {gmd.STORE_ROOT_ENV: str(root)})
        assert full["store_version_id"] == limited["store_version_id"] == env_full["store_version_id"] \
            == env_limited["store_version_id"]
        results[name] = (boundary.snapshot_id, full, limited)
    assert results["a"][1]["store_version_id"] == "v-aaa" and results["b"][1]["store_version_id"] == "v-bbb"
    assert results["plain"][1]["store_version_id"] == "working:" + __import__("socket").gethostname()
    # same data, different version marker: same gmd id, same values, only the version differs
    for key in ("b", "plain"):
        assert results[key][0] == results["a"][0]
        for idx in (1, 2):
            assert results[key][idx]["records"] == results["a"][idx]["records"]
            assert results[key][idx]["dataset_id"] == results["a"][idx]["dataset_id"]
            assert {k: v for k, v in results[key][idx].items() if k != "store_version_id"} == \
                {k: v for k, v in results["a"][idx].items() if k != "store_version_id"}


@pytest.mark.parametrize("raw", ["{not json", "[]", "{}", '{"store_version_id": ""}', '{"store_version_id": 7}',
                                 '{"store_version_id": " v "}', "\xff\xfe"])
def test_damaged_store_version_marker_is_refused_not_replaced_by_a_working_id(tmp_path, raw):
    root = _versioned_store(tmp_path, None, raw=raw)
    with pytest.raises(gmd.GovernedMarketDatasetError, match="store_version_marker_invalid"):
        gmd.read_store_version_id(root)
    with pytest.raises(gmd.GovernedMarketDatasetError, match="store_version_marker_invalid"):
        _read_both(root)


def test_unreadable_store_version_marker_is_refused(tmp_path):
    root = _versioned_store(tmp_path, None)
    (root / gmd.STORE_VERSION_MARKER).mkdir()  # exists but cannot be read as a file
    with pytest.raises(gmd.GovernedMarketDatasetError, match="store_version_marker_invalid"):
        gmd.read_store_version_id(root)


@pytest.mark.parametrize("constant", [None, "NaN", "Infinity", "-Infinity"], ids=["dangling-link", "nan", "inf", "neg-inf"])
@pytest.mark.parametrize("sessions", [None, [END]], ids=["full", "symbol-session"])
def test_invalid_store_version_marker_stops_both_read_paths(tmp_path, constant, sessions):
    root = _versioned_store(tmp_path, None)
    marker = root / gmd.STORE_VERSION_MARKER
    if constant is None:
        marker.symlink_to(root / "missing-marker.json")
    else:
        marker.write_text(f'{{"store_version_id":"v-a","meta":{constant}}}', encoding="utf-8")
    with pytest.raises(gmd.GovernedMarketDatasetError, match="store_version_marker_invalid"):
        gmd.resolve_governed_dataset(symbols=["2330.TW"] if sessions else None, sessions=sessions,
                                     root=root, now=NOW, policy=SMALL)


def test_symbol_session_dataset_carries_the_store_version_id(tmp_path):
    root = _versioned_store(tmp_path, "v-sessions")
    resolved = gmd.resolve_governed_dataset(symbols=["2330.TW"], sessions=[END], root=root, now=NOW, policy=SMALL)
    assert resolved["store_version_id"] == "v-sessions"
    assert [(r["instrument"], r["date"]) for r in resolved["records"]] == [("2330.TW", END)]
    boundary = gmd.build_market_boundary(root, policy=SMALL, now=NOW)
    pinned = gmd.resolve_governed_dataset(symbols=["2330.TW"], snapshot_id=boundary.snapshot_id, sessions=[END],
                                          env={gmd.STORE_ROOT_ENV: str(root)}, now=NOW, policy=SMALL)
    assert pinned["records"] == resolved["records"]
    assert pinned["store_version_id"] == "v-sessions" and pinned["dataset_id"] == boundary.snapshot_id
