"""Offline integrity checks against versions created by the real publisher."""
from __future__ import annotations

import json
from unittest.mock import Mock, call

import pytest

from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.research_store import manifest as mf
from services.source_ingestion.research_store.backends import Backend, ContentMismatch, LocalDirBackend
from services.source_ingestion.research_store.publish import DEFAULT_FAMILY, publish
from services.source_ingestion.research_store.materialize import evict_cache
from services.source_ingestion.research_store.verify import check_version, check_version_objects


@pytest.fixture
def published(tmp_path):
    store = tmp_path / "store"
    for path, data in (
        ("daily_bars/a", b"first"),
        ("daily_bars/b", b"shared"),
        ("features/close/c", b"shared"),
        ("features/close/d", b"last"),
    ):
        file = store / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
    backend = LocalDirBackend(tmp_path / "published")
    result = publish(store, backend)
    assert (result.datasets, result.files, result.bytes) == (2, 4, 21)
    path = backend.root / mf.version_name(DEFAULT_FAMILY, result.version_id)
    manifest = mf.parse_version_manifest(path.read_bytes())
    reader = Mock(spec=Backend, wraps=backend)
    yield reader, backend.root, manifest
    reader.put_if_absent.assert_not_called()
    reader.list.assert_not_called()
    assert not backend.list("verified/")


def test_checks_all_distinct_objects_and_only_downloads_manifests(published):
    reader, _, manifest = published
    version = manifest["dataset_version_id"]
    checked = check_version_objects(reader, DEFAULT_FAMILY, version)
    assert checked.manifest == manifest
    assert (checked.datasets, checked.files, checked.bytes, checked.objects_checked) == (2, 4, 21, 3)
    lists = [d["list_sha256"] for d in manifest["datasets"].values()]
    assert [(c.args[0], c.args[2]) for c in reader.get.call_args_list] == [
        (mf.version_name(DEFAULT_FAMILY, version), None),
        *((mf.object_name(sha), sha) for sha in lists),
    ]
    assert reader.held_sha256.call_args_list == [
        call(mf.object_name(mf.sha256_hex(data))) for data in (b"first", b"shared", b"last")
    ]
    assert all(not c.args[1].exists() for c in reader.get.call_args_list)


@pytest.mark.parametrize("data", [b"first", b"shared", b"last"])
@pytest.mark.parametrize("replacement", [None, b"changed"])
def test_missing_or_replaced_object(published, data, replacement):
    reader, root, manifest = published
    sha = mf.sha256_hex(data)
    path = root / mf.object_name(sha)
    path.unlink()
    if replacement is not None:
        path.write_bytes(replacement)
    with pytest.raises(ContentMismatch, match=sha):
        check_version_objects(reader, DEFAULT_FAMILY, manifest["dataset_version_id"])


@pytest.mark.parametrize("missing", [False, True])
def test_corrupt_or_missing_list(published, missing):
    reader, root, manifest = published
    path = root / mf.object_name(manifest["datasets"]["features/close"]["list_sha256"])
    path.unlink()
    if not missing:
        path.write_bytes(mf.build_dataset_list([])[0])
    with pytest.raises(FileNotFoundError if missing else ContentMismatch):
        check_version_objects(reader, DEFAULT_FAMILY, manifest["dataset_version_id"])
    assert all(not c.args[1].exists() for c in reader.get.call_args_list)


def test_corrupt_version_checksum(published):
    reader, root, manifest = published
    version = manifest["dataset_version_id"]
    path = root / mf.version_name(DEFAULT_FAMILY, version)
    manifest["reason"] = "initial_import"
    path.unlink()
    path.write_bytes(mf.serialize_version_manifest(manifest)[0])
    with pytest.raises(mf.ManifestError, match="checksum"):
        check_version_objects(reader, DEFAULT_FAMILY, version)
    reader.held_sha256.assert_not_called()


@pytest.mark.parametrize("wrong_family", [False, True])
def test_valid_manifest_at_wrong_location(published, wrong_family):
    reader, root, manifest = published
    family = "other" if wrong_family else DEFAULT_FAMILY
    version = manifest["dataset_version_id"]
    if not wrong_family:
        version = version[:-1] + ("0" if version[-1] != "0" else "1")
    path = root / mf.version_name(family, version)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(mf.serialize_version_manifest(manifest)[0])
    with pytest.raises(mf.ManifestError, match="identity"):
        check_version_objects(reader, family, version)
    assert reader.get.call_count == 1
    reader.held_sha256.assert_not_called()


