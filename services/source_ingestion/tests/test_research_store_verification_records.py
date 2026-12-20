"""Create-only verification of synthetic local publications, through the public API."""
from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest

from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.research_store import materialize as cache
from services.source_ingestion.research_store.backends import BackendConflict, ContentMismatch, LocalDirBackend
from services.source_ingestion.research_store.manifest import ManifestError, canonical_json, object_name, sha256_hex
from services.source_ingestion.research_store.publish import DEFAULT_FAMILY, publish
from services.source_ingestion.research_store.verify import check_version, has_verification_record, verify
from services.source_ingestion.tests.test_daily_bars_store import make_rows


@pytest.fixture
def publication(tmp_path):
    store = DailyBarsStore(tmp_path / "input")
    backend = LocalDirBackend(tmp_path / "published")
    return store, backend, tmp_path / "cache"


def _publish(store, backend, index=0, *, bad_digest=False):
    day = f"2026-11-{10 + index}"
    assert store.write_day(day, make_rows(3, day), ingest_run_id="synthetic", connector_id="c")
    if bad_digest:
        manifest = store.read_manifest(day)
        manifest["content_digest"] = "0" * 64
        (store.manifest_dir / f"date={day}.json").write_text(json.dumps(manifest))
    result = publish(store.root, backend, now=datetime(2026, 12, 17, 12 + index, tzinfo=timezone.utc),
                     writer={"service": "synthetic"})
    assert result.status == "published"
    return result.version_id


def test_record_matches_checks_and_cannot_be_replaced(publication):
    store, backend, root = publication
    version = _publish(store, backend)
    args = backend, DEFAULT_FAMILY, version, root
    checked = check_version(*args)
    assert not backend.list("verified/")
    assert verify(*args, verifier="offline-ci") is True
    name = f"verified/{DEFAULT_FAMILY}/{version}.json"
    path = backend.root / name
    expected = canonical_json({
        "family": DEFAULT_FAMILY, "dataset_version_id": version, "verifier": "offline-ci",
        "counts": {"datasets": checked.datasets, "files": checked.files, "bytes": checked.bytes,
                   "objects_checked": checked.objects_checked},
    }) + b"\n"
    assert path.read_bytes() == expected
    assert backend.held_sha256(name) == sha256_hex(expected)
    before = path.stat()
    assert verify(*args, verifier="offline-ci") is False
    with pytest.raises(BackendConflict):
        verify(*args, verifier="other")
    assert backend.list("verified/") == [name]
    assert path.read_bytes() == expected
    assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("verifier", ["", "  ", None])
def test_missing_verifier_creates_nothing(publication, verifier):
    store, backend, root = publication
    version = _publish(store, backend)
    with pytest.raises(ValueError, match="verifier"):
        verify(backend, DEFAULT_FAMILY, version, root, verifier=verifier)
    assert not backend.list("verified/")


@pytest.mark.parametrize("retry", [False, True])
def test_missing_payload_even_on_retry(publication, retry):
    store, backend, root = publication
    (store.root / "extra").mkdir(parents=True)
    (store.root / "extra/data").write_bytes(b"non-daily")
    version = _publish(store, backend)
    args = backend, DEFAULT_FAMILY, version, root
    if retry:
        assert verify(*args, verifier="offline-ci")
    before = {name: (backend.root / name).read_bytes() for name in backend.list("verified/")}
    (backend.root / object_name(sha256_hex(b"non-daily"))).unlink()
    with pytest.raises(ContentMismatch):
        verify(*args, verifier="offline-ci")
    assert {name: (backend.root / name).read_bytes() for name in backend.list("verified/")} == before


def test_wrong_day_digest_cannot_create_record(publication):
    store, backend, root = publication
    version = _publish(store, backend, bad_digest=True)
    with pytest.raises(ManifestError, match="digest mismatch"):
        verify(backend, DEFAULT_FAMILY, version, root, verifier="offline-ci")
    assert not backend.list("verified/")
    with pytest.raises(ManifestError, match="no verified version"):
        with cache.materialize("latest-verified", backend, root):
            pytest.fail("selected failed verification")


@pytest.mark.parametrize("invalid", [
    {"verifier": " ", "counts": {"objects_checked": 3}},
    {"verifier": "offline-ci"},
    {"verifier": "offline-ci", "counts": {"objects_checked": True}},
    {"verifier": "offline-ci", "counts": {"objects_checked": -1}},
])
def test_invalid_existing_record_is_neither_eligible_nor_repaired(publication, invalid):
    store, backend, root = publication
    version = _publish(store, backend)
    path = backend.root / "verified" / DEFAULT_FAMILY / f"{version}.json"
    path.parent.mkdir(parents=True)
    original = canonical_json(invalid)
    path.write_bytes(original)
    with pytest.raises(BackendConflict):
        verify(backend, DEFAULT_FAMILY, version, root, verifier="offline-ci")
    assert path.read_bytes() == original
    assert not has_verification_record(backend, DEFAULT_FAMILY, version)


@pytest.mark.parametrize("second", ["one", "two"])
def test_simultaneous_creators_share_one_immutable_record(publication, monkeypatch, second):
    store, backend, root = publication
    version = _publish(store, backend)
    put = backend.put_if_absent
    ready = Barrier(2, timeout=10)

    def synchronized_put(name, file, sha256):
        ready.wait()
        return put(name, file, sha256)

    monkeypatch.setattr(backend, "put_if_absent", synchronized_put)

    def attempt(index, verifier):
        try:
            return verify(backend, DEFAULT_FAMILY, version, root / str(index), verifier=verifier)
        except BackendConflict:
            return "conflict"

    identities = ["one", second]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2), identities))
    assert results.count(True) == 1
    assert results.count(False if second == "one" else "conflict") == 1
    name, = backend.list("verified/")
    assert json.loads((backend.root / name).read_bytes())["verifier"] == identities[results.index(True)]
    assert has_verification_record(backend, DEFAULT_FAMILY, version)


def test_api_and_cli_resolve_greatest_verified_id_after_out_of_order_checks(publication, tmp_path):
    store, backend, root = publication
    first, second, newest = [_publish(store, backend, i) for i in range(3)]
    assert first < second < newest
    for version in (second, first):
        assert verify(backend, DEFAULT_FAMILY, version, root, verifier="offline-ci")
    with cache.materialize("latest-verified", backend, tmp_path / "api", ["daily_bars"]) as path:
        assert path.name == second
        assert DailyBarsStore(path).read_manifest_dates() == ["2026-11-10", "2026-11-11"]
    cli_root = tmp_path / "cli"
    result = subprocess.run(
        [sys.executable, "-m", cache.__name__, "--backend", f"local:{backend.root}",
         "--cache", str(cli_root), "--version", "latest-verified", "--dataset", "daily_bars"],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(cli_root / "versions" / second)
    assert not (cli_root / "versions" / newest).exists()
