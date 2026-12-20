"""Create-only backends of the research data store (offline: local directory and a fake GCS client)."""
from __future__ import annotations

import hashlib
import os
import stat

import pytest

from services.source_ingestion.research_store import backends as be
from services.source_ingestion.research_store.backends import (
    BackendConflict, BackendError, ContentMismatch, GcsBackend, LocalDirBackend, open_backend,
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make(tmp_path, name: str, data: bytes):
    (tmp_path / "src").mkdir(exist_ok=True)
    path = tmp_path / "src" / name
    path.write_bytes(data)
    return path


def test_interface_has_no_delete_or_overwrite():
    for cls in (be.Backend, LocalDirBackend, GcsBackend):
        assert not any(hasattr(cls, n) for n in ("delete", "remove", "put", "overwrite", "unlink", "delete_blob"))


class TestLocalDir:
    def test_put_and_get_keep_mode_0444_under_restrictive_umask(self, tmp_path):
        backend = LocalDirBackend(tmp_path / "b")
        src = make(tmp_path, "a", b"alpha")
        dest = tmp_path / "out"
        previous = os.umask(0o077)
        try:
            backend.put_if_absent("n/one", src, sha(b"alpha"))
            backend.get("n/one", dest, sha(b"alpha"))
        finally:
            os.umask(previous)
        for path in (backend.root / "n/one", dest):
            assert stat.S_IMODE(path.stat().st_mode) == 0o444

    def test_get_rejects_empty_sha256_before_writing(self, tmp_path):
        backend = LocalDirBackend(tmp_path / "b")
        backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        dest = tmp_path / "out"
        with pytest.raises(BackendError, match="invalid sha256"):
            backend.get("n/one", dest, "")
        assert not dest.exists()
        assert not list(tmp_path.glob(".out.*.part"))
        backend.get("n/one", dest, None)
        assert dest.read_bytes() == b"alpha"

    def test_create_only_mode_0444_and_same_content_succeeds(self, tmp_path):
        backend = LocalDirBackend(tmp_path / "b")
        src = make(tmp_path, "a", b"alpha")
        assert backend.put_if_absent("objects/sha256/aa/x", src, sha(b"alpha")) is True
        final = tmp_path / "b" / "objects/sha256/aa/x"
        assert stat.S_IMODE(final.stat().st_mode) == 0o444
        assert backend.put_if_absent("objects/sha256/aa/x", src, sha(b"alpha")) is False  # same content: success, no write
        assert backend.exists("objects/sha256/aa/x") and not backend.exists("objects/sha256/aa/y")

    def test_second_put_of_different_content_raises_and_keeps_the_first(self, tmp_path):
        backend = LocalDirBackend(tmp_path / "b")
        backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        with pytest.raises(BackendConflict):
            backend.put_if_absent("n/one", make(tmp_path, "b", b"beta"), sha(b"beta"))
        assert (tmp_path / "b" / "n/one").read_bytes() == b"alpha"

    def test_declared_sha_must_match_the_file(self, tmp_path):
        backend = LocalDirBackend(tmp_path / "b")
        with pytest.raises(ContentMismatch):
            backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"other"))
        assert not backend.exists("n/one")
        assert not list((tmp_path / "b" / ".tmp").iterdir())

    def test_get_verifies_and_list_by_prefix(self, tmp_path):
        backend = LocalDirBackend(tmp_path / "b")
        backend.put_if_absent("v/f/1.json", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        backend.put_if_absent("v/f/2.json", make(tmp_path, "b", b"beta"), sha(b"beta"))
        backend.put_if_absent("o/x", make(tmp_path, "c", b"gamma"), sha(b"gamma"))
        assert backend.list("v/f/") == ["v/f/1.json", "v/f/2.json"]
        backend.get("v/f/1.json", tmp_path / "out", sha(b"alpha"))
        assert (tmp_path / "out").read_bytes() == b"alpha"
        with pytest.raises(ContentMismatch):
            backend.get("v/f/1.json", tmp_path / "out2", sha(b"beta"))
        assert not (tmp_path / "out2").exists()

    @pytest.mark.parametrize("name", ["", "/abs", "a/../b", "../x", "a//b", "a b"])
    def test_names_are_validated(self, tmp_path, name):
        with pytest.raises(BackendError):
            LocalDirBackend(tmp_path / "b").put_if_absent(name, make(tmp_path, "a", b"x"), sha(b"x"))

    def test_open_backend(self, tmp_path):
        assert isinstance(open_backend(f"local:{tmp_path / 'z'}"), LocalDirBackend)
        with pytest.raises(BackendError):
            open_backend("s3:bucket")


# -- fake google-cloud-storage client ------------------------------------------------------------------------------
class FakeBlob:
    def __init__(self, bucket, name):
        self.bucket, self.name, self.metadata = bucket, name, None
        self.calls = []

    @property
    def objects(self):
        return self.bucket.objects

    def upload_from_filename(self, filename, **kwargs):
        from google.api_core.exceptions import PreconditionFailed

        self.calls.append(kwargs)
        self.bucket.uploads.append((self.name, dict(kwargs), dict(self.metadata or {})))
        if kwargs.get("if_generation_match") == 0 and self.name in self.objects:
            raise PreconditionFailed("conditionNotMet")
        assert "if_generation_match" in kwargs, "unconditional upload would overwrite"
        with open(filename, "rb") as handle:
            self.objects[self.name] = (handle.read(), dict(self.metadata or {}))

    def download_to_filename(self, filename, **kwargs):
        with open(filename, "wb") as handle:
            handle.write(self.objects[self.name][0])

    def exists(self):
        return self.name in self.objects


class FakeStoredBlob:
    def __init__(self, name, metadata):
        self.name, self.metadata = name, metadata


class FakeBucket:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, dict]] = {}
        self.uploads: list = []

    def blob(self, name):
        return FakeBlob(self, name)

    def get_blob(self, name):
        return FakeStoredBlob(name, self.objects[name][1]) if name in self.objects else None


