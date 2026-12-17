"""Real local publications with isolated record fixtures, never production receipts."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.research_store import materialize as cache
from services.source_ingestion.research_store.backends import LocalDirBackend
from services.source_ingestion.research_store.manifest import ManifestError, canonical_json
from services.source_ingestion.research_store.publish import DEFAULT_FAMILY, publish
from services.source_ingestion.research_store.verify import check_version
from services.source_ingestion.tests.test_daily_bars_store import make_rows


@pytest.fixture
def publications(tmp_path):
    store = DailyBarsStore(tmp_path / "input")
    backend = LocalDirBackend(tmp_path / "published")
    start = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    versions = []
    for i in range(3):
        day = f"2026-11-{10 + i}"
        assert store.write_day(day, make_rows(3, day), ingest_run_id="synthetic", connector_id="c")
        versions.append(publish(store.root, backend, now=start + timedelta(hours=i)).version_id)
    assert versions[0] < versions[1] < versions[2]
    return backend, tmp_path / "cache", versions


def _sample(backend, version, contents):
    path = backend.root / "verified" / DEFAULT_FAMILY / f"{version}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)


def _cli(backend, root):
    return subprocess.run(
        [sys.executable, "-m", cache.__name__, "--backend", f"local:{backend.root}",
         "--cache", str(root), "--version", "latest-verified", "--dataset", "daily_bars"],
        capture_output=True, text=True, timeout=15,
    )


def test_api_and_cli_choose_greatest_verified_publication(publications, tmp_path):
    backend, root, (first, second, newest) = publications
    for version in (second, first):
        checked = check_version(backend, DEFAULT_FAMILY, version, tmp_path / "checks")
        _sample(backend, version, canonical_json({
            "dataset_version_id": version, "family": DEFAULT_FAMILY,
            "verifier": "test-fixture", "counts": {"objects_checked": checked.objects_checked},
        }))
    with cache.materialize("latest-verified", backend, root, ["daily_bars"]) as path:
        assert path.name == second
        assert DailyBarsStore(path).read_manifest_dates() == ["2026-11-10", "2026-11-11"]
        assert not (path / "lineage").exists()
    result = _cli(backend, root)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(path)
    assert json.loads((path / ".research_store_version.json").read_bytes())["store_version_id"] == second
    assert not (root / "versions" / newest).exists()


@pytest.mark.parametrize("invalid", [
    b"not JSON", b"[]", b"{}", b'{"family":"another"}', b'{"dataset_version_id":"other"}',
])
def test_unusable_record_is_skipped_then_fails_without_an_older_record(publications, invalid):
    backend, root, (first, second, newest) = publications
    _sample(backend, second, invalid)
    _sample(backend, newest + ".tmp", b'{"verifier":"test-fixture"}')
    _sample(backend, "dv-20261218T120000Z-tw-market-000000000000",
            b'{"verifier":"test-fixture","counts":{"objects_checked":1}}')  # no publication
    with pytest.raises(ManifestError, match="no verified version"):
        with cache.materialize("latest-verified", backend, root):
            pytest.fail("accepted an unusable record")
    assert not root.exists()
    _sample(backend, first, b'{"verifier":"test-fixture","counts":{"objects_checked":3}}')
    with cache.materialize("latest-verified", backend, root) as path:
        assert path.name == first


def test_cli_fails_without_usable_records_and_explicit_id_still_works(publications):
    backend, root, (_, _, newest) = publications
    _sample(backend, newest, b"")
    result = _cli(backend, root)
    assert result.returncode == 1 and "no verified version" in result.stderr
    assert not result.stdout and not root.exists()
    with cache.materialize(newest, backend, root) as path:
        assert path.name == newest