def _store_with_new_checksum(root, manifest):
    manifest["checksum"] = mf.manifest_checksum(manifest)
    version = mf.derive_version_id(manifest["created_at"], DEFAULT_FAMILY, manifest["checksum"])
    manifest["dataset_version_id"] = version
    (root / mf.version_name(DEFAULT_FAMILY, version)).write_bytes(mf.serialize_version_manifest(manifest)[0])
    return version


@pytest.mark.parametrize(("field", "value"), [
    ("file_count", 3), ("bytes", 9), ("file_count", 2.0), ("bytes", None),
])
def test_mismatched_dataset_totals_even_with_valid_checksum(published, field, value):
    reader, root, manifest = published
    manifest["datasets"]["features/close"][field] = value
    version = _store_with_new_checksum(root, manifest)
    with pytest.raises(mf.ManifestError, match=field):
        check_version_objects(reader, DEFAULT_FAMILY, version)


@pytest.mark.parametrize("invalid_gzip", [False, True])
def test_invalid_list_even_when_both_hashes_match(published, invalid_gzip):
    reader, root, manifest = published
    summary = manifest["datasets"]["features/close"]
    if invalid_gzip:
        data = b"invalid gzip"
        error = "not readable"
    else:
        entries = mf.parse_dataset_list((root / mf.object_name(summary["list_sha256"])).read_bytes())
        entries[0]["size"] += 1  # same payload as daily_bars/b
        summary["bytes"] += 1
        data, _ = mf.build_dataset_list(entries)
        error = "conflicting sizes"
    summary["list_sha256"] = mf.sha256_hex(data)
    path = root / mf.object_name(summary["list_sha256"])
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    version = _store_with_new_checksum(root, manifest)
    with pytest.raises(mf.ManifestError, match=error):
        check_version_objects(reader, DEFAULT_FAMILY, version)


@pytest.fixture
def bars(tmp_path):
    from services.source_ingestion.tests.test_daily_bars_store import make_rows

    store = DailyBarsStore(tmp_path / "input")
    for day in ("2026-11-10", "2026-11-11"):
        assert store.write_day(day, make_rows(30, day), ingest_run_id="synthetic", connector_id="c")
    backend = LocalDirBackend(tmp_path / "published")
    yield store, backend, tmp_path / "cache"
    assert not backend.list("verified/")


def test_check_version_reads_each_day_under_shared_pin(bars, monkeypatch):
    store, backend, cache = bars
    version = publish(store.root, backend).version_id
    original = DailyBarsStore.day_digest
    seen = []

    def digest(rows):
        assert evict_cache(cache, 0).locked == (version,)
        seen.extend({row["trade_date"] for row in rows})
        return original(rows)

    monkeypatch.setattr(DailyBarsStore, "day_digest", staticmethod(digest))
    checked = check_version(backend, DEFAULT_FAMILY, version, cache)
    assert seen == store.read_manifest_dates()
    assert checked.datasets == 2  # lineage is also checked, but never materialized
    assert not (cache / "versions" / version / "lineage").exists()
    assert evict_cache(cache, 0).evicted == (version,)


def test_matching_stored_digests_do_not_prove_row_content(bars):
    store, backend, cache = bars
    day = store.read_manifest_dates()[-1]
    manifest = store.read_manifest(day)
    manifest["content_digest"] = "0" * 64
    (store.manifest_dir / f"date={day}.json").write_text(json.dumps(manifest))
    version = publish(store.root, backend).version_id
    checked = check_version_objects(backend, DEFAULT_FAMILY, version)
    assert checked.manifest["dataset_digests"]["daily_bars"][day] == manifest["content_digest"]
    with pytest.raises(mf.ManifestError, match=f"digest mismatch for {day}"):
        check_version(backend, DEFAULT_FAMILY, version, cache)
    assert evict_cache(cache, 0).evicted == (version,)


@pytest.mark.parametrize("change", ["extra", "missing", "wrong", "absent"])
def test_version_digests_must_cover_exactly_the_materialized_dates(bars, change):
    store, backend, cache = bars
    version = publish(store.root, backend).version_id
    manifest = check_version_objects(backend, DEFAULT_FAMILY, version).manifest
    digests = manifest["dataset_digests"]["daily_bars"]
    if change == "extra":
        del digests["2026-11-11"]
        error = "extra .*2026-11-11"
    elif change == "missing":
        digests["2026-11-12"] = "0" * 64
        error = "missing .*2026-11-12"
    elif change == "wrong":
        digests["2026-11-10"] = "0" * 64
        error = "digest mismatch for 2026-11-10"
    else:
        del manifest["dataset_digests"]["daily_bars"]
        error = "missing daily_bars digests"
    version = _store_with_new_checksum(backend.root, manifest)
    with pytest.raises(mf.ManifestError, match=error):
        check_version(backend, DEFAULT_FAMILY, version, cache)
