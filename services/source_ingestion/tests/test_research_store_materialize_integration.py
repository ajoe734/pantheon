"""Offline reader integration against real LocalDirBackend publications."""
from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.source_ingestion.research_store import manifest as mf
from services.source_ingestion.research_store import materialize as cache
from services.source_ingestion.research_store.backends import Backend, ContentMismatch, LocalDirBackend
from services.source_ingestion.research_store.publish import DEFAULT_FAMILY, publish

BARS = "daily_bars"
FLOW = "keyed/tw_institutional_flow"
DESCRIPTION = ".research_store_version.json"


@pytest.fixture
def published(tmp_path):
    store = tmp_path / "input"
    backend = LocalDirBackend(tmp_path / "published")
    for dataset in (BARS, FLOW):
        (store / dataset).mkdir(parents=True)
        (store / dataset / "shared").write_bytes(b"shared")
    (store / FLOW / "flow").write_bytes(b"flow")
    part = store / BARS / "part"
    part.write_bytes(b"one")
    first = publish(store, backend, reason="initial_import")
    part.write_bytes(b"two")
    second = publish(store, backend)
    assert first.datasets == second.datasets == 2
    assert first.version_id == second.parent_version_id
    yield backend, tmp_path / "cache", first.version_id, second.version_id
    assert backend.list("verified/") == []


def _object(root, data):
    return root / mf.object_name(mf.sha256_hex(data))


def _cli(backend, root, version, *datasets):
    return subprocess.run(
        [sys.executable, "-m", cache.__name__, "--backend", f"local:{backend.root}",
         "--cache", str(root), "--version", version, *[a for d in datasets for a in ("--dataset", d)]],
        capture_output=True, text=True, timeout=15,
    )


def test_selective_cold_and_warm_reads(published):
    backend, root, first, _ = published
    reader = Mock(spec=Backend, wraps=backend)
    name = mf.version_name(DEFAULT_FAMILY, first)
    manifest = mf.parse_version_manifest((backend.root / name).read_bytes())
    metadata = [name, mf.object_name(manifest["datasets"][BARS]["list_sha256"])]
    payloads = [mf.object_name(mf.sha256_hex(content)) for content in (b"one", b"shared")]
    for cold in (True, False):
        reader.reset_mock()
        with cache.materialize(first, reader, root, [BARS, BARS]) as path:
            assert path == root / "versions" / first
            assert [c.args[0] for c in reader.get.call_args_list] == metadata + (payloads if cold else [])
            reader.list.assert_not_called()
            reader.held_sha256.assert_not_called()
            reader.put_if_absent.assert_not_called()
            assert not (path / FLOW).exists()
            assert json.loads((path / DESCRIPTION).read_bytes()) == {
                "store_version_id": first, "datasets": [BARS], "checksum": manifest["checksum"],
            }
            assert (path / ".complete").is_file()
            for entry in [path, *path.rglob("*")]:
                assert stat.S_IMODE(entry.stat().st_mode) == (0o555 if entry.is_dir() else 0o444)
            part = path / BARS / "part"
            assert part.samefile(_object(root, b"one"))
            assert not part.samefile(_object(backend.root, b"one"))
            assert part.read_bytes() == b"one"
            if cold:
                inode = part.stat().st_ino
            assert part.stat().st_ino == inode


def test_module_cli_and_concurrent_selection(published):
    backend, root, first, _ = published
    with cache.materialize(first, backend, root, [BARS]) as pinned:
        result = _cli(backend, root, first, BARS)
        assert result.returncode == 0 and result.stdout.strip() == str(pinned)
        result = _cli(backend, root, first, FLOW)
        assert result.returncode == 1 and "BlockingIOError" in result.stderr
        assert (pinned / BARS / "part").read_bytes() == b"one"
        assert not (pinned / FLOW).exists()
    with cache.materialize(first, backend, root, [FLOW]) as path:
        assert (path / FLOW / "flow").read_bytes() == b"flow"
        assert not (path / BARS).exists()
        assert json.loads((path / DESCRIPTION).read_bytes())["datasets"] == [FLOW]
        assert not _object(root, b"one").exists()
    result = _cli(backend, root, first, FLOW, BARS)
    assert result.returncode == 0
    assert (path / BARS / "shared").samefile(path / FLOW / "shared")


def test_only_verified_names_are_candidates(published):
    backend, root, first, second = published
    result = _cli(backend, root, "latest-verified")
    assert result.returncode == 1 and "no verified version" in result.stderr
    assert not root.exists()
    # Exercise the selector with names only. No verification records exist or are written.
    listing = Mock(spec=Backend)
    prefix = f"verified/{DEFAULT_FAMILY}/"
    listing.list.return_value = [
        f"{prefix}{second}.json", f"{prefix}{first}.json", f"{prefix}zzz.json", f"{prefix}x/{second}.json",
    ]
    assert cache._resolve_version(listing, DEFAULT_FAMILY, "latest-verified") == second
    listing.list.assert_called_once_with(prefix)


