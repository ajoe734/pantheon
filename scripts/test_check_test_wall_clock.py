"""Tests for scripts/check_test_wall_clock.py (task TEST-WALL-CLOCK-GUARD-20261209)."""
from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

from scripts import check_test_wall_clock as w


def flagged(src: str) -> list[tuple[int, str]]:
    return w.flagged_in_source(textwrap.dedent(src))


def test_direct_clock_assertion_is_flagged():
    assert flagged("""
        import time
        def test_a():
            started = time.monotonic()
            assert time.monotonic() - started < 1
    """) == [(5, "test_a")]


def test_assertion_through_local_name_is_flagged():
    assert flagged("""
        import time
        def test_a():
            t0 = time.perf_counter()
            work()
            elapsed = time.perf_counter() - t0
            assert elapsed < 0.25, f"took {elapsed}"
    """) == [(7, "test_a")]


def test_assertion_through_same_module_helper_is_flagged():
    assert flagged("""
        import time
        def _timed(fn):
            s = time.monotonic()
            fn()
            return time.monotonic() - s
        class T:
            def test_a(self):
                took = _timed(lambda: 1)
                assert took < 2
    """) == [(10, "T.test_a")]


def test_unittest_assert_methods_are_flagged():
    got = flagged("""
        import time
        class T:
            def test_a(self):
                s = time.time()
                e = time.time() - s
                self.assertLess(e, 1.0)
                self.assertLessEqual(e, 1.0, "msg")
    """)
    assert got == [(7, "T.test_a"), (8, "T.test_a")]


def test_from_import_datetime_and_loop_time_are_flagged():
    got = flagged("""
        from time import perf_counter as pc
        from datetime import datetime
        import asyncio
        def test_a():
            assert pc() < 5
        def test_b():
            assert datetime.now() < LIMIT
        def test_c(loop):
            assert loop.time() < 3
        def test_d():
            assert asyncio.get_running_loop().time() < 3
    """)
    assert [q for _, q in got] == ["test_a", "test_b", "test_c", "test_d"]


def test_patched_clock_is_not_flagged():
    assert flagged("""
        import time
        def test_a(monkeypatch):
            clock = [0.0]
            monkeypatch.setattr(time, "monotonic", lambda: clock[0])
            started = time.monotonic()
            clock[0] = 5.0
            assert time.monotonic() - started == 5.0
    """) == []


def test_injected_clock_is_not_flagged():
    assert flagged("""
        import time
        def test_a(monkeypatch):
            clock = [0.0]
            monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
            obj = Thing(clock=lambda: clock[0])
            clock[0] += 5
            elapsed = clock[0] - 0.0
            assert elapsed < 10
            assert obj.now() == 5
    """) == []


def test_wait_timeouts_are_not_flagged():
    assert flagged("""
        import time
        def test_a(ev, thread, fut):
            assert ev.wait(timeout=5)
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert fut.result(timeout=5) == 1
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pass
    """) == []


def test_clock_in_token_dict_or_unrelated_call_is_not_flagged():
    assert flagged("""
        import time
        def _token():
            return {"exp": time.time() + 3600, "sub": "x"}
        def test_a():
            tok = _token()
            assert tok["sub"] == "x"
            assert make(exp=time.time() + 5).ok
    """) == []


def test_fresh_name_and_non_clock_assert_not_flagged():
    assert flagged("""
        import time
        def test_a():
            started = time.monotonic()
            n = 3
            assert n < 5
    """) == []


def _repo(tmp_path: Path, files: dict[str, str], exempt: list[str] = (), baseline: dict | None = None) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src))
    inv = tmp_path / "docs/operations/ci-test-inventory.json"
    inv.parent.mkdir(parents=True, exist_ok=True)
    inv.write_text(json.dumps({"exemptions": [{"path": e, "owner": "o", "reason": "r"} for e in exempt]}))
    for area, doc in (baseline or {}).items():
        b = tmp_path / w.BASELINE_DIR / f"{area}.json"
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_text(json.dumps({"schema_version": 1, "area": area, "entries": doc}))
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


BAD = """
    import time
    def test_a():
        s = time.monotonic()
        assert time.monotonic() - s < 1
"""


def _entry(path, func="test_a", count=1, **kw):
    e = {"path": path, "function": func, "count": count, "sweep_task": "TEST-WALL-CLOCK-SWEEP-TOOLING-20261209"}
    e.update(kw)
    return e


def test_new_violation_fails_and_points_to_readme(tmp_path):
    root = _repo(tmp_path, {"scripts/test_x.py": BAD})
    errors = w.check(root)
    assert len(errors) == 1 and "scripts/test_x.py:5" in errors[0] and w.README in errors[0]


def test_baselined_violation_passes(tmp_path):
    root = _repo(tmp_path, {"scripts/test_x.py": BAD}, baseline={"tooling": [_entry("scripts/test_x.py")]})
    assert w.check(root) == []


