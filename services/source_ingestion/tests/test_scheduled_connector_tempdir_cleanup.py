"""The scheduled-connector fixtures must not leave temp directories behind."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PREFIX = "source_ingest_scheduled_"

_INNER = textwrap.dedent(
    """
    from services.source_ingestion.tests.test_scheduled_connector import client  # noqa: F401


    def test_passes(client):
        http, tempdir, module = client
        assert tempdir.is_dir()


    def test_fails(client):
        http, tempdir, module = client
        assert tempdir.is_dir()
        raise AssertionError("deliberate failure")
    """
)


def _run_inner_pytest(
    tmp_path: Path,
    source: str,
    selector: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    inner_dir = tmp_path / "inner"
    inner_dir.mkdir(exist_ok=True)
    inner = inner_dir / "test_inner_tempdir_probe.py"
    inner.write_text(source)
    env = {**__import__("os").environ, "TMPDIR": str(scratch), "PYTHONPATH": str(_REPO_ROOT)}
    if extra_env:
        env.update(extra_env)
    target = f"{inner}::{selector}" if selector else str(inner)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(_REPO_ROOT), target],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    return result, scratch


@pytest.mark.parametrize("selector", ["test_passes", "test_fails"])
def test_client_fixture_removes_its_tempdir(tmp_path: Path, selector: str) -> None:
    result, scratch = _run_inner_pytest(tmp_path, _INNER, selector)
    expected_rc = 1 if selector == "test_fails" else 0
    assert result.returncode == expected_rc, result.stdout + result.stderr
    leftovers = sorted(p.name for p in scratch.iterdir() if p.name.startswith(_PREFIX))
    assert leftovers == [], f"fixture left temp directories behind: {leftovers}"


def test_client_fixture_quiesces_delayed_integrity_check_before_rmtree(tmp_path: Path) -> None:
    """Reproduces the 2026-12-03 CI race where distillation-queue-quick-check outlives a fast test.

    Synchronizes both the initial and reloaded background SQLite quick-check threads so both are
    proven blocked inside ``DistillationJobQueue._connect`` at teardown entry, releases each worker
    only after teardown actually blocks in ``Thread.join`` for that thread, and asserts that both
    workers complete before ``shutil.rmtree`` runs without ``ignore_errors=True``.
    """
    inner = textwrap.dedent(
        """
        from contextlib import contextmanager
        import importlib
        import shutil
        import threading
        from pathlib import Path

        from services.source_ingestion.distillation_worker import DistillationJobQueue
        from services.source_ingestion.tests.test_scheduled_connector import client  # noqa: F401

        _orig_connect = DistillationJobQueue._connect
        _orig_join = threading.Thread.join
        _orig_rmtree = shutil.rmtree

        _lock = threading.Lock()
        _teardown_entered = threading.Event()
        _worker_sync = {}
        _worker_order = []
        _events = []
        _recorded = {
            "initial_tid": None,
            "reloaded_tid": None,
            "alive_at_teardown_entry": {},
            "blocked_at_teardown_entry": {},
            "join_attempted_tids": [],
            "alive_at_join": {},
            "completed_before_rmtree": [],
            "rmtree_calls": 0,
            "alive_at_rmtree": [],
            "ignore_errors_values": [],
        }

        def _sync_for(thread):
            tid = id(thread)
            with _lock:
                state = _worker_sync.get(tid)
                if state is None:
                    state = {
                        "thread": thread,
                        "entered": threading.Event(),
                        "release": threading.Event(),
                        "completed": threading.Event(),
                        "release_already_set_on_entry": None,
                    }
                    _worker_sync[tid] = state
                    _worker_order.append(tid)
                return state

        @contextmanager
        def _delayed_connect(self):
            thread = threading.current_thread()
            if thread.name == "distillation-queue-quick-check":
                state = _sync_for(thread)
                release = state["release"]
                entered = state["entered"]
                completed = state["completed"]
                with _lock:
                    state["release_already_set_on_entry"] = release.is_set()
                    _events.append(("worker_entered", id(thread)))
                entered.set()
                released = release.wait(timeout=10.0)
                if not released:
                    with _lock:
                        _events.append(("worker_wait_timeout", id(thread)))
                try:
                    with _orig_connect(self) as conn:
                        yield conn
                finally:
                    with _lock:
                        _events.append(("worker_completed", id(thread)))
                    completed.set()
            else:
                with _orig_connect(self) as conn:
                    yield conn

        def _observed_join(self, timeout=None):
            join_returned = None
            if self.name == "distillation-queue-quick-check" and _teardown_entered.is_set():
                state = _sync_for(self)
                tid = id(self)
                release = state["release"]
                with _lock:
                    _recorded["join_attempted_tids"].append(tid)
                    if tid not in _recorded["alive_at_join"]:
                        _recorded["alive_at_join"][tid] = self.is_alive()
                    _events.append(("teardown_join_start", tid))
                if not release.is_set():
                    join_returned = threading.Event()

                    def _release_if_join_blocks(ev=join_returned, rel=release):
                        if not ev.wait(timeout=0.05):
                            rel.set()

                    threading.Thread(
                        target=_release_if_join_blocks,
                        name="test-release-integrity-on-join",
                        daemon=True,
                    ).start()
            try:
                return _orig_join(self, timeout=timeout)
            finally:
                if join_returned is not None:
                    join_returned.set()

        def _observed_rmtree(path, ignore_errors=False, *args, **kwargs):
            if Path(path).name.startswith("source_ingest_scheduled_"):
                with _lock:
                    _recorded["rmtree_calls"] += 1
                    _recorded["ignore_errors_values"].append(bool(ignore_errors))
                    _recorded["completed_before_rmtree"] = [
                        tid for tid in _worker_order if _worker_sync[tid]["completed"].is_set()
                    ]
                    _events.append(("rmtree", Path(path).name))
                for t in threading.enumerate():
                    if t.is_alive() and t.name in ("distillation-queue-quick-check", "snapshot-universe-sweep"):
                        _recorded["alive_at_rmtree"].append(t.name)
            return _orig_rmtree(path, ignore_errors=ignore_errors, *args, **kwargs)

        DistillationJobQueue._connect = _delayed_connect
        threading.Thread.join = _observed_join
        shutil.rmtree = _observed_rmtree

        def test_fast_pass_with_reload(client):
            http, tempdir, module = client
            assert tempdir.is_dir()

            initial_thread = module.runtime.distillation_job_queue._integrity_thread
            assert initial_thread is not None
            initial_state = _sync_for(initial_thread)
            assert initial_state["entered"].wait(timeout=5.0), "initial integrity worker did not reach connect gate"

            reloaded = importlib.reload(module)
            reloaded_thread = reloaded.runtime.distillation_job_queue._integrity_thread
            assert reloaded_thread is not None
            assert reloaded_thread is not initial_thread
            reloaded_state = _sync_for(reloaded_thread)
            assert reloaded_state["entered"].wait(timeout=5.0), "reloaded integrity worker did not reach connect gate"

            initial_tid = id(initial_thread)
            reloaded_tid = id(reloaded_thread)
            _recorded["initial_tid"] = initial_tid
            _recorded["reloaded_tid"] = reloaded_tid
            for label, thread, state in (
                ("initial", initial_thread, initial_state),
                ("reloaded", reloaded_thread, reloaded_state),
            ):
                _recorded["alive_at_teardown_entry"][label] = thread.is_alive()
                _recorded["blocked_at_teardown_entry"][label] = (
                    thread.is_alive()
                    and state["entered"].is_set()
                    and not state["release"].is_set()
                    and not state["completed"].is_set()
                )
            _teardown_entered.set()

        def test_verify_teardown_ordering():
            try:
                initial_tid = _recorded["initial_tid"]
                reloaded_tid = _recorded["reloaded_tid"]
                assert initial_tid is not None and reloaded_tid is not None
                assert initial_tid != reloaded_tid

                assert _worker_sync[initial_tid]["release_already_set_on_entry"] is False
                assert _worker_sync[reloaded_tid]["release_already_set_on_entry"] is False
                assert _recorded["alive_at_teardown_entry"] == {"initial": True, "reloaded": True}
                assert _recorded["blocked_at_teardown_entry"] == {"initial": True, "reloaded": True}

                assert initial_tid in _recorded["join_attempted_tids"]
                assert reloaded_tid in _recorded["join_attempted_tids"]
                assert _recorded["alive_at_join"][initial_tid] is True
                assert _recorded["alive_at_join"][reloaded_tid] is True

                assert _recorded["rmtree_calls"] == 1
                assert _recorded["ignore_errors_values"] == [False]
                assert _recorded["alive_at_rmtree"] == []
                assert set(_recorded["completed_before_rmtree"]) == {initial_tid, reloaded_tid}

                rmtree_idx = next(i for i, ev in enumerate(_events) if ev[0] == "rmtree")
                for tid in (initial_tid, reloaded_tid):
                    entered_idx = _events.index(("worker_entered", tid))
                    join_idx = _events.index(("teardown_join_start", tid))
                    completed_idx = _events.index(("worker_completed", tid))
                    assert entered_idx < join_idx < completed_idx < rmtree_idx, _events
            finally:
                for state in _worker_sync.values():
                    state["release"].set()
        """
    )
    result, scratch = _run_inner_pytest(tmp_path, inner, "")
    assert result.returncode == 0, result.stdout + result.stderr
    leftovers = sorted(p.name for p in scratch.iterdir() if p.name.startswith(_PREFIX))
    assert leftovers == [], f"fixture left temp directories behind: {leftovers}"


def test_client_fixture_removes_tempdir_on_setup_interruption(tmp_path: Path) -> None:
    """Interrupting setup after create_runtime() starts background threads still removes tempdir and restores env."""
    sentinel = "/sentinel/source-ingest-before-setup"
    inner = textwrap.dedent(
        f"""
        import os
        import threading
        import fastapi

        from services.source_ingestion.tests.test_scheduled_connector import client  # noqa: F401

        _orig_fastapi = fastapi.FastAPI
        _interrupted = {{"fired": False}}

        def _failing_fastapi(*args, **kwargs):
            if not _interrupted["fired"]:
                _interrupted["fired"] = True
                raise RuntimeError("simulated setup interruption after runtime init")
            return _orig_fastapi(*args, **kwargs)

        fastapi.FastAPI = _failing_fastapi

        def test_setup_interrupted(client):
            raise AssertionError("body must not run when setup fails")

        def test_env_and_threads_restored_after_setup_interruption():
            assert _interrupted["fired"] is True
            assert os.environ.get("SOURCE_INGEST_DATA_DIR") == {sentinel!r}
            alive = [
                t.name
                for t in threading.enumerate()
                if t.is_alive() and t.name in ("distillation-queue-quick-check", "snapshot-universe-sweep")
            ]
            assert alive == []
        """
    )
    result, scratch = _run_inner_pytest(
        tmp_path,
        inner,
        "",
        extra_env={"SOURCE_INGEST_DATA_DIR": sentinel},
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "simulated setup interruption after runtime init" in (result.stdout + result.stderr)
    assert "1 passed" in (result.stdout + result.stderr), result.stdout + result.stderr
    leftovers = sorted(p.name for p in scratch.iterdir() if p.name.startswith(_PREFIX))
    assert leftovers == [], f"fixture left temp directories behind on setup interruption: {leftovers}"


def test_client_fixture_surfaces_rmtree_failure_and_restores_env(tmp_path: Path) -> None:
    """Teardown rmtree errors must remain observable (never swallowed by ignore_errors) while env still restores."""
    sentinel = "/sentinel/source-ingest-before-rmtree-error"
    inner = textwrap.dedent(
        f"""
        import os
        import shutil
        from pathlib import Path

        from services.source_ingestion.tests.test_scheduled_connector import client  # noqa: F401

        _orig_rmtree = shutil.rmtree
        _failed_paths = []

        def _failing_rmtree(path, *args, **kwargs):
            if Path(path).name.startswith("source_ingest_scheduled_"):
                _failed_paths.append(Path(path))
                raise OSError("simulated rmtree failure")
            return _orig_rmtree(path, *args, **kwargs)

        shutil.rmtree = _failing_rmtree

        def test_passes_but_rmtree_fails(client):
            http, tempdir, module = client
            assert tempdir.is_dir()

        def test_env_still_restored_after_teardown_error():
            assert len(_failed_paths) == 1
            assert os.environ.get("SOURCE_INGEST_DATA_DIR") == {sentinel!r}
            for p in _failed_paths:
                if p.exists():
                    _orig_rmtree(p)
        """
    )
    result, scratch = _run_inner_pytest(
        tmp_path,
        inner,
        "",
        extra_env={"SOURCE_INGEST_DATA_DIR": sentinel},
    )
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "simulated rmtree failure" in output, output
    assert "2 passed" in output and "1 error" in output, output
    leftovers = sorted(p.name for p in scratch.iterdir() if p.name.startswith(_PREFIX))
    assert leftovers == [], f"test cleanup left scratch directories behind: {leftovers}"
