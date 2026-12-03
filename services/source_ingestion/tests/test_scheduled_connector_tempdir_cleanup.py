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

    Delays the background SQLite quick-check so it is still running when the test body returns
    and asserts that fixture teardown stops/joins all tempdir background threads before calling
    shutil.rmtree without ignore_errors=True.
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
        _orig_rmtree = shutil.rmtree
        _release = threading.Event()
        _recorded = {"rmtree_calls": 0, "alive_at_rmtree": [], "ignore_errors_values": []}

        @contextmanager
        def _delayed_connect(self):
            if threading.current_thread().name == "distillation-queue-quick-check":
                _release.wait(timeout=5.0)
            with _orig_connect(self) as conn:
                yield conn

        def _observed_rmtree(path, ignore_errors=False, *args, **kwargs):
            if Path(path).name.startswith("source_ingest_scheduled_"):
                _recorded["rmtree_calls"] += 1
                _recorded["ignore_errors_values"].append(bool(ignore_errors))
                for t in threading.enumerate():
                    if t.is_alive() and t.name in ("distillation-queue-quick-check", "snapshot-universe-sweep"):
                        _recorded["alive_at_rmtree"].append(t.name)
            return _orig_rmtree(path, ignore_errors=ignore_errors, *args, **kwargs)

        DistillationJobQueue._connect = _delayed_connect
        shutil.rmtree = _observed_rmtree
        _timer = threading.Timer(0.15, _release.set)
        _timer.daemon = True
        _timer.start()

        def test_fast_pass_with_reload(client):
            http, tempdir, module = client
            assert tempdir.is_dir()
            importlib.reload(module)

        def test_verify_teardown_ordering():
            assert _recorded["rmtree_calls"] == 1
            assert _recorded["ignore_errors_values"] == [False]
            assert _recorded["alive_at_rmtree"] == []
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