def test_count_over_baseline_fails(tmp_path):
    two = """
        import time
        def test_a():
            s = time.monotonic()
            assert time.monotonic() - s < 1
            assert time.monotonic() - s < 2
    """
    root = _repo(tmp_path, {"scripts/test_x.py": two}, baseline={"tooling": [_entry("scripts/test_x.py")]})
    errors = w.check(root)
    assert len(errors) == 1 and "2 assertion(s)" in errors[0] and "allows 1" in errors[0]


def test_stale_entries_fail(tmp_path):
    clean = "def test_a():\n    assert 1\n"
    root = _repo(tmp_path, {"scripts/test_x.py": clean}, baseline={"tooling": [
        _entry("scripts/test_x.py"),              # function has no flagged assertion
        _entry("scripts/test_gone.py"),           # file is gone
    ]})
    errors = w.check(root)
    assert len(errors) == 2 and all("stale" in e or "gone" in e for e in errors)


def test_count_higher_than_found_fails(tmp_path):
    root = _repo(tmp_path, {"scripts/test_x.py": BAD}, baseline={"tooling": [_entry("scripts/test_x.py", count=3)]})
    errors = w.check(root)
    assert len(errors) == 1 and "counts 3 but 1 found" in errors[0]


def test_allowed_entry_with_reason_passes_and_without_reason_fails(tmp_path):
    ok = _repo(tmp_path / "a", {"scripts/test_x.py": BAD},
               baseline={"tooling": [_entry("scripts/test_x.py", allowed=True, reason="stored timestamp")]})
    assert w.check(ok) == []
    bad = _repo(tmp_path / "b", {"scripts/test_x.py": BAD},
                baseline={"tooling": [_entry("scripts/test_x.py", allowed=True)]})
    assert any("without a reason" in e for e in w.check(bad))


def test_exempt_file_is_not_scanned(tmp_path):
    root = _repo(tmp_path, {"scripts/test_x.py": BAD}, exempt=["scripts/test_x.py"])
    assert w.scan_files(root) == []
    assert w.check(root) == []


def test_area_table_and_wrong_area_entry(tmp_path):
    assert w.area_of("services/control-plane/bff/tests/test_a.py") == "bff"
    assert w.area_of(".orchestrator/test_a.py") == "tooling"
    assert w.area_of("scripts/test_a.py") == "tooling"
    assert w.area_of("services/search/tests/test_a.py") == "source-data"
    assert w.area_of("services/persona/test_a.py") == "other"
    assert w.area_of("tests/test_a.py") == "other"
    root = _repo(tmp_path, {"scripts/test_x.py": BAD}, baseline={"bff": [_entry("scripts/test_x.py")]})
    assert any("belongs to area tooling" in e for e in w.check(root))



def test_awaited_helper_and_asyncio_run_are_flagged():
    got = flagged("""
        import asyncio, time
        async def _timed(c):
            s = time.perf_counter()
            await c
            return time.perf_counter() - s
        async def test_a():
            took = await _timed(1)
            assert took < 1
        def test_b():
            took = asyncio.run(_timed(1))
            assert took < 1
        def test_c():
            result, elapsed = asyncio.run(_pair())
            assert elapsed < 1
        async def _pair():
            s = time.monotonic()
            return 1, time.monotonic() - s
    """)
    assert [q for _, q in got] == ["test_a", "test_b", "test_c"]


def test_all_any_and_awaited_clock_in_assertion_are_flagged():
    got = flagged("""
        import time
        def test_a():
            ds = []
            for _ in range(3):
                s = time.monotonic()
                ds.append(time.monotonic() - s)
            assert all(d < 1 for d in ds)
            assert any(d < 1 for d in ds)
    """)
    assert [q for _, q in got] == ["test_a", "test_a"]


def test_nested_function_recording_into_free_variable_is_flagged():
    assert flagged("""
        import time
        def test_a():
            durations = {}
            def wait(name):
                s = time.monotonic()
                durations[name] = time.monotonic() - s
            wait("x")
            assert durations["x"] >= 1
    """) == [(9, "test_a")]


def test_patching_time_on_another_object_does_not_suppress_real_clock():
    assert flagged("""
        import time
        def test_a(monkeypatch, other):
            monkeypatch.setattr(other, "time", lambda: 1)
            s = time.perf_counter()
            elapsed = time.perf_counter() - s
            assert elapsed < 1800
    """) == [(7, "test_a")]


def test_clock_in_replacement_value_does_not_suppress_real_clock():
    assert flagged("""
        import time
        def test_a(monkeypatch, other):
            monkeypatch.setattr(other, "now", time.monotonic)
            s = time.monotonic()
            assert time.monotonic() - s < 5
    """) == [(6, "test_a")]


def test_patching_time_module_clock_is_not_flagged():
    assert flagged("""
        import time
        def test_a(monkeypatch):
            monkeypatch.setattr(time, "monotonic", lambda: 1.0)
            assert time.monotonic() - 0.5 < 1
    """) == []