class FakeClient:
    def __init__(self):
        self.buckets: dict[str, FakeBucket] = {}
        self.listed: list = []

    def bucket(self, name):
        return self.buckets.setdefault(name, FakeBucket())

    def list_blobs(self, bucket, prefix=None):
        self.listed.append((bucket, prefix))
        return [FakeStoredBlob(n, m) for n, (_, m) in sorted(self.bucket(bucket).objects.items()) if n.startswith(prefix or "")]


@pytest.fixture()
def gcs():
    client = FakeClient()
    return GcsBackend("research-bucket", client=client), client.bucket("research-bucket"), client


class TestGcs:
    def test_upload_is_conditional_and_carries_the_sha256_metadata(self, tmp_path, gcs):
        backend, bucket, _ = gcs
        assert backend.put_if_absent("objects/sha256/aa/x", make(tmp_path, "a", b"alpha"), sha(b"alpha")) is True
        name, kwargs, metadata = bucket.uploads[0]
        assert kwargs["if_generation_match"] == 0
        assert metadata == {"pantheon_sha256": sha(b"alpha")}
        assert bucket.objects[name][0] == b"alpha"

    def test_uploads_the_verified_snapshot_not_the_mutable_path(self, tmp_path, gcs, monkeypatch):
        backend, bucket, _ = gcs
        src = make(tmp_path, "run.jsonl", b"before")
        real = bucket.blob("x").__class__.upload_from_filename

        def swap_then_upload(self, filename, **kwargs):
            src.write_bytes(b"after!")  # the working file changes while the upload starts
            return real(self, filename, **kwargs)

        monkeypatch.setattr(bucket.blob("x").__class__, "upload_from_filename", swap_then_upload)
        backend.put_if_absent("objects/x", src, sha(b"before"))
        assert bucket.objects["objects/x"][0] == b"before"
        assert bucket.objects["objects/x"][1] == {be.SHA256_METADATA_KEY: sha(b"before")}

    def test_held_sha256(self, tmp_path, gcs):
        backend, bucket, _ = gcs
        assert backend.held_sha256("objects/x") is None
        backend.put_if_absent("objects/x", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        assert backend.held_sha256("objects/x") == sha(b"alpha")
        bucket.objects["objects/y"] = (b"z", {})
        assert backend.held_sha256("objects/y") == ""  # no metadata: never equal to a sha256

    def test_precondition_failure_is_success_only_for_the_same_sha(self, tmp_path, gcs):
        backend, bucket, _ = gcs
        backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        assert backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"alpha")) is False
        with pytest.raises(BackendConflict):
            backend.put_if_absent("n/one", make(tmp_path, "b", b"beta"), sha(b"beta"))
        assert bucket.objects["n/one"][0] == b"alpha"  # never replaced

    def test_existing_object_without_metadata_is_a_conflict(self, tmp_path, gcs):
        backend, bucket, _ = gcs
        bucket.objects["n/one"] = (b"alpha", {})
        with pytest.raises(BackendConflict):
            backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"alpha"))

    def test_refuses_to_upload_bytes_that_do_not_match_the_declared_sha(self, tmp_path, gcs):
        backend, bucket, _ = gcs
        with pytest.raises(ContentMismatch):
            backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"beta"))
        assert bucket.uploads == []

    def test_download_is_checked_against_sha256(self, tmp_path, gcs):
        backend, bucket, _ = gcs
        backend.put_if_absent("n/one", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        backend.get("n/one", tmp_path / "out", sha(b"alpha"))
        assert (tmp_path / "out").read_bytes() == b"alpha" and stat.S_IMODE((tmp_path / "out").stat().st_mode) == 0o444
        with pytest.raises(ContentMismatch):
            backend.get("n/one", tmp_path / "bad", sha(b"beta"))
        assert not (tmp_path / "bad").exists()
        bucket.objects["n/one"] = (b"tampered", bucket.objects["n/one"][1])
        with pytest.raises(ContentMismatch):  # a corrupt object is refused even when checked against its own metadata
            backend.get("n/one", tmp_path / "bad2", None)
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".part")]

    def test_exists_and_list(self, tmp_path, gcs):
        backend, _, client = gcs
        backend.put_if_absent("v/f/1.json", make(tmp_path, "a", b"alpha"), sha(b"alpha"))
        backend.put_if_absent("o/x", make(tmp_path, "b", b"beta"), sha(b"beta"))
        assert backend.exists("o/x") and not backend.exists("o/y")
        assert backend.list("v/f/") == ["v/f/1.json"]

    def test_no_key_file_or_secret_is_read(self, monkeypatch):
        created = []

        class Probe:
            def __init__(self, *a, **k):
                created.append((a, k))

            def bucket(self, name):
                return FakeBucket()

        from google.cloud import storage

        monkeypatch.setattr(storage, "Client", Probe)
        GcsBackend("research-bucket")
        assert created == [((), {})]  # storage.Client() with no arguments: Application Default Credentials
        assert "from_service_account" not in open(be.__file__).read()