def test_shared_objects_pins_and_eviction(published, monkeypatch):
    backend, root, first, second = published
    monkeypatch.setenv("RESEARCH_STORE_CACHE_MAX_BYTES", "13")
    with cache.materialize(first, backend, root) as old:
        with pytest.raises(BlockingIOError, match="capacity"):
            with cache.materialize(second, backend, root):
                pytest.fail("admitted a second version above the cap")
        with cache.materialize(second, backend, root, cap_bytes=16) as new:
            assert (old / FLOW / "flow").samefile(new / FLOW / "flow")
            assert (new / BARS / "part").read_bytes() == b"two"
            result = cache.evict_cache(root, 0)
            assert result.bytes_used == 16 and set(result.locked) == {first, second}
        assert cache.evict_cache(root).evicted == (second,)
        assert (old / BARS / "part").read_bytes() == b"one"
    with cache.materialize(second, backend, root) as new:
        assert not old.exists() and not _object(root, b"one").exists()
        assert (new / FLOW / "shared").stat().st_nlink == 3
    with pytest.raises(ValueError, match="capacity"):
        with cache.materialize(first, backend, root, cap_bytes=12):
            pytest.fail("admitted an oversized selection")


@pytest.mark.parametrize("corrupt", [False, True])
def test_failed_download_preserves_previous_selection_and_retry(published, corrupt):
    backend, root, first, _ = published
    with cache.materialize(first, backend, root, [BARS]) as path:
        before = (path / DESCRIPTION).read_bytes()
    obj = _object(backend.root, b"flow")
    obj.unlink()
    if corrupt:
        obj.write_bytes(b"fake")
    with pytest.raises(ContentMismatch if corrupt else FileNotFoundError):
        with cache.materialize(first, backend, root):
            pytest.fail("accepted invalid payload")
    assert (path / DESCRIPTION).read_bytes() == before and (path / ".complete").exists()
    assert not (path / FLOW).exists()
    assert not (path.parent / ".building").exists()
    obj.write_bytes(b"flow")
    with cache.materialize(first, backend, root) as rebuilt:
        assert (rebuilt / FLOW / "flow").read_bytes() == b"flow"


def test_interrupted_build_and_incomplete_version(published, monkeypatch):
    backend, root, first, _ = published
    target = root / "versions" / first
    touch = Path.touch

    def interrupt(marker, *args, **kwargs):
        assert marker.name == ".complete"
        assert not target.exists()
        assert (marker.parent / DESCRIPTION).is_file()
        assert (marker.parent / FLOW / "flow").samefile(_object(root, b"flow"))
        raise OSError("interrupted before completion")

    monkeypatch.setattr(Path, "touch", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        with cache.materialize(first, backend, root):
            pytest.fail("published an unfinished tree")
    assert not target.exists() and not _object(root, b"one").exists()
    monkeypatch.setattr(Path, "touch", touch)
    target.mkdir()
    (target / "stale").touch()
    target.chmod(0o555)
    with cache.materialize(first, backend, root) as path:
        assert not (path / "stale").exists() and (path / ".complete").is_file()


@pytest.mark.parametrize("tamper", ["object", "link", "list", "version"])
def test_warm_corruption_is_rejected(published, tamper):
    backend, root, first, second = published
    with cache.materialize(first, backend, root) as version:
        part = version / BARS / "part"
    manifest = backend.root / mf.version_name(DEFAULT_FAMILY, first)
    if tamper == "link":
        part.parent.chmod(0o755)
        part.unlink()
        part.hardlink_to(_object(root, b"shared"))
        part.parent.chmod(0o555)
    elif tamper == "object":
        part.chmod(0o644)
        part.write_bytes(b"bad")
        part.chmod(0o444)
    elif tamper == "list":
        sha = mf.parse_version_manifest(manifest.read_bytes())["datasets"][BARS]["list_sha256"]
        (backend.root / mf.object_name(sha)).unlink()
    else:
        manifest.unlink()
        manifest.write_bytes((backend.root / mf.version_name(DEFAULT_FAMILY, second)).read_bytes())
    with pytest.raises((ValueError, FileNotFoundError)):
        with cache.materialize(first, backend, root):
            pytest.fail("returned damaged data")


def test_selection_errors_precede_cache_writes(published):
    backend, root, first, _ = published
    for datasets in ([], ["missing"], [BARS, "missing"]):
        with pytest.raises(mf.ManifestError):
            with cache.materialize(first, backend, root, datasets):
                pytest.fail("invalid selection")
    assert not root.exists()
    with pytest.raises(ValueError, match="disjoint"):
        with cache.materialize(first, backend, backend.root):
            pytest.fail("must never evict backend objects")
