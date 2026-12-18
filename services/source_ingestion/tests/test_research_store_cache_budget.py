"""Measure cache payloads and per-version overhead independently of eviction."""
from collections import Counter
from datetime import datetime, timezone

import pytest

from services.source_ingestion.research_store.backends import LocalDirBackend
from services.source_ingestion.research_store.materialize import evict_cache, materialize
from services.source_ingestion.research_store.publish import publish

BARS = "daily_bars"
FLOW = "keyed/tw_institutional_flow"


@pytest.fixture
def publications(tmp_path):
    store = tmp_path / "store"
    backend = LocalDirBackend(tmp_path / "published")
    (store / BARS).mkdir(parents=True)
    (store / FLOW).mkdir(parents=True)
    (store / BARS / "common").write_bytes(b"shared")
    (store / BARS / "part").write_bytes(b"old")
    versions = []
    for i, changed in enumerate(([BARS, FLOW], [FLOW], [FLOW], [BARS])):
        if i < 3:
            (store / FLOW / "part").write_bytes(f"flow-{i}".encode())
        else:
            (store / BARS / "part").write_bytes(b"newer")
        result = publish(
            store, backend, now=datetime(2026, 12, 17, 0, i, tzinfo=timezone.utc),
            writer={"service": "budget-test"},
        )
        assert result.status == "published" and result.changed_datasets == changed
        assert result.parent_version_id == (versions[-1] if versions else None)
        versions.append(result.version_id)
    assert len(set(versions)) == 4
    return backend, tmp_path / "cache", versions


def _inventory(root, versions):
    """Count only canonical inodes, cross-checking every link from the views."""
    objects = {}
    for path in (root / "objects/sha256").glob("*/*"):
        info = path.stat()
        key = (info.st_dev, info.st_ino)
        assert key not in objects
        objects[key] = info

    assert {p.name for p in (root / "versions").iterdir()} == set(versions)
    links = Counter()
    descriptions = 0
    for version in versions:
        view = root / "versions" / version
        assert {p.name for p in view.iterdir()} == {BARS, ".complete", ".research_store_version.json"}
        assert (view / ".complete").stat().st_size == 0
        descriptions += (view / ".research_store_version.json").stat().st_size
        for path in (view / BARS).iterdir():
            info = path.lstat()
            links[info.st_dev, info.st_ino] += 1
    assert links.keys() == objects.keys()
    for key, info in objects.items():
        assert info.st_nlink == 1 + links[key]
    return len(objects), sum(info.st_size for info in objects.values()), links.total(), descriptions


def test_growth_per_distinct_publication(publications, monkeypatch):
    backend, root, versions = publications
    monkeypatch.delenv("RESEARCH_STORE_CACHE_MAX_BYTES", raising=False)
    # Cumulative objects, unique payload bytes, version links and description bytes.
    expected = [(2, 9, 2, 169), (2, 9, 4, 338), (2, 9, 6, 507), (3, 14, 8, 676)]
    for i, version in enumerate(versions):
        with materialize(version, backend, root, [BARS]) as view:
            assert (view / BARS / "part").read_bytes() == (b"old" if i < 3 else b"newer")
        assert _inventory(root, versions[:i + 1]) == expected[i]
        usage = evict_cache(root)
        assert usage.cap_bytes == 10 * 1024**3
        assert usage.bytes_used == expected[i][1]
    with materialize(versions[-1], backend, root, [BARS]):
        assert _inventory(root, versions) == expected[-1]
    assert evict_cache(root, 0).bytes_used == 0
    assert _inventory(root, []) == (0, 0, 0, 0)


def test_payload_limit_skips_pins_until_last_reference_is_released(publications, monkeypatch):
    backend, root, versions = publications
    monkeypatch.setenv("RESEARCH_STORE_CACHE_MAX_BYTES", "9")
    with materialize(versions[0], backend, root, [BARS]) as pinned:
        for version in versions[1:3]:
            with materialize(version, backend, root, [BARS]) as other:
                assert (other / BARS / "part").samefile(pinned / BARS / "part")
        assert _inventory(root, versions[:3]) == (2, 9, 6, 507)
        with pytest.raises(ValueError, match="exceed cache capacity"):
            with materialize(versions[-1], backend, root, [BARS]):
                pytest.fail("accepted an 11-byte selection under a 9-byte limit")
        with materialize(versions[-1], backend, root, [BARS], cap_bytes=14):
            assert _inventory(root, versions) == (3, 14, 8, 676)
            trim = evict_cache(root)
            assert trim.cap_bytes == 9 and not trim.within_cap
            assert set(trim.locked) == {versions[0], versions[-1]}
            assert set(trim.evicted) == set(versions[1:3])
            assert trim.bytes_used == 14  # Removing two shared views freed no payload.
        assert evict_cache(root).evicted == (versions[-1],)
        assert _inventory(root, versions[:1]) == (2, 9, 2, 169)
        assert (pinned / BARS / "part").read_bytes() == b"old"
    assert evict_cache(root, 0).evicted == (versions[0],)
    assert _inventory(root, []) == (0, 0, 0, 0)
