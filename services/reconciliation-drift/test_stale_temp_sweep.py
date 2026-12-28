"""Stale temp sweep for reconciliation-drift JSON stores (RC3)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVICE_DIR.parents[1]
HEX = "0123456789abcdef0123456789abcdef"


def _load(name: str):
    for entry in (str(SERVICE_DIR), str(REPO_ROOT)):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    spec = importlib.util.spec_from_file_location(f"rd_stale_{name}", SERVICE_DIR / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load("store")
consumer_mod = _load("consumer")
listener_mod = _load("incident_listener")


def _leftover(path: Path, name: str, *, older: bool, age_seconds: float | None = None) -> Path:
    import time

    temp = path.with_name(name)
    temp.write_text("partial")
    if age_seconds is not None:
        ns = time.time_ns() - int(age_seconds * 10**9)
    else:
        base = path.stat().st_mtime_ns
        ns = base - 10**9 if older else base + 10**9
    os.utime(temp, ns=(ns, ns))
    return temp


def _files(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir() if not p.name.endswith(".lock")}


def _json_store(tmp_path):
    s = store_mod.ReconciliationDriftStore(tmp_path)
    return s.evaluations_path, s, lambda s: s.put_evaluation({"evaluation_id": "e1"})


def _consumer_write(state):
    with state._locked():
        state._write_locked()


def _consumer_state(tmp_path):
    path = tmp_path / "consumer-state.json"
    def make():
        return consumer_mod.ConsumerWorkerState(path)
    return path, make, _consumer_write


def _listener_state(tmp_path):
    path = tmp_path / "listener-state.json"
    def make():
        return listener_mod.IncidentListenerState(path)
    return path, make, lambda s: s.save()


def _cases(tmp_path):
    p1, s1, w1 = _json_store(tmp_path)
    return [
        (p1, lambda: store_mod.ReconciliationDriftStore(tmp_path), w1),
        _consumer_state(tmp_path),
        _listener_state(tmp_path),
    ]


def test_killed_write_then_restart_leaves_one_real_file_and_no_temp(tmp_path):
    for path, make, write in _cases(tmp_path):
        write(make())
        age_seconds = 48 * 3600 if path.name == "drift_evaluations.json" else None
        leftovers = [
            _leftover(path, f".{path.name}.{HEX}.tmp", older=True, age_seconds=age_seconds),
            _leftover(path, f".{path.name}.4242.{HEX}.tmp", older=True, age_seconds=age_seconds),
            _leftover(path, f"{path.name}.tmp", older=True, age_seconds=age_seconds),
        ]
        write(make())  # restart + first write
        assert not any(p.exists() for p in leftovers)
        assert path.exists()
    assert not [n for n in _files(tmp_path) if n.endswith(".tmp")]


def test_newer_temp_and_foreign_files_are_kept(tmp_path):
    for path, make, write in _cases(tmp_path):
        write(make())
        newer = _leftover(path, f".{path.name}.{HEX}.tmp", older=False)
        foreign = _leftover(path, f".other-{path.name}.{HEX}.tmp", older=True)
        similar = _leftover(path, f"{path.name}.bak", older=True)
        link_target = tmp_path / f"target-{path.name}"
        link_target.write_text("keep")
        link = tmp_path / f"{path.name}.{'e' * 32}.tmp"
        link.symlink_to(link_target)
        write(make())
        assert newer.exists() and foreign.exists() and similar.exists()
        assert link.is_symlink() and link_target.read_text() == "keep"
        assert path.exists()


def test_concurrent_writers_are_never_broken(tmp_path):
    for path, make, write in _cases(tmp_path):
        states = [make() for _ in range(4)]
        errors: list[BaseException] = []

        def work(state):
            try:
                for _ in range(10):
                    write(state)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(s,)) for s in states]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        json.loads(path.read_text())
        assert not [n for n in _files(tmp_path) if n.startswith(path.name) and n.endswith(".tmp")]


def test_local_sweep_requires_exact_owner_age_and_exclusive_writer_lock(tmp_path, monkeypatch):
    import fcntl
    import time
    from scripts.measure_hosted_storage import sweep_local_temp

    now = 1_797_811_200 * 10**9
    monkeypatch.setattr(time, "time_ns", lambda: now)
    day = 86400 * 10**9
    ledger = "rb-d16978f8faaa402090d9f8d3fb04936d-05e2ae7da5a3.json"
    book = ledger + ".lifecycle-outbox.json.member-books.json"
    for directory, name, lock, token in (
        ("paper-performance", book, book + ".lock", HEX),
        ("incidents", "incidents.json", ".incidents.json.lock", HEX),
        ("reconciliation-drift", "work_claims.json", ".work_claims.json.lock", "w1_r3t5y"),
        ("evolution", "decisions.json", ".decisions.json.lock", "v7_4rt63"),
        ("governance", "freeze_orders.json", ".freeze_orders.json.flock", HEX),
    ):
        root = tmp_path / directory
        root.mkdir()
        target = root / name
        target.write_text("{}")
        temp = root / f".{name}.{token}.tmp"
        temp.write_text("partial")
        os.utime(temp, ns=(now - 2 * day,) * 2)
        os.utime(target, ns=(now - day,) * 2)

        def check():
            return sweep_local_temp(target, temp.name, apply=True)

        assert check() == "busy_or_unavailable"  # no owner lock
        with (root / lock).open("w") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            assert check() == "busy_or_unavailable"
        os.utime(temp, ns=(now - day,) * 2)
        assert check() == "recent"
        os.utime(temp, ns=(now - 2 * day,) * 2)
        os.utime(target, ns=(now - 3 * day,) * 2)
        assert check() == "possible_recovery"
        os.utime(target, ns=(now - day,) * 2)
        assert sweep_local_temp(target, temp.name) == "eligible"
        assert temp.read_text() == "partial"
        assert sweep_local_temp(target, "../" + temp.name, apply=True) == "unknown_sibling"
        assert sweep_local_temp(root / "unknown.json", temp.name, apply=True) == "unknown_owner"
        with temp.open("r") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX)
            assert check() == "busy_or_unavailable"
        assert check() == "removed"
        assert not temp.exists() and target.read_text() == "{}"
        temp.symlink_to(target)
        assert check() == "unsafe_identity" and temp.is_symlink()
    for name in (ledger, ledger + ".lifecycle-outbox.json", "paper-account-123.json"):
        target = tmp_path / "paper-performance" / name
        assert sweep_local_temp(target, name + ".tmp", apply=True) == "unknown_owner"


def test_reconciliation_writer_never_truncates_a_retained_temp_or_link(tmp_path):
    store = store_mod.ReconciliationDriftStore(tmp_path)
    target = store.work_claims_path
    temp = target.with_name(target.name + ".tmp")
    temp.write_text("possible recovery")
    with store._locked(target):
        store._write_map_locked(target, {"a": {}})
    assert temp.read_text() == "possible recovery"
    temp.unlink()
    temp.symlink_to(target)
    with store._locked(target):
        store._write_map_locked(target, {"b": {}})
    assert temp.is_symlink()
    assert json.loads(target.read_text()) == {"b": {}}


def test_reconciliation_drift_reclaims_old_corrupt_and_identical_newer_temps(tmp_path):
    import time

    now_ns = time.time_ns()
    day_ns = 86400 * 10**9
    evals = tmp_path / "drift_evaluations.json"
    evals.write_text('{"e1": {"evaluation_id": "e1"}}', encoding="utf-8")
    os.utime(evals, ns=(now_ns - 3 * day_ns, now_ns - 3 * day_ns))

    # >24h truncated newer temp (simulates OOM/kill mid-dump) -> removed
    corrupt_old = tmp_path / ".drift_evaluations.json.g_lev0lp.tmp"
    corrupt_old.write_text('{"e1": {"evaluation_id": "e1"', encoding="utf-8")
    os.utime(corrupt_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

    # >24h byte-identical newer temp -> removed
    identical_old = tmp_path / ".drift_evaluations.json.abcd1234.tmp"
    identical_old.write_text('{"e1": {"evaluation_id": "e1"}}', encoding="utf-8")
    os.utime(identical_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

    # <=24h partial temp -> kept
    recent_partial = tmp_path / ".drift_evaluations.json.w1_r3t5y.tmp"
    recent_partial.write_text('{"e2": ', encoding="utf-8")
    os.utime(recent_partial, ns=(now_ns - 3600 * 10**9, now_ns - 3600 * 10**9))

    # >24h valid differing JSON temp in JSON-mode store -> kept
    valid_diff_old = tmp_path / ".drift_evaluations.json.z1y2x3w4.tmp"
    valid_diff_old.write_text('{"e1": {"evaluation_id": "e1"}, "e2": {"evaluation_id": "e2"}}', encoding="utf-8")
    os.utime(valid_diff_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

    store_mod.ReconciliationDriftStore(tmp_path)
    assert not corrupt_old.exists()
    assert not identical_old.exists()
    assert recent_partial.exists()
    assert valid_diff_old.exists()
    assert evals.exists()


def test_postgres_store_reclaims_legacy_temp_only_when_corrupt_or_all_keys_verified(tmp_path):
    import time
    from unittest import mock

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __init__(self, records: dict[str, object], *, fail: bool = False):
            self._records = records
            self._fail = fail

        def execute(self, sql, params):
            if self._fail:
                raise RuntimeError("db unavailable")
            batch = params[0]
            assert "payload" in sql
            return _FakeCursor(
                [(rid, self._records[rid]) for rid in batch if rid in self._records]
            )

    class _FakeOwnerStore:
        table = "reconciliation_drift.drift_evaluations"

        def __init__(self, records: dict[str, object], *, fail: bool = False):
            self._conn = _FakeConn(records, fail=fail)

        def _use_conn(self, _conn):
            import contextlib

            return contextlib.nullcontext(self._conn)

    now_ns = time.time_ns()
    day_ns = 86400 * 10**9

    # Real JSON file intentionally absent (pure Postgres mode)
    corrupt_old = tmp_path / ".drift_evaluations.json.corrupt1.tmp"
    corrupt_old.write_text('{"e1": {"status": "ok"', encoding="utf-8")
    os.utime(corrupt_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

    verified_old = tmp_path / ".drift_evaluations.json.verif123.tmp"
    verified_old.write_text('{"e1": {"id": "e1"}, "e2": {"id": "e2"}}', encoding="utf-8")
    os.utime(verified_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

    missing_key_old = tmp_path / ".drift_evaluations.json.miss1234.tmp"
    missing_key_old.write_text('{"e1": {"id": "e1"}, "e3": {"id": "e3"}}', encoding="utf-8")
    os.utime(missing_key_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

    recent_verified = tmp_path / ".drift_evaluations.json.recent12.tmp"
    recent_verified.write_text('{"e1": {"id": "e1"}}', encoding="utf-8")
    os.utime(recent_verified, ns=(now_ns - 3600 * 10**9, now_ns - 3600 * 10**9))

    fake_owner = _FakeOwnerStore({"e1": {"id": "e1"}, "e2": {"id": "e2"}})
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=fake_owner):
        store_mod.PostgresReconciliationDriftStore(tmp_path, dsn="postgresql://unused")

    assert not corrupt_old.exists()
    assert not verified_old.exists()
    assert missing_key_old.exists()
    assert recent_verified.exists()

    # On DB error, valid temp MUST stay (fail closed)
    err_dir = tmp_path / "db_err"
    err_dir.mkdir()
    err_tmp = err_dir / ".drift_evaluations.json.err12345.tmp"
    err_tmp.write_text('{"e1": {"id": "e1"}}', encoding="utf-8")
    os.utime(err_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    with mock.patch.object(
        store_mod,
        "PostgresJsonOwnerStore",
        return_value=_FakeOwnerStore({"e1": {"id": "e1"}}, fail=True),
    ):
        store_mod.PostgresReconciliationDriftStore(err_dir, dsn="postgresql://unused")
    assert err_tmp.exists()


def test_postgres_store_keeps_legacy_temp_when_same_id_has_different_value(tmp_path):
    import contextlib
    import time
    from unittest import mock

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __init__(self, records: dict[str, object]):
            self._records = records
            self.query_count = 0

        def execute(self, sql, params):
            self.query_count += 1
            batch = params[0]
            return _FakeCursor(
                [(rid, self._records[rid]) for rid in batch if rid in self._records]
            )

    class _FakeOwnerStore:
        table = "reconciliation_drift.worker_states"

        def __init__(self, records: dict[str, object]):
            self._conn = _FakeConn(records)

        def _use_conn(self, _conn):
            return contextlib.nullcontext(self._conn)

    now_ns = time.time_ns()
    day_ns = 86400 * 10**9

    # 1. Codex repro: put_worker_state w cursor=11, aged 48h, no real file, PG has cursor=10
    diff_dir = tmp_path / "diff_cursor"
    diff_dir.mkdir()
    store_mod.ReconciliationDriftStore(diff_dir).put_worker_state({"state_id": "w", "cursor": 11})
    real_ws = diff_dir / "worker_states.json"
    diff_tmp = diff_dir / ".worker_states.json.12345678.tmp"
    real_ws.rename(diff_tmp)
    os.utime(diff_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    pg_stale = {"w": {"state_id": "w", "id": "w", "cursor": 10}}
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=_FakeOwnerStore(pg_stale)):
        store_mod.PostgresReconciliationDriftStore(diff_dir, dsn="postgresql://unused")
    assert diff_tmp.exists(), "must keep >24h temp when PG has same record_id with stale cursor"

    # 2. Bool vs int mismatch (cursor=True vs cursor=1) -> MUST KEEP
    bool_dir = tmp_path / "bool_int"
    bool_dir.mkdir()
    bool_tmp = bool_dir / ".worker_states.json.bool1234.tmp"
    bool_tmp.write_text(json.dumps({"w": {"state_id": "w", "id": "w", "cursor": True}}), encoding="utf-8")
    os.utime(bool_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    pg_int = {"w": {"state_id": "w", "id": "w", "cursor": 1}}
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=_FakeOwnerStore(pg_int)):
        store_mod.PostgresReconciliationDriftStore(bool_dir, dsn="postgresql://unused")
    assert bool_tmp.exists(), "must not conflate JSON true with integer 1"

    # 3. Multi-batch mismatch: 150 records where record #149 differs -> MUST KEEP
    batch_dir = tmp_path / "multi_batch"
    batch_dir.mkdir()
    temp_records = {f"w{i:03d}": {"state_id": f"w{i:03d}", "id": f"w{i:03d}", "cursor": i} for i in range(150)}
    pg_records = {k: dict(v) for k, v in temp_records.items()}
    pg_records["w149"]["cursor"] = 999
    batch_tmp = batch_dir / ".worker_states.json.batc1234.tmp"
    batch_tmp.write_text(json.dumps(temp_records), encoding="utf-8")
    os.utime(batch_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    owner_batch = _FakeOwnerStore(pg_records)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner_batch):
        store_mod.PostgresReconciliationDriftStore(batch_dir, dsn="postgresql://unused")
    assert batch_tmp.exists()
    assert owner_batch._conn.query_count >= 2

    # 4. Exact content match (including legacy JSON-string payload in PG) -> REMOVED
    match_dir = tmp_path / "exact_match"
    match_dir.mkdir()
    match_tmp = match_dir / ".worker_states.json.matc1234.tmp"
    match_payload = {"state_id": "w", "id": "w", "cursor": 11}
    match_tmp.write_text(json.dumps({"w": match_payload}), encoding="utf-8")
    os.utime(match_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    pg_str = {"w": json.dumps(match_payload)}
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=_FakeOwnerStore(pg_str)):
        store_mod.PostgresReconciliationDriftStore(match_dir, dsn="postgresql://unused")
    assert not match_tmp.exists()

    # 5. Oversized single record exceeding max_record_bytes -> MUST KEEP (fail closed)
    big_dir = tmp_path / "oversized"
    big_dir.mkdir()
    big_payload = {"state_id": "w", "id": "w", "blob": "x" * (2 * 1024 * 1024 + 100)}
    big_tmp = big_dir / ".worker_states.json.big12345.tmp"
    big_tmp.write_text(json.dumps({"w": big_payload}), encoding="utf-8")
    os.utime(big_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=_FakeOwnerStore({"w": big_payload})):
        store_mod.PostgresReconciliationDriftStore(big_dir, dsn="postgresql://unused")
    assert big_tmp.exists()


def test_postgres_store_never_bypasses_age_or_content_check_when_real_file_is_newer_or_same_mtime(tmp_path):
    import contextlib
    import fcntl
    import time
    from unittest import mock

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __init__(self, records: dict[str, object], *, fail: bool = False):
            self._records = records
            self._fail = fail
            self.query_count = 0

        def execute(self, sql, params):
            self.query_count += 1
            if self._fail:
                raise RuntimeError("db unavailable")
            batch = params[0]
            return _FakeCursor(
                [(rid, self._records[rid]) for rid in batch if rid in self._records]
            )

    class _FakeOwnerStore:
        table = "reconciliation_drift.worker_states"

        def __init__(self, records: dict[str, object], *, fail: bool = False):
            self._conn = _FakeConn(records, fail=fail)

        def _use_conn(self, _conn):
            return contextlib.nullcontext(self._conn)

    now_ns = time.time_ns()
    hour_ns = 3600 * 10**9
    day_ns = 86400 * 10**9
    pg_stale = {"w": {"state_id": "w", "id": "w", "cursor": 10}}
    pg_match = {"w": {"state_id": "w", "id": "w", "cursor": 11}}

    def _seed_case(name: str, *, temp_age_ns: int, real_age_ns: int):
        case_dir = tmp_path / name
        case_dir.mkdir()
        seed_store = store_mod.ReconciliationDriftStore(case_dir)
        seed_store.put_worker_state({"state_id": "w", "cursor": 11})
        real_ws = case_dir / "worker_states.json"
        temp_ws = case_dir / ".worker_states.json.12345678.tmp"
        real_ws.rename(temp_ws)
        seed_store.put_worker_state({"state_id": "w", "cursor": 10})
        os.utime(temp_ws, ns=(now_ns - temp_age_ns, now_ns - temp_age_ns))
        os.utime(real_ws, ns=(now_ns - real_age_ns, now_ns - real_age_ns))
        return case_dir, temp_ws, real_ws

    # 1. temp 1h / real 0h (newer real, recent temp): both valid cursor=11 and corrupt kept, 0 PG queries
    c1, t1, r1 = _seed_case("recent_newer_real", temp_age_ns=hour_ns, real_age_ns=0)
    t1_corrupt = c1 / ".worker_states.json.corrupt1.tmp"
    t1_corrupt.write_text('{"w": {"cursor": ', encoding="utf-8")
    os.utime(t1_corrupt, ns=(now_ns - hour_ns, now_ns - hour_ns))
    owner1 = _FakeOwnerStore(pg_stale)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner1):
        store_mod.PostgresReconciliationDriftStore(c1, dsn="postgresql://unused")
    assert t1.exists() and t1_corrupt.exists() and r1.exists()
    assert owner1._conn.query_count == 0

    # 2. temp 48h / real 2h (newer real, >24h temp, PG cursor=10 != 11): kept, PG queried
    c2, t2, r2 = _seed_case("old_newer_real_mismatch", temp_age_ns=48 * hour_ns, real_age_ns=2 * hour_ns)
    owner2 = _FakeOwnerStore(pg_stale)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner2):
        pg_store2 = store_mod.PostgresReconciliationDriftStore(c2, dsn="postgresql://unused")
    assert t2.exists() and r2.exists()
    assert owner2._conn.query_count >= 1

    # 3. Direct sweep_stale_temps() on temp 48h / real 2h mismatch: still kept, PG queried
    before_queries = owner2._conn.query_count
    assert pg_store2.sweep_stale_temps() == []
    assert t2.exists() and r2.exists()
    assert owner2._conn.query_count > before_queries

    # 4. temp 48h / real 48h (same mtime, >24h temp, PG cursor=10 != 11): kept, PG queried
    c3, t3, r3 = _seed_case("old_same_mtime_mismatch", temp_age_ns=48 * hour_ns, real_age_ns=48 * hour_ns)
    owner3 = _FakeOwnerStore(pg_stale)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner3):
        store_mod.PostgresReconciliationDriftStore(c3, dsn="postgresql://unused")
    assert t3.exists() and r3.exists()
    assert owner3._conn.query_count >= 1

    # 5. DB failure on temp 48h / real 2h and temp 48h / real 48h: kept (fail closed)
    for label, real_age in (("db_fail_newer_real", 2 * hour_ns), ("db_fail_same_mtime", 48 * hour_ns)):
        cf, tf, rf = _seed_case(label, temp_age_ns=48 * hour_ns, real_age_ns=real_age)
        owner_f = _FakeOwnerStore(pg_match, fail=True)
        with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner_f):
            store_mod.PostgresReconciliationDriftStore(cf, dsn="postgresql://unused")
        assert tf.exists() and rf.exists()
        assert owner_f._conn.query_count >= 1

    # 6. temp 48h / real 2h with exact PG content match (cursor=11): removed, real untouched
    c4, t4, r4 = _seed_case("old_newer_real_match", temp_age_ns=48 * hour_ns, real_age_ns=2 * hour_ns)
    owner4 = _FakeOwnerStore(pg_match)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner4):
        store_mod.PostgresReconciliationDriftStore(c4, dsn="postgresql://unused")
    assert not t4.exists() and r4.exists()
    assert json.loads(r4.read_text(encoding="utf-8"))["w"]["cursor"] == 10
    assert owner4._conn.query_count >= 1

    # 7. temp 48h corrupt / real 2h: removed, real untouched
    c5 = tmp_path / "old_newer_real_corrupt"
    c5.mkdir()
    r5 = c5 / "worker_states.json"
    r5.write_text('{"w": {"state_id": "w", "cursor": 10}}', encoding="utf-8")
    os.utime(r5, ns=(now_ns - 2 * hour_ns, now_ns - 2 * hour_ns))
    t5 = c5 / ".worker_states.json.corrupt2.tmp"
    t5.write_text('{"w": {"cursor": ', encoding="utf-8")
    os.utime(t5, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    owner5 = _FakeOwnerStore(pg_stale)
    with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner5):
        store_mod.PostgresReconciliationDriftStore(c5, dsn="postgresql://unused")
    assert not t5.exists() and r5.exists()

    # 8. Held exclusive lock on .worker_states.json.lock with temp 48h corrupt / real 2h: kept
    c6 = tmp_path / "locked_corrupt"
    c6.mkdir()
    r6 = c6 / "worker_states.json"
    r6.write_text('{"w": {"state_id": "w", "cursor": 10}}', encoding="utf-8")
    os.utime(r6, ns=(now_ns - 2 * hour_ns, now_ns - 2 * hour_ns))
    t6 = c6 / ".worker_states.json.locked12.tmp"
    t6.write_text('{"w": {"cursor": ', encoding="utf-8")
    os.utime(t6, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
    lock6 = c6 / ".worker_states.json.lock"
    with lock6.open("w") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        owner6 = _FakeOwnerStore(pg_stale)
        with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner6):
            store_mod.PostgresReconciliationDriftStore(c6, dsn="postgresql://unused")
    assert t6.exists() and r6.exists()
    assert owner6._conn.query_count == 0


def test_reconciliation_drift_concatenated_map_temps_both_backends(tmp_path):
    import contextlib
    import time
    from unittest import mock

    class _FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __init__(self, records: dict[str, object], *, fail: bool = False):
            self._records = records
            self._fail = fail
            self.query_count = 0

        def execute(self, sql, params):
            self.query_count += 1
            if self._fail:
                raise RuntimeError("db unavailable")
            batch = params[0]
            return _FakeCursor(
                [(rid, self._records[rid]) for rid in batch if rid in self._records]
            )

    class _FakeOwnerStore:
        table = "reconciliation_drift.drift_evaluations"

        def __init__(self, records: dict[str, object], *, fail: bool = False):
            self._conn = _FakeConn(records, fail=fail)

        def _use_conn(self, _conn):
            return contextlib.nullcontext(self._conn)

    now_ns = time.time_ns()
    hour_ns = 3600 * 10**9
    day_ns = 86400 * 10**9

    # Exact Codex repro payload (cross-document duplicate e1 resolves last-wins).
    codex_payload = (
        '{"e1":{"evaluation_id":"e1","status":"stale"}}\n'
        '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}'
    )
    adjacent_payload = (
        '{"e1":{"evaluation_id":"e1","status":"stale"}}'
        '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}'
    )
    reverse_payload = (
        '{"e1":{"evaluation_id":"e1","status":"fresh"}}\n'
        '{"e1":{"evaluation_id":"e1","status":"stale"}}'
    )
    intradoc_dup_payload = (
        '{"e1":{"evaluation_id":"e1","status":"stale"},'
        '"e1":{"evaluation_id":"e1","status":"fresh"}}\n'
        '{"e2":{"evaluation_id":"e2"}}'
    )
    non_obj_second_payload = '{"e1":{"evaluation_id":"e1"}}\n{"e2":"bad"}'
    trunc_single = '{"e1":{"evaluation_id":"e1"'
    trunc_second = '{"e1":{"evaluation_id":"e1"}}\n{"e2":{"evaluation_id":"e2"'

    # Sanity-check existing store reader contract on exact bytes.
    reader_dir = tmp_path / "reader_check"
    reader_dir.mkdir()
    reader_store = store_mod.ReconciliationDriftStore(reader_dir)
    reader_store.evaluations_path.write_text(codex_payload, encoding="utf-8")
    parsed = reader_store._read_map_locked(reader_store.evaluations_path)
    assert set(parsed) == {"e1", "e2"}
    assert parsed["e1"]["status"] == "fresh"

    def _seed(case_dir: Path, filename: str, content: str, age_ns: int, *, older_real: bool) -> tuple[Path, Path | None]:
        case_dir.mkdir(parents=True, exist_ok=True)
        real_file: Path | None = None
        if older_real:
            real_file = case_dir / "drift_evaluations.json"
            real_file.write_text("{}", encoding="utf-8")
            os.utime(real_file, ns=(now_ns - 72 * hour_ns, now_ns - 72 * hour_ns))
        tmp_file = case_dir / filename
        tmp_file.write_text(content, encoding="utf-8")
        os.utime(tmp_file, ns=(now_ns - age_ns, now_ns - age_ns))
        return tmp_file, real_file

    # --- JSON backend ---
    for label, older_real in (("json_absent", False), ("json_older_real", True)):
        cdir = tmp_path / label
        concat_tmp, real = _seed(cdir, ".drift_evaluations.json.abcdef12.tmp", codex_payload, 48 * hour_ns, older_real=older_real)
        adj_tmp, _ = _seed(cdir, ".drift_evaluations.json.adj12345.tmp", adjacent_payload, 48 * hour_ns, older_real=older_real)
        t_single, _ = _seed(cdir, ".drift_evaluations.json.trnc1111.tmp", trunc_single, 48 * hour_ns, older_real=older_real)
        t_second, _ = _seed(cdir, ".drift_evaluations.json.trnc2222.tmp", trunc_second, 48 * hour_ns, older_real=older_real)
        store_mod.ReconciliationDriftStore(cdir)
        assert concat_tmp.exists(), label
        assert adj_tmp.exists(), label
        assert not t_single.exists(), label
        assert not t_second.exists(), label
        if real is not None:
            assert real.read_text(encoding="utf-8") == "{}"

    # --- Postgres backend (both absent real file and older 72h {} real file) ---
    pg_match = {"e1": {"evaluation_id": "e1", "status": "fresh"}, "e2": {"evaluation_id": "e2"}}
    pg_missing_e2 = {"e1": {"evaluation_id": "e1", "status": "fresh"}}
    pg_stale_e1 = {"e1": {"evaluation_id": "e1", "status": "stale"}, "e2": {"evaluation_id": "e2"}}
    pg_fresh_only = {"e1": {"evaluation_id": "e1", "status": "fresh"}}

    for real_mode, older_real in (("absent", False), ("older_real", True)):
        for scenario, payload, records, fail, expect_kept, expect_query in (
            ("empty_pg", codex_payload, {}, False, True, True),
            ("missing_e2", codex_payload, pg_missing_e2, False, True, True),
            ("stale_e1", codex_payload, pg_stale_e1, False, True, True),
            ("reverse_dup", reverse_payload, pg_fresh_only, False, True, True),
            ("intradoc_dup", intradoc_dup_payload, pg_match, False, True, False),
            ("non_obj_second", non_obj_second_payload, pg_match, False, True, False),
            ("db_error", codex_payload, pg_match, True, True, True),
            ("exact_last_wins_match", codex_payload, pg_match, False, False, True),
            ("trunc_single_48h", trunc_single, pg_match, False, False, False),
            ("trunc_second_48h", trunc_second, pg_match, False, False, False),
        ):
            cdir = tmp_path / f"pg_{real_mode}_{scenario}"
            tmp_file, real = _seed(
                cdir,
                ".drift_evaluations.json.abcdef12.tmp",
                payload,
                48 * hour_ns,
                older_real=older_real,
            )
            owner = _FakeOwnerStore(records, fail=fail)
            with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner):
                store_mod.PostgresReconciliationDriftStore(cdir, dsn="postgresql://unused")
            assert tmp_file.exists() is expect_kept, (real_mode, scenario)
            if expect_query:
                assert owner._conn.query_count >= 1, (real_mode, scenario)
            else:
                assert owner._conn.query_count == 0, (real_mode, scenario)
            if real is not None:
                assert real.read_text(encoding="utf-8") == "{}"

        # 1h recent concatenated and truncated temps -> always kept with 0 PG queries
        recent_dir = tmp_path / f"pg_{real_mode}_recent"
        r_concat, r_real = _seed(recent_dir, ".drift_evaluations.json.abcdef12.tmp", codex_payload, hour_ns, older_real=older_real)
        r_trunc, _ = _seed(recent_dir, ".drift_evaluations.json.trnc1111.tmp", trunc_single, hour_ns, older_real=older_real)
        owner_r = _FakeOwnerStore(pg_match)
        with mock.patch.object(store_mod, "PostgresJsonOwnerStore", return_value=owner_r):
            store_mod.PostgresReconciliationDriftStore(recent_dir, dsn="postgresql://unused")
        assert r_concat.exists() and r_trunc.exists()
        assert owner_r._conn.query_count == 0
        if r_real is not None:
            assert r_real.read_text(encoding="utf-8") == "{}"


def test_streaming_json_validation_constant_memory_on_large_temp(tmp_path):
    import tracemalloc
    from services.foundation.reliable_delivery import (
        inspect_json_object_file,
        verify_json_object_entries,
    )

    # ~15.5 MiB realistic truncated JSON matching hosted reconciliation-drift temp scale
    target_bytes = 15_500_000
    chunk = '{"evaluation_id":"e-%06d","payload":"' + ("x" * 900) + '"},'
    large = tmp_path / ".drift_evaluations.json.large123.tmp"
    with large.open("wb") as fh:
        fh.write(b"{")
        i = 0
        written = 1
        while written < target_bytes:
            row = (f'"k{i}":' + (chunk % i)).encode("ascii")
            fh.write(row)
            written += len(row)
            i += 1
        fh.write(b'"k_last":{"incomplete":')  # truncated mid-object

    tracemalloc.start()
    info = inspect_json_object_file(large, collect_top_level_keys=True, require_object_values=True)
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert info["status"] == "invalid"
    assert peak < 5 * 1024 * 1024, f"peak memory too high: {peak} bytes"

    # Also test a ~15.5 MiB valid JSON file (full streaming pass)
    large_valid = tmp_path / ".drift_evaluations.json.valid123.tmp"
    with large_valid.open("wb") as fh:
        fh.write(b"{")
        written = 1
        i = 0
        while written < target_bytes:
            sep = b"" if i == 0 else b","
            row = sep + (f'"k{i}":' + '{"evaluation_id":"e","payload":"' + ("y" * 4000) + '"}').encode("ascii")
            fh.write(row)
            written += len(row)
            i += 1
        fh.write(b"}")

    tracemalloc.start()
    info_valid = inspect_json_object_file(
        large_valid, collect_top_level_keys=True, require_object_values=True
    )
    _cur_v, peak_valid = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert info_valid["status"] == "valid"
    assert info_valid["all_values_objects"] is True
    assert len(info_valid["keys"]) == i
    assert peak_valid < 5 * 1024 * 1024, f"valid peak memory too high: {peak_valid} bytes"

    # Verify bounded batch streaming via verify_json_object_entries on ~15.5 MiB valid file
    batch_count = 0

    def _accept_batch(batch):
        nonlocal batch_count
        batch_count += 1
        return bool(batch)

    tracemalloc.start()
    verify_status, verified_count = verify_json_object_entries(large_valid, _accept_batch)
    _cur_b, peak_batch = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert verify_status == "verified"
    assert verified_count == i
    assert batch_count >= 2
    assert peak_batch < 5 * 1024 * 1024, f"batch verify peak memory too high: {peak_batch} bytes"

    # ~15.5 MiB 2-document concatenated valid JSON with overlapping keys (last-wins)
    large_concat = tmp_path / ".drift_evaluations.json.concat12.tmp"
    half_target = target_bytes // 2
    with large_concat.open("wb") as fh:
        fh.write(b"{")
        written = 1
        d0_count = 0
        while written < half_target:
            sep = b"" if d0_count == 0 else b","
            row = sep + (f'"k{d0_count}":' + '{"evaluation_id":"e","v":0,"payload":"' + ("a" * 4000) + '"}').encode("ascii")
            fh.write(row)
            written += len(row)
            d0_count += 1
        fh.write(b"}\n{")
        written = 1
        d1_count = 0
        while written < half_target:
            sep = b"" if d1_count == 0 else b","
            row = sep + (f'"k{d1_count}":' + '{"evaluation_id":"e","v":1,"payload":"' + ("b" * 4000) + '"}').encode("ascii")
            fh.write(row)
            written += len(row)
            d1_count += 1
        fh.write(b"}")

    tracemalloc.start()
    concat_info = inspect_json_object_file(
        large_concat,
        collect_top_level_keys=True,
        require_object_values=True,
        allow_concatenated_objects=True,
    )
    _cur_ci, peak_ci = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert concat_info["status"] == "valid"
    assert concat_info["document_count"] == 2
    assert concat_info["all_values_objects"] is True
    assert len(concat_info["keys"]) == max(d0_count, d1_count)
    assert peak_ci < 5 * 1024 * 1024, f"concat inspect peak memory too high: {peak_ci} bytes"

    overlap_seen: dict[str, int] = {}

    def _verify_concat_batch(batch):
        for k, v in batch:
            overlap_seen[k] = v["v"]
        return True

    tracemalloc.start()
    cv_status, cv_count = verify_json_object_entries(
        large_concat,
        _verify_concat_batch,
        allow_concatenated_objects=True,
    )
    _cur_cv, peak_cv = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert cv_status == "verified"
    assert cv_count == max(d0_count, d1_count)
    assert all(overlap_seen[f"k{idx}"] == 1 for idx in range(d1_count))
    assert peak_cv < 5 * 1024 * 1024, f"concat batch verify peak memory too high: {peak_cv} bytes"


def test_reconciliation_drift_json_enforces_24h_and_content_gate_across_mtime_orders_and_entries(
    tmp_path,
):
    import fcntl
    import time

    now_ns = time.time_ns()
    min_ns = 60 * 10**9
    hour_ns = 3600 * 10**9

    def _seed_put_eval(case_dir: Path, records: list[dict[str, object]]) -> str:
        seeder = store_mod.ReconciliationDriftStore(case_dir, _sweep_on_init=False)
        for rec in records:
            seeder.put_evaluation(rec)
        return seeder.evaluations_path.read_text(encoding="utf-8")

    # 1. Exact Codex restart repro using put_evaluation:
    #    real e1 (2m ago), drift_evaluations.json.tmp e1,e2 (1m ago)
    #    -> startup keeps -> put_evaluation(e3) writes e1,e3 and keeps tmp
    #    -> restart STILL keeps tmp (both at 1m old and aged to 48h while real is 2m old)
    repro_dir = tmp_path / "codex_restart_repro"
    repro_dir.mkdir()
    e1_e2_text = _seed_put_eval(
        repro_dir,
        [{"evaluation_id": "e1"}, {"evaluation_id": "e2"}],
    )
    repro_tmp = repro_dir / "drift_evaluations.json.tmp"
    repro_tmp.write_text(e1_e2_text, encoding="utf-8")
    repro_real = repro_dir / "drift_evaluations.json"
    repro_real.unlink()
    e1_text = _seed_put_eval(repro_dir, [{"evaluation_id": "e1"}])
    os.utime(repro_real, ns=(now_ns - 2 * min_ns, now_ns - 2 * min_ns))
    os.utime(repro_tmp, ns=(now_ns - 1 * min_ns, now_ns - 1 * min_ns))

    s_repro = store_mod.ReconciliationDriftStore(repro_dir)
    assert repro_tmp.exists() and set(json.loads(repro_tmp.read_text(encoding="utf-8"))) == {"e1", "e2"}
    assert set(json.loads(repro_real.read_text(encoding="utf-8"))) == {"e1"}

    s_repro.put_evaluation({"evaluation_id": "e3"})
    assert repro_tmp.exists() and set(json.loads(repro_tmp.read_text(encoding="utf-8"))) == {"e1", "e2"}
    assert set(json.loads(repro_real.read_text(encoding="utf-8"))) == {"e1", "e3"}

    store_mod.ReconciliationDriftStore(repro_dir)
    assert repro_tmp.exists() and set(json.loads(repro_tmp.read_text(encoding="utf-8"))) == {"e1", "e2"}
    assert set(json.loads(repro_real.read_text(encoding="utf-8"))) == {"e1", "e3"}

    # Age temp to 48h while real remains 2m old -> restart still keeps valid differing temp
    os.utime(repro_real, ns=(now_ns - 2 * min_ns, now_ns - 2 * min_ns))
    os.utime(repro_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    store_mod.ReconciliationDriftStore(repro_dir)
    assert repro_tmp.exists() and set(json.loads(repro_tmp.read_text(encoding="utf-8"))) == {"e1", "e2"}
    assert set(json.loads(repro_real.read_text(encoding="utf-8"))) == {"e1", "e3"}

    # 2. Equal-mtime 1h repro on BOTH startup and first write (valid differing & corrupt)
    for entry in ("startup", "first_write"):
        eq_dir = tmp_path / f"equal_1h_{entry}"
        eq_dir.mkdir()
        eq_e1_e2 = _seed_put_eval(eq_dir, [{"evaluation_id": "e1"}, {"evaluation_id": "e2"}])
        eq_real = eq_dir / "drift_evaluations.json"
        eq_tmp = eq_dir / "drift_evaluations.json.tmp"
        eq_tmp.write_text(eq_e1_e2, encoding="utf-8")
        eq_real.unlink()
        _seed_put_eval(eq_dir, [{"evaluation_id": "e1"}])
        eq_corrupt = eq_dir / ".drift_evaluations.json.deadbeef.tmp"
        eq_corrupt.write_text('{"e1": {"evaluation_id": "e1"', encoding="utf-8")
        os.utime(eq_real, ns=(now_ns - hour_ns, now_ns - hour_ns))
        os.utime(eq_tmp, ns=(now_ns - hour_ns, now_ns - hour_ns))
        os.utime(eq_corrupt, ns=(now_ns - hour_ns, now_ns - hour_ns))

        if entry == "startup":
            store_mod.ReconciliationDriftStore(eq_dir)
            assert set(json.loads(eq_real.read_text(encoding="utf-8"))) == {"e1"}
        else:
            s_eq = store_mod.ReconciliationDriftStore(eq_dir, _sweep_on_init=False)
            s_eq.put_evaluation({"evaluation_id": "e3"})
            assert set(json.loads(eq_real.read_text(encoding="utf-8"))) == {"e1", "e3"}
        assert eq_tmp.exists() and set(json.loads(eq_tmp.read_text(encoding="utf-8"))) == {"e1", "e2"}
        assert eq_corrupt.exists()

        # Newer real (0s) with 1h corrupt temp -> kept on both entries
        nc_dir = tmp_path / f"newer_real_1h_corrupt_{entry}"
        nc_dir.mkdir()
        nc_real = nc_dir / "drift_evaluations.json"
        nc_real.write_text(e1_text, encoding="utf-8")
        nc_corrupt = nc_dir / ".drift_evaluations.json.cafebabe.tmp"
        nc_corrupt.write_text('{"e1": {"evaluation_id": "e1"', encoding="utf-8")
        os.utime(nc_real, ns=(now_ns, now_ns))
        os.utime(nc_corrupt, ns=(now_ns - hour_ns, now_ns - hour_ns))
        if entry == "startup":
            store_mod.ReconciliationDriftStore(nc_dir)
        else:
            store_mod.ReconciliationDriftStore(nc_dir, _sweep_on_init=False).put_evaluation({"evaluation_id": "e3"})
        assert nc_corrupt.exists()

    # 3. 48h valid concatenated map (kept) vs 48h truncated/identical (removed)
    #    with same-mtime (48h) and newer (1h) real file on BOTH startup and first write
    concat_payload = (
        '{"e1":{"evaluation_id":"e1","status":"stale"}}\n'
        '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}'
    )
    for entry in ("startup", "first_write"):
        for order, real_age_ns in (("same_mtime_48h", 48 * hour_ns), ("newer_real_1h", hour_ns)):
            cdir = tmp_path / f"old48_{entry}_{order}"
            cdir.mkdir()
            real = cdir / "drift_evaluations.json"
            real_payload = _seed_put_eval(cdir, [{"evaluation_id": "e1"}])
            concat_tmp = cdir / ".drift_evaluations.json.1111aaaa.tmp"
            concat_tmp.write_text(concat_payload, encoding="utf-8")
            identical_tmp = cdir / ".drift_evaluations.json.2222bbbb.tmp"
            identical_tmp.write_text(real_payload, encoding="utf-8")
            trunc_single = cdir / ".drift_evaluations.json.3333cccc.tmp"
            trunc_single.write_text('{"e1":{"evaluation_id":"e1"', encoding="utf-8")
            trunc_second = cdir / ".drift_evaluations.json.4444dddd.tmp"
            trunc_second.write_text('{"e1":{}}\n{"e2":{"a":1', encoding="utf-8")

            os.utime(real, ns=(now_ns - real_age_ns, now_ns - real_age_ns))
            for tp in (concat_tmp, identical_tmp, trunc_single, trunc_second):
                os.utime(tp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

            if entry == "startup":
                store_mod.ReconciliationDriftStore(cdir)
                assert real.read_text(encoding="utf-8") == real_payload
            else:
                store_mod.ReconciliationDriftStore(cdir, _sweep_on_init=False).put_evaluation({"evaluation_id": "e3"})
                assert set(json.loads(real.read_text(encoding="utf-8"))) == {"e1", "e3"}

            assert concat_tmp.exists(), (entry, order)
            assert not identical_tmp.exists(), (entry, order)
            assert not trunc_single.exists(), (entry, order)
            assert not trunc_second.exists(), (entry, order)

    # 4. Lock ordering check: sweep_stale_temps() waits for exclusive lock before reclaiming
    lock_dir = tmp_path / "lock_wait"
    lock_dir.mkdir()
    l_real = lock_dir / "drift_evaluations.json"
    l_real.write_text(e1_text, encoding="utf-8")
    os.utime(l_real, ns=(now_ns - hour_ns, now_ns - hour_ns))
    l_corrupt = lock_dir / ".drift_evaluations.json.5555eeee.tmp"
    l_corrupt.write_text('{"e1":', encoding="utf-8")
    os.utime(l_corrupt, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    lock_file = lock_dir / ".drift_evaluations.json.lock"
    events: list[str] = []
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_lock():
        with lock_file.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            events.append("holder_locked")
            lock_acquired.set()
            release_lock.wait(timeout=5.0)
            events.append("holder_existed_before_release" if l_corrupt.exists() else "removed_while_locked")
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    l_store = store_mod.ReconciliationDriftStore(lock_dir, _sweep_on_init=False)
    holder = threading.Thread(target=_hold_lock)
    holder.start()
    assert lock_acquired.wait(timeout=5.0)
    sweeper_done = threading.Event()
    swept: list[Path] = []

    def _run_sweep():
        swept.extend(l_store.sweep_stale_temps())
        events.append("sweep_done")
        sweeper_done.set()

    sweeper = threading.Thread(target=_run_sweep)
    sweeper.start()
    assert not sweeper_done.wait(timeout=0.05)
    assert l_corrupt.exists()
    release_lock.set()
    holder.join(timeout=5.0)
    sweeper.join(timeout=5.0)
    assert sweeper_done.is_set()
    assert swept == [l_corrupt]
    assert not l_corrupt.exists()
    assert events == ["holder_locked", "holder_existed_before_release", "sweep_done"]


def test_reconciliation_drift_fifo_target_and_lock_do_not_block_and_preserve_candidate(
    tmp_path,
):
    import stat as _stat
    import subprocess
    import time

    now_ns = time.time_ns()
    hour_ns = 3600 * 10**9
    case_dir = tmp_path / "fifo_case"
    case_dir.mkdir()

    # Exact Codex P2 repro: alert_handoffs.json is a FIFO with no writer + 48h regular temp
    alert_fifo = case_dir / "alert_handoffs.json"
    os.mkfifo(alert_fifo)
    alert_tmp = case_dir / "alert_handoffs.json.tmp"
    alert_tmp.write_text('{"active":{}}', encoding="utf-8")
    os.utime(alert_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

    # Subsequent normal store targets must still be swept cleanly
    rec_target = case_dir / "reconciliation_records.json"
    rec_target.write_text('{"r1":{"id":"r1"}}', encoding="utf-8")
    rec_tmp = case_dir / "reconciliation_records.json.tmp"
    rec_tmp.write_text('{"r1":{"id":', encoding="utf-8")
    os.utime(rec_target, ns=(now_ns - 1 * hour_ns, now_ns - 1 * hour_ns))
    os.utime(rec_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

    rep_target = case_dir / "drift_reports.json"
    rep_target.write_text('{"d1":{"id":"d1"}}', encoding="utf-8")
    rep_tmp = case_dir / "drift_reports.json.tmp"
    rep_tmp.write_text('{"d1":{"id":"d1"}}', encoding="utf-8")
    os.utime(rep_target, ns=(now_ns - 1 * hour_ns, now_ns - 1 * hour_ns))
    os.utime(rep_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

    # Non-regular FIFO lock file must not block or remove its candidate temp
    worker_lock_fifo = case_dir / ".worker_states.json.lock"
    os.mkfifo(worker_lock_fifo)
    worker_tmp = case_dir / "worker_states.json.tmp"
    worker_tmp.write_text('{"w1":{"id":"w1"}}', encoding="utf-8")
    os.utime(worker_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

    script = (
        "import importlib.util, sys\n"
        "for entry in (sys.argv[1], sys.argv[2]):\n"
        "    if entry not in sys.path:\n"
        "        sys.path.insert(0, entry)\n"
        "spec = importlib.util.spec_from_file_location('rd_fifo_child', sys.argv[3])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "mod.ReconciliationDriftStore(sys.argv[4])\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(SERVICE_DIR),
            str(REPO_ROOT),
            str(SERVICE_DIR / "store.py"),
            str(case_dir),
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    assert _stat.S_ISFIFO(os.lstat(alert_fifo).st_mode)
    assert alert_tmp.read_text(encoding="utf-8") == '{"active":{}}'
    assert not rec_tmp.exists()
    assert not rep_tmp.exists()
    assert rec_target.read_text(encoding="utf-8") == '{"r1":{"id":"r1"}}'
    assert rep_target.read_text(encoding="utf-8") == '{"d1":{"id":"d1"}}'
    assert _stat.S_ISFIFO(os.lstat(worker_lock_fifo).st_mode)
    assert worker_tmp.read_text(encoding="utf-8") == '{"w1":{"id":"w1"}}'


def test_drift_short_reads_and_premature_eof_across_startup_and_pg(tmp_path):
    import time
    from unittest.mock import patch

    now_ns = time.time_ns()
    old_ns = now_ns - 48 * 3600 * 10**9
    real_ns = now_ns - 1 * 3600 * 10**9
    real_read = os.read

    def _id(path: Path) -> tuple[int, int]:
        st = path.lstat()
        return (st.st_dev, st.st_ino)

    def _make_hook(mode_by_id: dict[tuple[int, int], str]):
        counts: dict[tuple[int, int], int] = {}

        def _hook(fd: int, n: int) -> bytes:
            try:
                st = os.fstat(fd)
                key = (st.st_dev, st.st_ino)
            except OSError:
                key = None
            mode = mode_by_id.get(key) if key is not None else None
            if mode is None:
                return real_read(fd, n)
            cnt = counts.get(key, 0) + 1
            counts[key] = cnt
            if mode == "first_128" and cnt == 1:
                return real_read(fd, min(n, 128))
            if mode == "tail_128" and cnt == 2:
                return real_read(fd, min(n, 128))
            if mode == "repeat_128":
                return real_read(fd, min(n, 128))
            if mode == "repeat_77":
                return real_read(fd, min(n, 77))
            if mode == "eof_first" and cnt == 1:
                return b""
            return real_read(fd, n)

        return _hook

    def _build_pair(case_name: str, body_len: int, temp_name: str = "drift_evaluations.json.tmp"):
        case_dir = tmp_path / case_name / "reconciliation-drift"
        case_dir.mkdir(parents=True)
        seed = store_mod.ReconciliationDriftStore(case_dir, _sweep_on_init=False)
        seed.put_evaluation({"evaluation_id": "e2", "body": "x" * body_len})
        temp_bytes = seed.evaluations_path.read_bytes()
        seed.evaluations_path.unlink()
        seed.put_evaluation({"evaluation_id": "e1"})
        os.utime(seed.evaluations_path, ns=(real_ns, real_ns))
        cand = case_dir / temp_name
        cand.write_bytes(temp_bytes)
        os.utime(cand, ns=(old_ns, old_ns))
        (case_dir / ".drift_evaluations.json.lock").touch()
        return case_dir, seed.evaluations_path, cand, temp_bytes

    from scripts.measure_hosted_storage import sweep_local_temp

    # 1. Exact ~276 B and >4096 B differing drift temps across sweep_local_temp dry-run/apply
    #    (both primary and dotless fallback slots) and JSON startup sweep.
    for temp_name in ("drift_evaluations.json.tmp", "drift_evaluations.json.fallback.tmp"):
        prefix = "fb_" if "fallback" in temp_name else ""
        for case_name, body_len, mode in (
            ("small_first_128", 200, "first_128"),
            ("small_repeat_128", 200, "repeat_128"),
            ("small_eof", 200, "eof_first"),
            ("large_tail_128", 5000, "tail_128"),
            ("large_repeat_128", 5000, "repeat_128"),
            ("large_eof", 5000, "eof_first"),
        ):
            case_dir, target, cand, temp_bytes = _build_pair(
                f"{prefix}{case_name}", body_len, temp_name=temp_name
            )
            if body_len == 200:
                assert len(temp_bytes) == 276
            else:
                assert len(temp_bytes) > 4096
            hooks = {_id(cand): mode}
            with patch("os.read", side_effect=_make_hook(hooks)):
                assert sweep_local_temp(target, cand.name, apply=False) == "possible_recovery"
                assert cand.read_bytes() == temp_bytes
            with patch("os.read", side_effect=_make_hook(hooks)):
                assert sweep_local_temp(target, cand.name, apply=True) == "possible_recovery"
                assert cand.read_bytes() == temp_bytes
            with patch("os.read", side_effect=_make_hook(hooks)):
                store_mod.ReconciliationDriftStore(case_dir)
            assert cand.exists() and cand.read_bytes() == temp_bytes

    # 2. Postgres startup sweep must also preserve differing temp under first-read 128 B cap
    #    and premature EOF (mock owner store with only e1).
    class _SimpleOwnerStore:
        def __init__(self, records: dict[str, dict]):
            self._records = records

        def get(self, key: str):
            return self._records.get(key)

    for case_name, body_len, mode in (
        ("pg_small_128", 200, "first_128"),
        ("pg_large_eof", 5000, "eof_first"),
    ):
        case_dir, _target, cand, temp_bytes = _build_pair(case_name, body_len)
        fake_owner = _SimpleOwnerStore({"e1": {"evaluation_id": "e1", "id": "e1"}})
        pg_store = object.__new__(store_mod.PostgresReconciliationDriftStore)
        pg_store.data_dir = case_dir
        pg_store.evaluations_path = case_dir / "drift_evaluations.json"
        pg_store.alerts_path = case_dir / "alert_handoffs.json"
        pg_store.reconciliation_records_path = case_dir / "reconciliation_records.json"
        pg_store.drift_reports_path = case_dir / "drift_reports.json"
        pg_store.work_claims_path = case_dir / "work_claims.json"
        pg_store.worker_states_path = case_dir / "worker_states.json"
        pg_store._evaluation_records = fake_owner
        pg_store._alert_records = _SimpleOwnerStore({})
        pg_store._reconciliation_records = _SimpleOwnerStore({})
        pg_store._drift_reports = _SimpleOwnerStore({})
        pg_store._work_claim_records = _SimpleOwnerStore({})
        pg_store._worker_state_records = _SimpleOwnerStore({})
        with patch("os.read", side_effect=_make_hook({_id(cand): mode})):
            pg_store.sweep_stale_temps(now_ns=now_ns)
        assert cand.exists() and cand.read_bytes() == temp_bytes

    # 3. Byte-identical 48h temp reclaimed under asymmetric short reads, kept on premature EOF.
    for idx, ident_name in enumerate(("drift_evaluations.json.tmp", "drift_evaluations.json.fallback.tmp")):
        ident_dir = tmp_path / f"ident_{idx}" / "reconciliation-drift"
        ident_dir.mkdir(parents=True)
        ident_target = ident_dir / "drift_evaluations.json"
        ident_payload = json.dumps({"e1": {"evaluation_id": "e1", "body": "m" * 5000}}).encode("utf-8")
        ident_target.write_bytes(ident_payload)
        ident_cand = ident_dir / ident_name
        ident_cand.write_bytes(ident_payload)
        (ident_dir / ".drift_evaluations.json.lock").touch()
        os.utime(ident_target, ns=(real_ns, real_ns))
        os.utime(ident_cand, ns=(old_ns, old_ns))

        with patch(
            "os.read",
            side_effect=_make_hook({_id(ident_cand): "eof_first"}),
        ):
            assert sweep_local_temp(ident_target, ident_cand.name, apply=True) == "possible_recovery"
        assert ident_cand.exists()
        with patch(
            "os.read",
            side_effect=_make_hook({_id(ident_cand): "eof_first"}),
        ):
            store_mod.ReconciliationDriftStore(ident_dir)
        assert ident_cand.exists()

        with patch(
            "os.read",
            side_effect=_make_hook(
                {_id(ident_cand): "repeat_128", _id(ident_target): "repeat_77"}
            ),
        ):
            assert sweep_local_temp(ident_target, ident_cand.name, apply=False) == "eligible"
        with patch(
            "os.read",
            side_effect=_make_hook(
                {_id(ident_cand): "repeat_128", _id(ident_target): "repeat_77"}
            ),
        ):
            assert sweep_local_temp(ident_target, ident_cand.name, apply=True) == "removed"
        assert not ident_cand.exists()

    # 4. Genuinely truncated 48h temp is still reclaimed even under repeated short reads.
    for idx, trunc_name in enumerate(("drift_evaluations.json.tmp", "drift_evaluations.json.fallback.tmp")):
        trunc_dir = tmp_path / f"trunc_{idx}" / "reconciliation-drift"
        trunc_dir.mkdir(parents=True)
        trunc_target = trunc_dir / "drift_evaluations.json"
        trunc_target.write_bytes(b'{"e1":{"evaluation_id":"e1"}}\n')
        trunc_cand = trunc_dir / trunc_name
        trunc_cand.write_bytes(b'{"e2":{"body":"' + b"q" * 200)
        (trunc_dir / ".drift_evaluations.json.lock").touch()
        os.utime(trunc_target, ns=(real_ns, real_ns))
        os.utime(trunc_cand, ns=(old_ns, old_ns))
        with patch("os.read", side_effect=_make_hook({_id(trunc_cand): "repeat_128"})):
            assert sweep_local_temp(trunc_target, trunc_cand.name, apply=True) == "removed"
        assert not trunc_cand.exists()


def test_reconciliation_drift_dotless_fallback_names_aligned_across_store_and_measure(
    tmp_path,
):
    import re
    import time

    from scripts.measure_hosted_storage import TEMP_RE, sweep_local_temp
    from services.foundation.reliable_delivery import (
        _is_stale_temp_candidate,
        extract_stale_temp_target,
    )

    class _SimpleOwnerStore:
        def __init__(self, records: dict[str, dict]):
            self._records = records

        def get(self, key: str):
            return self._records.get(key)

    store_names = (
        "drift_evaluations.json",
        "alert_handoffs.json",
        "reconciliation_records.json",
        "drift_reports.json",
        "work_claims.json",
        "worker_states.json",
    )
    fallback_slots = ("fallback", "fallbk02")
    all_stores_re = re.compile("^(" + "|".join(re.escape(n) for n in store_names) + ")$")
    now_ns = time.time_ns()
    old_ns = now_ns - 48 * 3600 * 10**9
    recent_ns = now_ns - 60 * 10**9

    for name in store_names:
        case_dir = tmp_path / name.replace(".", "_") / "reconciliation-drift"
        case_dir.mkdir(parents=True)
        target = case_dir / name
        lock_path = case_dir / f".{name}.lock"
        base_payload = json.dumps({"k1": {"id": "k1"}}) + "\n"
        diff_payload = json.dumps({"k1": {"id": "k1"}, "r1": {"id": "r1"}}) + "\n"
        corrupt_payload = '{"k1":{"id":'
        target.write_text(base_payload, encoding="utf-8")
        lock_path.touch()
        os.utime(target, ns=(recent_ns, recent_ns))

        expected_candidates = (
            case_dir / f"{name}.tmp",
            case_dir / f".{name}.tmp",
            case_dir / f"{name}.fallback.tmp",
            case_dir / f"{name}.fallbk02.tmp",
        )
        assert store_mod.ReconciliationDriftStore._temp_slot_candidates(target) == expected_candidates

        for slot in fallback_slots:
            slot_name = f"{name}.{slot}.tmp"
            assert not slot_name.startswith(".")
            assert _is_stale_temp_candidate(name, slot_name) is True
            assert extract_stale_temp_target(slot_name, all_stores_re) == name
            assert TEMP_RE.search(f"/data/runtime/reconciliation-drift/{slot_name}") is not None

            # Aligned sweep_local_temp enforces age and content checks on dotless fallback slots.
            cand = case_dir / slot_name
            cand.write_text(corrupt_payload, encoding="utf-8")
            os.utime(cand, ns=(recent_ns, recent_ns))
            assert sweep_local_temp(target, slot_name, apply=False) == "recent"
            assert sweep_local_temp(target, slot_name, apply=True) == "recent"
            assert cand.read_text(encoding="utf-8") == corrupt_payload

            cand.write_text(diff_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert sweep_local_temp(target, slot_name, apply=False) == "possible_recovery"
            assert sweep_local_temp(target, slot_name, apply=True) == "possible_recovery"
            assert cand.read_text(encoding="utf-8") == diff_payload

            cand.write_text(corrupt_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert sweep_local_temp(target, slot_name, apply=False) == "eligible"
            assert cand.read_text(encoding="utf-8") == corrupt_payload
            assert sweep_local_temp(target, slot_name, apply=True) == "removed"
            assert not cand.exists()

            cand.write_text(base_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert sweep_local_temp(target, slot_name, apply=False) == "eligible"
            assert cand.read_text(encoding="utf-8") == base_payload
            assert sweep_local_temp(target, slot_name, apply=True) == "removed"
            assert not cand.exists()

            # JSON store sweep: keeps fresh and >24h valid-differing; reclaims >24h corrupt & identical.
            json_store = store_mod.ReconciliationDriftStore(case_dir, _sweep_on_init=False)
            cand.write_text(corrupt_payload, encoding="utf-8")
            os.utime(cand, ns=(recent_ns, recent_ns))
            assert json_store.sweep_stale_temps(now_ns=now_ns) == []
            assert cand.exists()

            cand.write_text(diff_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert json_store.sweep_stale_temps(now_ns=now_ns) == []
            assert cand.read_text(encoding="utf-8") == diff_payload

            cand.write_text(corrupt_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert json_store.sweep_stale_temps(now_ns=now_ns) == [cand]
            assert not cand.exists()

            cand.write_text(base_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert json_store.sweep_stale_temps(now_ns=now_ns) == [cand]
            assert not cand.exists()

            # Postgres store sweep: recognizes dotless fallback slots with content verification.
            owner_map = {
                "drift_evaluations.json": "_evaluation_records",
                "alert_handoffs.json": "_alert_records",
                "reconciliation_records.json": "_reconciliation_records",
                "drift_reports.json": "_drift_reports",
                "work_claims.json": "_work_claim_records",
                "worker_states.json": "_worker_state_records",
            }
            pg_store = object.__new__(store_mod.PostgresReconciliationDriftStore)
            pg_store.data_dir = case_dir
            pg_store.evaluations_path = case_dir / "drift_evaluations.json"
            pg_store.alerts_path = case_dir / "alert_handoffs.json"
            pg_store.reconciliation_records_path = case_dir / "reconciliation_records.json"
            pg_store.drift_reports_path = case_dir / "drift_reports.json"
            pg_store.work_claims_path = case_dir / "work_claims.json"
            pg_store.worker_states_path = case_dir / "worker_states.json"
            for attr in owner_map.values():
                setattr(pg_store, attr, _SimpleOwnerStore({}))
            setattr(pg_store, owner_map[name], _SimpleOwnerStore({"k1": {"id": "k1"}}))

            cand.write_text(diff_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert pg_store.sweep_stale_temps(now_ns=now_ns) == []
            assert cand.read_text(encoding="utf-8") == diff_payload

            cand.write_text(corrupt_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert pg_store.sweep_stale_temps(now_ns=now_ns) == [cand]
            assert not cand.exists()

            cand.write_text(base_payload, encoding="utf-8")
            os.utime(cand, ns=(old_ns, old_ns))
            assert pg_store.sweep_stale_temps(now_ns=now_ns) == [cand]
            assert not cand.exists()

    # Non-store dotless fallback and arbitrary dotless 8-char suffix remain rejected.
    neg_dir = tmp_path / "negative_dotless" / "reconciliation-drift"
    neg_dir.mkdir(parents=True)
    for target_name, bad_sibling in (
        ("consumer-worker-state.json", "consumer-worker-state.json.fallback.tmp"),
        ("drift_evaluations.json", "drift_evaluations.json.ab12_c34.tmp"),
    ):
        neg_target = neg_dir / target_name
        neg_target.write_text('{"k1":{"id":"k1"}}\n', encoding="utf-8")
        (neg_dir / f".{target_name}.lock").touch()
        neg_cand = neg_dir / bad_sibling
        neg_cand.write_text('{"k1":{"id":', encoding="utf-8")
        os.utime(neg_target, ns=(recent_ns, recent_ns))
        os.utime(neg_cand, ns=(old_ns, old_ns))
        assert sweep_local_temp(neg_target, bad_sibling, apply=False) == "unknown_sibling"
        assert sweep_local_temp(neg_target, bad_sibling, apply=True) == "unknown_sibling"
        assert neg_cand.read_text(encoding="utf-8") == '{"k1":{"id":'


def test_sweep_local_temp_preserves_differing_and_unverifiable_drift_slots_across_all_four_names(
    tmp_path,
):
    import fcntl
    import subprocess
    import time
    from scripts.measure_hosted_storage import sweep_local_temp

    now_ns = time.time_ns()
    hour_ns = 3600 * 10**9
    store_file = SERVICE_DIR / "store.py"
    slot_names = (
        "drift_evaluations.json.tmp",
        ".drift_evaluations.json.tmp",
        "drift_evaluations.json.fallback.tmp",
        "drift_evaluations.json.fallbk02.tmp",
    )

    def _crash_before_replace(case_dir: Path, eval_id: str) -> None:
        script = (
            "import importlib.util, os, sys\n"
            "for entry in (sys.argv[1], sys.argv[2]):\n"
            "    if entry not in sys.path:\n"
            "        sys.path.insert(0, entry)\n"
            "spec = importlib.util.spec_from_file_location('rd_child_local', sys.argv[3])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules[spec.name] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "mod.os.replace = lambda _src, _dst: os._exit(99)\n"
            "s = mod.ReconciliationDriftStore(sys.argv[4])\n"
            "s.put_evaluation({'evaluation_id': sys.argv[5]})\n"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(SERVICE_DIR),
                str(REPO_ROOT),
                str(store_file),
                str(case_dir),
                eval_id,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 99, (proc.returncode, proc.stdout, proc.stderr)

    # 1. Exact repro across all 4 dotless-aligned slots:
    #    put e0, crash before replace adding e1..eN, age selected slot 48h,
    #    write e5 via a free slot (for slot 4, first make slot 1 an aged identical copy).
    #    Store sweep keeps differing {e0, eN}; sweep_local_temp dry-run AND apply must also keep it.
    for idx, selected_name in enumerate(slot_names, start=1):
        case_dir = tmp_path / f"slot_{idx}" / "reconciliation-drift"
        case_dir.mkdir(parents=True)
        store = store_mod.ReconciliationDriftStore(case_dir)
        target = store.evaluations_path
        store.put_evaluation({"evaluation_id": "e0"})
        for crash_i in range(1, idx + 1):
            _crash_before_replace(case_dir, f"e{crash_i}")
        selected = case_dir / selected_name
        assert selected.is_file()
        expected_ids = {"e0", f"e{idx}"}
        raw_selected = selected.read_bytes()
        assert set(json.loads(raw_selected.decode("utf-8"))) == expected_ids

        # Age selected temp to 48h; for slot 4 make slot 1 an aged byte-identical copy so e5 has a free slot.
        aged_mtime_ns = now_ns - 48 * hour_ns
        if idx == 4:
            slot1 = case_dir / slot_names[0]
            slot1.write_bytes(target.read_bytes())
            os.utime(slot1, ns=(aged_mtime_ns, aged_mtime_ns))
        os.utime(selected, ns=(aged_mtime_ns, aged_mtime_ns))

        store.put_evaluation({"evaluation_id": "e5"})
        assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0", "e5"}
        assert selected.lstat().st_mtime_ns < target.lstat().st_mtime_ns

        assert selected not in store.sweep_stale_temps(now_ns=now_ns)
        assert sweep_local_temp(target, selected_name, apply=False) == "possible_recovery"
        assert selected.read_bytes() == raw_selected
        assert sweep_local_temp(target, selected_name, apply=True) == "possible_recovery"
        assert selected.read_bytes() == raw_selected
        assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0", "e5"}

    # 2. Concatenated maps, unverifiable data, safe removals, and preserved gates across all 4 slots
    #    (plus legacy 8-char and 32-hex siblings).
    check_names = (
        *slot_names,
        ".drift_evaluations.json.ab12_c34.tmp",
        f".drift_evaluations.json.{HEX}.tmp",
    )
    deep_json = ("[" * 260) + ("]" * 260)
    deep_payload = ('{"e0":' + deep_json + "}").encode("utf-8")
    lone_surrogate = b'{"e0":{"v":"\\ud800"}}'
    concat_diff = b'{"e0":{"evaluation_id":"e0"}}\n{"e9":{"evaluation_id":"e9"}}\n'
    concat_same = b'{"e0":{"evaluation_id":"e0"}}\n{"e5":{"evaluation_id":"e5"}}\n'
    trunc_single = b'{"e0":{"evaluation_id":"e0"'
    trunc_second = b'{"e0":{"evaluation_id":"e0"}}\n{"e1":'

    for name in check_names:
        case_dir = tmp_path / ("gates_" + name.replace(".", "_")) / "reconciliation-drift"
        case_dir.mkdir(parents=True)
        store = store_mod.ReconciliationDriftStore(case_dir)
        target = store.evaluations_path
        target.write_bytes(concat_same)
        lock_path = case_dir / ".drift_evaluations.json.lock"
        lock_path.touch()
        temp = case_dir / name

        def _age_temp(hours_ago: int, real_hours_ago: int = 1) -> None:
            os.utime(target, ns=(now_ns - real_hours_ago * hour_ns, now_ns - real_hours_ago * hour_ns))
            os.utime(temp, ns=(now_ns - hours_ago * hour_ns, now_ns - hours_ago * hour_ns))

        # Differing concatenated map & unverifiable content must be rejected in dry-run AND apply
        for payload in (concat_diff, lone_surrogate, deep_payload):
            temp.write_bytes(payload)
            _age_temp(48)
            assert sweep_local_temp(target, name, apply=False) == "possible_recovery"
            assert temp.read_bytes() == payload
            assert sweep_local_temp(target, name, apply=True) == "possible_recovery"
            assert temp.read_bytes() == payload

        # Unreadable candidate (non-root only) fails closed and stays intact
        if os.geteuid() != 0:
            temp.write_bytes(trunc_single)
            _age_temp(48)
            temp.chmod(0o000)
            try:
                assert sweep_local_temp(target, name, apply=False) == "possible_recovery"
                assert sweep_local_temp(target, name, apply=True) == "busy_or_unavailable"
                assert temp.exists()
            finally:
                temp.chmod(0o644)

        # Preserved age, mtime, lock, and identity gates even for corrupt/identical payloads
        temp.write_bytes(trunc_single)
        _age_temp(1, real_hours_ago=0)
        assert sweep_local_temp(target, name, apply=False) == "recent"
        assert sweep_local_temp(target, name, apply=True) == "recent"

        _age_temp(48, real_hours_ago=72)
        assert sweep_local_temp(target, name, apply=False) == "possible_recovery"
        assert sweep_local_temp(target, name, apply=True) == "possible_recovery"

        _age_temp(48, real_hours_ago=1)
        with lock_path.open("r+b") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert sweep_local_temp(target, name, apply=False) == "busy_or_unavailable"
            assert sweep_local_temp(target, name, apply=True) == "busy_or_unavailable"

        with temp.open("rb") as temp_fh:
            fcntl.flock(temp_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert sweep_local_temp(target, name, apply=True) == "busy_or_unavailable"

        hardlink = case_dir / "hardlink.keep"
        os.link(temp, hardlink)
        try:
            assert sweep_local_temp(target, name, apply=False) == "unsafe_identity"
            assert sweep_local_temp(target, name, apply=True) == "unsafe_identity"
        finally:
            hardlink.unlink()

        target.write_bytes(b"")
        _age_temp(48, real_hours_ago=1)
        assert sweep_local_temp(target, name, apply=False) == "unsafe_identity"
        assert sweep_local_temp(target, name, apply=True) == "unsafe_identity"
        target.write_bytes(concat_same)

        temp.unlink()
        temp.symlink_to(target)
        assert sweep_local_temp(target, name, apply=False) == "unsafe_identity"
        assert sweep_local_temp(target, name, apply=True) == "unsafe_identity"
        temp.unlink()

        # Safe removals: 48h truncated single/concat and 48h byte-identical single/concat
        single_bytes = b'{"e0":{"evaluation_id":"e0"}}\n'
        for target_bytes, temp_bytes in (
            (single_bytes, trunc_single),
            (single_bytes, trunc_second),
            (single_bytes, single_bytes),
            (concat_same, concat_same),
        ):
            target.write_bytes(target_bytes)
            temp.write_bytes(temp_bytes)
            _age_temp(48, real_hours_ago=1)
            assert sweep_local_temp(target, name, apply=False) == "eligible"
            assert temp.read_bytes() == temp_bytes
            assert sweep_local_temp(target, name, apply=True) == "removed"
            assert not temp.exists()
            assert target.read_bytes() == target_bytes

    # 3. Single-object drift state (consumer-worker-state.json): differing kept, corrupt/identical removed
    cs_dir = tmp_path / "consumer_case" / "reconciliation-drift"
    cs_dir.mkdir(parents=True)
    cs_target = cs_dir / "consumer-worker-state.json"
    cs_lock = cs_dir / ".consumer-worker-state.json.lock"
    cs_target.write_bytes(b'{"cursor":10}\n')
    cs_lock.touch()
    cs_temp = cs_dir / ".consumer-worker-state.json.gdh71twj.tmp"
    cs_temp.write_bytes(b'{"cursor":11}\n')
    os.utime(cs_target, ns=(now_ns - 1 * hour_ns, now_ns - 1 * hour_ns))
    os.utime(cs_temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    assert sweep_local_temp(cs_target, cs_temp.name, apply=False) == "possible_recovery"
    assert sweep_local_temp(cs_target, cs_temp.name, apply=True) == "possible_recovery"
    assert cs_temp.read_bytes() == b'{"cursor":11}\n'

    cs_temp.write_bytes(b'{"cursor":10}\n{"extra":1}\n')
    os.utime(cs_temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    assert sweep_local_temp(cs_target, cs_temp.name, apply=False) == "eligible"
    assert sweep_local_temp(cs_target, cs_temp.name, apply=True) == "removed"

    cs_temp.write_bytes(cs_target.read_bytes())
    os.utime(cs_temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    assert sweep_local_temp(cs_target, cs_temp.name, apply=False) == "eligible"
    assert sweep_local_temp(cs_target, cs_temp.name, apply=True) == "removed"

    # 4. Standalone CLI under /usr/bin/python3 with empty PYTHONPATH and foreign cwd (dotless fallback)
    cli_dir = tmp_path / "cli_case" / "reconciliation-drift"
    cli_dir.mkdir(parents=True)
    cli_target = cli_dir / "drift_evaluations.json"
    cli_lock = cli_dir / ".drift_evaluations.json.lock"
    cli_fb = cli_dir / "drift_evaluations.json.fallback.tmp"
    cli_target.write_bytes(b'{"e0":{"evaluation_id":"e0"},"e5":{"evaluation_id":"e5"}}\n')
    cli_lock.touch()
    cli_fb.write_bytes(b'{"e0":{"evaluation_id":"e0"},"e3":{"evaluation_id":"e3"}}\n')
    os.utime(cli_target, ns=(now_ns - 1 * hour_ns, now_ns - 1 * hour_ns))
    os.utime(cli_fb, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    cli_env = {"PATH": os.environ.get("PATH", "")}
    cli_script = str(REPO_ROOT / "scripts" / "measure_hosted_storage.py")

    for extra_args in ([], ["--apply"]):
        proc = subprocess.run(
            ["/usr/bin/python3", cli_script, "sweep-local", str(cli_target), cli_fb.name, *extra_args],
            cwd=str(tmp_path),
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
        assert proc.stdout.strip() == "possible_recovery"
        assert cli_fb.exists()

    cli_fb.write_bytes(b'{"e0":{"evaluation_id":"e0"')
    os.utime(cli_fb, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    dry = subprocess.run(
        ["/usr/bin/python3", cli_script, "sweep-local", str(cli_target), cli_fb.name],
        cwd=str(tmp_path),
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert dry.returncode == 0 and dry.stdout.strip() == "eligible" and cli_fb.exists()
    rem = subprocess.run(
        ["/usr/bin/python3", cli_script, "sweep-local", str(cli_target), cli_fb.name, "--apply"],
        cwd=str(tmp_path),
        env=cli_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert rem.returncode == 0 and rem.stdout.strip() == "removed" and not cli_fb.exists()


def test_reconciliation_drift_codex_repro_two_recent_corrupt_siblings_preserved_and_write_succeeds(
    tmp_path,
):
    import time

    now_ns = time.time_ns()
    case_dir = tmp_path / "codex_repro"
    case_dir.mkdir()
    target = case_dir / "drift_evaluations.json"
    tmp1 = case_dir / "drift_evaluations.json.tmp"
    tmp2 = case_dir / ".drift_evaluations.json.tmp"
    fb1 = case_dir / "drift_evaluations.json.fallback.tmp"
    fb2 = case_dir / "drift_evaluations.json.fallbk02.tmp"

    store_mod.ReconciliationDriftStore(case_dir).put_evaluation({"evaluation_id": "e1"})
    os.utime(target, ns=(now_ns - 120 * 10**9, now_ns - 120 * 10**9))
    tmp1.write_text("{", encoding="utf-8")
    os.utime(tmp1, ns=(now_ns - 180 * 10**9, now_ns - 180 * 10**9))
    tmp2.write_text("{", encoding="utf-8")
    os.utime(tmp2, ns=(now_ns - 60 * 10**9, now_ns - 60 * 10**9))

    restarted = store_mod.ReconciliationDriftStore(case_dir)
    restarted.put_evaluation({"evaluation_id": "e2"})

    assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e1", "e2"}
    assert tmp1.read_text(encoding="utf-8") == "{"
    assert tmp2.read_text(encoding="utf-8") == "{"
    assert not fb1.exists()
    assert not fb2.exists()
    assert sorted(n for n in _files(case_dir) if n.endswith(".tmp")) == sorted(
        [tmp1.name, tmp2.name]
    )


def test_reconciliation_drift_four_slot_bounds_reclaim_concurrency_and_nonregular_files(
    tmp_path,
    monkeypatch,
):
    import stat as _stat
    import subprocess
    import threading
    import time

    now_ns = time.time_ns()
    min_ns = 60 * 10**9
    hour_ns = 3600 * 10**9
    store_file = SERVICE_DIR / "store.py"

    def _crash_before_replace(case_dir: Path, eval_id: str) -> None:
        script = (
            "import importlib.util, os, sys\n"
            "for entry in (sys.argv[1], sys.argv[2]):\n"
            "    if entry not in sys.path:\n"
            "        sys.path.insert(0, entry)\n"
            "spec = importlib.util.spec_from_file_location('rd_child_4slot', sys.argv[3])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules[spec.name] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "mod.os.replace = lambda _src, _dst: os._exit(99)\n"
            "s = mod.ReconciliationDriftStore(sys.argv[4])\n"
            "s.put_evaluation({'evaluation_id': sys.argv[5]})\n"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(SERVICE_DIR),
                str(REPO_ROOT),
                str(store_file),
                str(case_dir),
                eval_id,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 99, (proc.returncode, proc.stdout, proc.stderr)

    def _fail_replace(_src, _dst):
        raise OSError("replace failed")

    # 1. Three crashes occupy tmp1, tmp2, fallback1; failure cleans fallbk02; healthy write succeeds.
    for aged in (False, True):
        case_dir = tmp_path / ("three_crash_aged" if aged else "three_crash_fresh")
        case_dir.mkdir()
        target = case_dir / "drift_evaluations.json"
        tmp1 = case_dir / "drift_evaluations.json.tmp"
        tmp2 = case_dir / ".drift_evaluations.json.tmp"
        fb1 = case_dir / "drift_evaluations.json.fallback.tmp"
        fb2 = case_dir / "drift_evaluations.json.fallbk02.tmp"

        store_mod.ReconciliationDriftStore(case_dir).put_evaluation({"evaluation_id": "e0"})
        _crash_before_replace(case_dir, "e1")
        raw_tmp1 = tmp1.read_bytes()
        _crash_before_replace(case_dir, "e2")
        raw_tmp2 = tmp2.read_bytes()
        _crash_before_replace(case_dir, "e3")
        raw_fb1 = fb1.read_bytes()
        assert tmp1.read_bytes() == raw_tmp1
        assert tmp2.read_bytes() == raw_tmp2
        assert set(json.loads(raw_fb1.decode("utf-8"))) == {"e0", "e3"}
        assert not fb2.exists()
        assert sorted(n for n in _files(case_dir) if n.endswith(".tmp")) == sorted(
            [tmp1.name, tmp2.name, fb1.name]
        )

        if aged:
            os.utime(target, ns=(now_ns - 1 * min_ns, now_ns - 1 * min_ns))
            for p in (tmp1, tmp2, fb1):
                os.utime(p, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

        restarted = store_mod.ReconciliationDriftStore(case_dir)
        monkeypatch.setattr(store_mod.os, "replace", _fail_replace)
        try:
            restarted.put_evaluation({"evaluation_id": "e4"})
        except OSError as exc:
            assert "replace failed" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("expected OSError from os.replace")
        monkeypatch.undo()

        assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0"}
        assert tmp1.read_bytes() == raw_tmp1
        assert tmp2.read_bytes() == raw_tmp2
        assert fb1.read_bytes() == raw_fb1
        assert not fb2.exists()

        restarted_ok = store_mod.ReconciliationDriftStore(case_dir)
        restarted_ok.put_evaluation({"evaluation_id": "e4"})
        assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0", "e4"}
        assert tmp1.read_bytes() == raw_tmp1
        assert tmp2.read_bytes() == raw_tmp2
        assert fb1.read_bytes() == raw_fb1
        assert not fb2.exists()

    # 2. Full 4-slot crash progression, fail-closed (fresh & 48h valid differing), and safe reclaim.
    full_dir = tmp_path / "full_four_slots"
    full_dir.mkdir()
    target = full_dir / "drift_evaluations.json"
    tmp1 = full_dir / "drift_evaluations.json.tmp"
    tmp2 = full_dir / ".drift_evaluations.json.tmp"
    fb1 = full_dir / "drift_evaluations.json.fallback.tmp"
    fb2 = full_dir / "drift_evaluations.json.fallbk02.tmp"
    slots = (tmp1, tmp2, fb1, fb2)

    store_mod.ReconciliationDriftStore(full_dir).put_evaluation({"evaluation_id": "e0"})
    raw_slots: dict[Path, bytes] = {}
    for idx, slot_path in enumerate(slots, start=1):
        eval_id = f"e{idx}"
        _crash_before_replace(full_dir, eval_id)
        tmp_names = sorted(n for n in _files(full_dir) if n.endswith(".tmp"))
        assert tmp_names == sorted(p.name for p in slots[:idx])
        for prev_path, prev_bytes in raw_slots.items():
            assert prev_path.read_bytes() == prev_bytes
        raw_slots[slot_path] = slot_path.read_bytes()
        assert set(json.loads(raw_slots[slot_path].decode("utf-8"))) == {"e0", eval_id}

    fresh_full = store_mod.ReconciliationDriftStore(full_dir)
    try:
        fresh_full.put_evaluation({"evaluation_id": "e5"})
    except FileExistsError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected FileExistsError when all 4 fresh slots hold recovery files")
    assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0"}
    for slot_path, prev_bytes in raw_slots.items():
        assert slot_path.read_bytes() == prev_bytes

    os.utime(target, ns=(now_ns - 1 * min_ns, now_ns - 1 * min_ns))
    for slot_path in slots:
        os.utime(slot_path, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    aged_full = store_mod.ReconciliationDriftStore(full_dir)
    assert aged_full.sweep_stale_temps(now_ns=now_ns) == []
    try:
        aged_full.put_evaluation({"evaluation_id": "e6"})
    except FileExistsError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected FileExistsError when all 4 aged slots hold valid recovery files")
    assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0"}
    for slot_path, prev_bytes in raw_slots.items():
        assert slot_path.read_bytes() == prev_bytes

    # Safe reclaim on SAME store instance: 48h corrupt fallback1 frees slot; other 3 preserved.
    fb1.write_text('{"e0":{"evaluation_id":"e0"', encoding="utf-8")
    os.utime(fb1, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    aged_full.put_evaluation({"evaluation_id": "e7"})
    assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0", "e7"}
    assert not fb1.exists()
    for kept_slot in (tmp1, tmp2, fb2):
        assert kept_slot.read_bytes() == raw_slots[kept_slot]

    # Safe reclaim on SAME store instance: 48h byte-identical fallbk02 frees slot; other 3 preserved.
    target_bytes = target.read_bytes()
    fb1.write_bytes(raw_slots[fb1])
    fb2.write_bytes(target_bytes)
    os.utime(fb1, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    os.utime(fb2, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
    aged_full.put_evaluation({"evaluation_id": "e8"})
    assert set(json.loads(target.read_text(encoding="utf-8"))) == {"e0", "e7", "e8"}
    assert not fb2.exists()
    for kept_slot in (tmp1, tmp2, fb1):
        assert kept_slot.read_bytes() == raw_slots[kept_slot]

    # 3. Concurrent writes with slots 1 & 2 occupied serialize cleanly via fallback1.
    conc_dir = tmp_path / "concurrent_fallback"
    conc_dir.mkdir()
    conc_store = store_mod.ReconciliationDriftStore(conc_dir)
    conc_store.put_evaluation({"evaluation_id": "e0"})
    c_tmp1 = conc_dir / "drift_evaluations.json.tmp"
    c_tmp2 = conc_dir / ".drift_evaluations.json.tmp"
    c_raw1 = b'{"e0":{"evaluation_id":"e0"},"keep1":{"evaluation_id":"keep1"}}\n'
    c_raw2 = b'{"e0":{"evaluation_id":"e0"},"keep2":{"evaluation_id":"keep2"}}\n'
    c_tmp1.write_bytes(c_raw1)
    c_tmp2.write_bytes(c_raw2)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _writer(eval_id: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            store_mod.ReconciliationDriftStore(conc_dir, _sweep_on_init=False).put_evaluation(
                {"evaluation_id": eval_id}
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_writer, args=("c1",))
    t2 = threading.Thread(target=_writer, args=("c2",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not errors, errors
    assert set(json.loads((conc_dir / "drift_evaluations.json").read_text(encoding="utf-8"))) == {
        "e0",
        "c1",
        "c2",
    }
    assert c_tmp1.read_bytes() == c_raw1
    assert c_tmp2.read_bytes() == c_raw2
    assert sorted(n for n in _files(conc_dir) if n.endswith(".tmp")) == sorted(
        [c_tmp1.name, c_tmp2.name]
    )

    # 4. Non-regular entries: 3 occupied succeeds via slot 4; 4 occupied fails closed without hanging.
    nr_three = tmp_path / "nonregular_three"
    nr_three.mkdir()
    keep_three = nr_three / "keep.json"
    keep_three.write_text("keep-me", encoding="utf-8")
    n3_s1 = nr_three / "drift_evaluations.json.tmp"
    n3_s2 = nr_three / ".drift_evaluations.json.tmp"
    n3_s3 = nr_three / "drift_evaluations.json.fallback.tmp"
    n3_s4 = nr_three / "drift_evaluations.json.fallbk02.tmp"
    n3_s1.symlink_to(keep_three)
    n3_s2.symlink_to(nr_three / "missing.json")
    n3_s3.mkdir()
    store_mod.ReconciliationDriftStore(nr_three).put_evaluation({"evaluation_id": "nr1"})
    assert set(json.loads((nr_three / "drift_evaluations.json").read_text(encoding="utf-8"))) == {"nr1"}
    assert keep_three.read_text(encoding="utf-8") == "keep-me"
    assert n3_s1.is_symlink()
    assert n3_s2.is_symlink() and not n3_s2.exists()
    assert n3_s3.is_dir()
    assert not n3_s4.exists()

    nr_four = tmp_path / "nonregular_four"
    nr_four.mkdir()
    keep_four = nr_four / "keep.json"
    keep_four.write_text("keep-four", encoding="utf-8")
    n4_target = nr_four / "drift_evaluations.json"
    store_mod.ReconciliationDriftStore(nr_four).put_evaluation({"evaluation_id": "seed"})
    n4_s1 = nr_four / "drift_evaluations.json.tmp"
    n4_s2 = nr_four / ".drift_evaluations.json.tmp"
    n4_s3 = nr_four / "drift_evaluations.json.fallback.tmp"
    n4_s4 = nr_four / "drift_evaluations.json.fallbk02.tmp"
    n4_s1.symlink_to(keep_four)
    n4_s2.symlink_to(nr_four / "dangling.json")
    n4_s3.mkdir()
    os.mkfifo(n4_s4)

    nr_script = (
        "import importlib.util, sys\n"
        "for entry in (sys.argv[1], sys.argv[2]):\n"
        "    if entry not in sys.path:\n"
        "        sys.path.insert(0, entry)\n"
        "spec = importlib.util.spec_from_file_location('rd_nr_four', sys.argv[3])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "try:\n"
        "    mod.ReconciliationDriftStore(sys.argv[4]).put_evaluation({'evaluation_id': 'blocked'})\n"
        "except FileExistsError:\n"
        "    raise SystemExit(42)\n"
        "raise SystemExit(1)\n"
    )
    nr_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            nr_script,
            str(SERVICE_DIR),
            str(REPO_ROOT),
            str(store_file),
            str(nr_four),
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert nr_proc.returncode == 42, (nr_proc.returncode, nr_proc.stdout, nr_proc.stderr)
    assert set(json.loads(n4_target.read_text(encoding="utf-8"))) == {"seed"}
    assert keep_four.read_text(encoding="utf-8") == "keep-four"
    assert n4_s1.is_symlink()
    assert n4_s2.is_symlink() and not n4_s2.exists()
    assert n4_s3.is_dir()
    assert _stat.S_ISFIFO(os.lstat(n4_s4).st_mode)
