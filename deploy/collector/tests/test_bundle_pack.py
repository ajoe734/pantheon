"""Packing old bundles into one verified archive: safety at every step, readers, limits and close-capture guard."""

from __future__ import annotations

import json
import os
import shutil
import socket
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from collector_stack import bundle as bundle_mod
from collector_stack import cli
from collector_stack.backfill import run_backfill
from collector_stack.bundle import (
    RAW_ARCHIVE_NAME,
    BundleIntegrityError,
    BundleWriter,
    CollectedItem,
    RawArchive,
    is_packed,
    pack_bundle,
    pack_bundles,
    prune_bundles,
    recompute_bundle_hashes_from_disk,
    verify_bundle_directory,
)
from collector_stack.bundle_server import ReadOnlyBundleServer, make_http_server
from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config

MARKET = "collector-tw-twse-price-history"
MARKET_2 = "collector-tw-tpex-price-history"
NEWS = "collector-news-rss"
NOW = datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc)  # a Sunday, outside every close window
TOKEN = "test-bearer-token-32-chars-minimum-length"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _write(root: Path, source: str = MARKET, day: str = "2026-10-01", run_id: str = "run-1", count: int = 4,
           status: str = "complete") -> Path:
    policy = load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(source)
    items = [
        CollectedItem(
            item_id=f"row-{n}", url="https://example.invalid/x", fetched_at=f"{day}T08:00:00Z", published_at=None,
            text=None, lang="zh-TW", hashed_author=None, raw_extension="json",
            # the last two items share their bytes, so they share one raw file
            raw_bytes=json.dumps({"symbol": min(n, count - 2), "close": "10.5" * 50}).encode(),
        )
        for n in range(count)
    ]
    return BundleWriter(root).write_bundle(
        policy=policy, run_id=run_id, items=items, status=status, run_date=day,
        started_at=f"{day}T08:00:00Z", finished_at=f"{day}T08:01:00Z",
    ).bundle_dir


def _raw(bdir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (bdir / "raw").iterdir()}


def _archived(bdir: Path) -> dict[str, bytes]:
    archive = RawArchive(bdir / RAW_ARCHIVE_NAME)
    try:
        return {name.removeprefix("raw/"): archive.read(name) for name in archive.files}
    finally:
        archive.close()


def _pack(root: Path, **kwargs):
    options = {"sources": [MARKET], "min_age_days": 30, "max_bundles": 100, "max_seconds": 600, "now": NOW}
    return pack_bundles(root, **{**options, **kwargs})


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _policy_file(path: Path, **extra) -> Path:
    """The committed policy with its archive settings replaced by ``extra``."""
    committed = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**{k: v for k, v in committed.items() if not k.startswith("archive_")}, **extra}))
    return path


@pytest.mark.parametrize(("count", "status"), [(4, "complete"), (4, "partial"), (0, "paused")])
def test_packed_bundle_verifies_the_same_as_before(tmp_path: Path, count: int, status: str) -> None:
    bdir = _write(tmp_path, count=count, status=status)
    kept = {name: (bdir / name).read_bytes() for name in ("manifest.json", "items.jsonl")}
    raw = _raw(bdir)
    before = verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)

    assert not is_packed(bdir)
    pack_bundle(bdir)

    assert is_packed(bdir)
    assert sorted(p.name for p in bdir.iterdir()) == ["items.jsonl", "manifest.json", RAW_ARCHIVE_NAME]
    assert (verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)) == before
    assert {name: (bdir / name).read_bytes() for name in kept} == kept
    assert _archived(bdir) == raw


def test_full_exchange_page_packs_small_and_reads_back_across_blocks(tmp_path, test_hasher, fixtures_dir) -> None:
    from collector_stack.fetchers import FetchResponse, FixtureTransport
    from collector_stack.runner import CollectorRunner

    page = (fixtures_dir / "twse_mi_index_full_20261110.json").read_bytes()
    transport = FixtureTransport()
    transport.register("https://www.twse.com.tw/", lambda url: FetchResponse(
        requested_url=url, final_url=url, http_status=200, headers={}, body=page))
    runner = CollectorRunner(load_collector_config(DEFAULT_POLICY_PATH, env={}), root_dir=tmp_path,
                             hasher=test_hasher, transport=transport)
    bdir = runner.run_source(MARKET, run_id="full", collect_kwargs={"dates": ["2026-11-10"]}).bundle.bundle_dir
    raw = _raw(bdir)
    before = verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)
    assert len(raw) > 1000
    pack_bundle(bdir)
    assert (verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)) == before
    assert _archived(bdir) == raw
    with zipfile.ZipFile(bdir / RAW_ARCHIVE_NAME) as archive:
        assert len(archive.namelist()) > 4  # several blocks
    # The two-year budget depends on compressing files together; one zip member per file gives only 1.2x.
    assert (bdir / RAW_ARCHIVE_NAME).stat().st_size * 5 < sum(map(len, raw.values()))


def test_damaged_archive_is_detected_by_the_verifiers(tmp_path: Path) -> None:
    bdir = _write(tmp_path)
    pack_bundle(bdir)
    archive = bdir / RAW_ARCHIVE_NAME
    data = bytearray(archive.read_bytes())
    data[60:80] = b"\x00" * 20  # inside the first compressed block
    archive.write_bytes(data)
    with pytest.raises(BundleIntegrityError):
        verify_bundle_directory(bdir)
    archive.write_bytes(b"not a zip")
    with pytest.raises(BundleIntegrityError, match="unreadable raw archive"):
        recompute_bundle_hashes_from_disk(bdir)
    archive.unlink()
    with pytest.raises(BundleIntegrityError, match="missing raw file"):
        verify_bundle_directory(bdir)


def _corrupt_content(bdir: Path) -> None:
    next((bdir / "raw").iterdir()).write_bytes(b"tampered")


def _edit_manifest(bdir: Path, edit) -> None:
    manifest = json.loads((bdir / "manifest.json").read_text())
    edit(manifest)
    (bdir / "manifest.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        (_corrupt_content, "content_sha256 mismatch"),
        (lambda b: _edit_manifest(b, lambda m: m["items"][0].update(bytes=1)), "byte length mismatch"),
        (lambda b: _edit_manifest(b, lambda m: m.update(bundle_sha256="0" * 64)), "bundle_sha256 mismatch"),
        (lambda b: next((b / "raw").iterdir()).unlink(), "missing raw file"),
        (lambda b: (b / "raw" / "stray.json").write_text("{}"), "not in the manifest"),
        (lambda b: _edit_manifest(b, lambda m: m["items"][0].update(raw_path="raw/../manifest.json")), "raw_path must be"),
        (lambda b: _edit_manifest(b, lambda m: m["items"][0].update(raw_path="../x")), "raw_path must be"),
        (lambda b: (b / "manifest.json").unlink(), "missing manifest.json"),
        (lambda b: (b / "manifest.json").write_text("{"), "JSONDecodeError"),
    ],
)
def test_bundle_that_does_not_verify_stays_untouched_and_is_reported(tmp_path: Path, damage, error: str) -> None:
    bad, good = _write(tmp_path, day="2026-10-01"), _write(tmp_path, day="2026-10-02")
    damage(bad)
    before = _tree(bad)

    result = _pack(tmp_path, max_bundles=1)

    assert _tree(bad) == before
    assert (result.failed_count, result.packed_count) == (1, 1)  # the bad one does not block the next one
    assert error in result.failures[0]["error"]
    assert result.failures[0]["bundle"] == str(bad.relative_to(tmp_path))
    assert is_packed(good)


class _Crash(BaseException):
    """Process death: not caught by any handler in the code under test."""


# Each entry makes one step of pack_bundle die: (object, attribute, zero-based call that dies, before/after the call).
_STEPS = {
    "writing_archive": (zipfile.ZipFile, "writestr", 1, "before"),
    "before_archive_fsync": (os, "fsync", 0, "before"),
    "after_archive_fsync": (os, "fsync", 0, "after"),
    "verifying_archive": (zipfile.ZipFile, "read", 1, "before"),
    "before_rename": (os, "replace", 0, "before"),
    "after_rename": (os, "replace", 0, "after"),
    "before_directory_fsync": (os, "fsync", 1, "before"),
    "after_directory_fsync": (os, "fsync", 1, "after"),
    "first_loose_removed": (Path, "unlink", 1, "after"),  # call 0 is the partial-file cleanup
    "all_loose_removed": (Path, "rmdir", 0, "before"),
    "raw_dir_removed": (Path, "rmdir", 0, "after"),
}


@pytest.mark.parametrize("sigkill", [False, True], ids=["exception", "sigkill"])
@pytest.mark.parametrize("step", _STEPS)
def test_stop_at_every_step_keeps_all_data_and_a_rerun_completes(tmp_path, monkeypatch, step: str, sigkill: bool) -> None:
    bdir = _write(tmp_path)
    raw = _raw(bdir)
    expected = verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)
    owner, name, nth, when = _STEPS[step]
    real, calls = getattr(owner, name), {"n": 0}

    def dying(*args, **kwargs):
        index = calls["n"]
        calls["n"] += 1
        if index == nth and when == "before":
            raise _Crash(step)
        value = real(*args, **kwargs)
        if index == nth:
            raise _Crash(step)
        return value

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, dying)
        with pytest.raises(_Crash):
            pack_bundle(bdir)
    if sigkill and not (bdir / RAW_ARCHIVE_NAME).exists():
        # A killed process runs no cleanup: its half-written temporary file is still there.
        (bdir / ".raw.zip.partial").write_bytes(b"half an archive")

    loose_complete = (bdir / "raw").is_dir() and _raw(bdir) == raw
    archive_complete = (bdir / RAW_ARCHIVE_NAME).exists() and _archived(bdir) == raw
    assert loose_complete or archive_complete
    assert (verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)) == expected

    result = _pack(tmp_path)
    assert (result.status, result.failed_count) == ("finished", 0)
    assert is_packed(bdir)
    # an empty raw/ may remain when only its removal was missed; nothing else may
    assert {p.name for p in bdir.iterdir()} - {"raw"} == {"items.jsonl", "manifest.json", RAW_ARCHIVE_NAME}
    assert (verify_bundle_directory(bdir), recompute_bundle_hashes_from_disk(bdir)) == expected


def test_loose_files_go_only_after_the_archive_was_verified_file_by_file(tmp_path, monkeypatch) -> None:
    bdir = _write(tmp_path)
    before = _tree(bdir)
    real = zipfile.ZipFile.writestr

    def corrupting(self, info, data, *args, **kwargs):
        return real(self, info, data[:-1] + b"!" if info.filename != "index.json" else data, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", corrupting)
    with pytest.raises(BundleIntegrityError, match="content_sha256 mismatch"):
        pack_bundle(bdir)
    assert _tree(bdir) == before


def test_bad_leftover_archive_is_rebuilt_from_loose_files_but_never_replaces_missing_ones(tmp_path: Path) -> None:
    whole, broken = _write(tmp_path, run_id="whole"), _write(tmp_path, run_id="broken")
    for bdir in (whole, broken):
        (bdir / RAW_ARCHIVE_NAME).write_bytes(b"junk")
    next((broken / "raw").iterdir()).unlink()
    before = _tree(broken)
    result = _pack(tmp_path)
    assert (result.packed_count, result.failed_count) == (1, 1)
    assert is_packed(whole) and verify_bundle_directory(whole)
    assert _tree(broken) == before


def test_empty_source_list_touches_nothing(tmp_path: Path, capsys) -> None:
    _write(tmp_path)
    policy = _policy_file(tmp_path / "policy.json")
    before = _tree(tmp_path)
    assert _pack(tmp_path, sources=()).status == "disabled"
    assert cli.main(["--policy-file", str(policy), "--root-dir", str(tmp_path), "pack-bundles"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
    assert _tree(tmp_path) == before


def test_only_listed_sources_past_the_age_are_packed_oldest_first_within_the_bundle_cap(tmp_path: Path) -> None:
    newest_old = _write(tmp_path, day="2026-11-19")
    at_cutoff = _write(tmp_path, day="2026-11-20")
    oldest = _write(tmp_path, source=MARKET_2, day="2026-09-01")
    news = _write(tmp_path, source=NEWS, day="2026-09-01")
    options = {"sources": [MARKET, MARKET_2], "max_bundles": 1}

    first = _pack(tmp_path, **options)
    assert (first.status, first.stopped_reason, first.packed_count) == ("stopped", "bundle_limit", 1)
    assert is_packed(oldest) and not is_packed(newest_old)
    second = _pack(tmp_path, **options)
    assert (second.status, second.packed_count) == ("finished", 1)
    assert is_packed(newest_old)
    assert not is_packed(at_cutoff) and not is_packed(news)
    assert _pack(tmp_path, **options).packed_count == 0


def test_time_cap_stops_inside_a_bundle_and_keeps_it_loose(tmp_path: Path) -> None:
    bdir = _write(tmp_path)
    before = _tree(bdir)
    ticks = iter(range(1000))
    result = _pack(tmp_path, max_seconds=4, monotonic=lambda: next(ticks))
    assert (result.status, result.stopped_reason, result.packed_count, result.failed_count) == (
        "stopped", "time_limit", 0, 0)
    assert _tree(bdir) == before


def test_second_pack_run_stands_aside(tmp_path: Path) -> None:
    bdir = _write(tmp_path)
    seen = []

    def nested() -> None:
        if not seen:
            seen.append(None)
            seen[0] = _pack(tmp_path).status

    assert _pack(tmp_path, stop_reason=nested).status == "finished"
    assert seen == ["already_running"] and is_packed(bdir)


@pytest.mark.parametrize(
    ("now", "reason"),
    [
        ("2026-12-21T06:39:00+00:00", None),  # Monday 14:39 Taipei
        ("2026-12-21T06:40:00+00:00", "close_capture_window"),
        ("2026-12-21T15:04:00+00:00", "close_capture_window"),
        ("2026-12-21T15:05:00+00:00", None),
        ("2026-12-20T08:00:00+00:00", None),  # Sunday
    ],
)
def test_pack_command_avoids_the_close_window(tmp_path, monkeypatch, capsys, now: str, reason: str | None) -> None:
    bdir = _write(tmp_path)
    policy = _policy_file(tmp_path / "policy.json", archive_sources=[MARKET])
    monkeypatch.setattr(cli, "_utcnow", lambda: datetime.fromisoformat(now))
    assert cli.main(["--policy-file", str(policy), "--root-dir", str(tmp_path), "pack-bundles"]) == 0
    assert json.loads(capsys.readouterr().out)["stopped_reason"] == reason
    assert is_packed(bdir) is (reason is None)


def test_pack_stands_aside_while_capture_close_runs_and_never_blocks_it(tmp_path, monkeypatch, capsys) -> None:
    from collector_stack import runner as runner_mod

    bdir = _write(tmp_path)
    policy = _policy_file(tmp_path / "policy.json", archive_sources=[MARKET])
    salt = tmp_path / "salt"
    salt.write_bytes(b"host-local-test-salt-9f8e7d6c5b4a3210-never-committed")
    base = ["--policy-file", str(policy), "--root-dir", str(tmp_path), "--salt-file", str(salt)]
    monkeypatch.setattr(cli, "_utcnow", lambda: NOW)  # outside the window: only the marker can stop it
    during = []

    def capture(runner, *, now):
        during.append(cli._close_capture_reason(tmp_path))
        during.append(_pack(tmp_path, stop_reason=lambda: cli._close_capture_reason(tmp_path)).stopped_reason)
        return runner_mod.CloseCaptureResult("2026-12-20", "not_trading_day")

    monkeypatch.setattr(runner_mod, "capture_same_day_close", capture)
    assert cli.main([*base, "capture-close", "--now", "2026-12-20T08:00:00Z"]) == 0
    assert during == ["close_capture_running", "close_capture_running"]
    assert not is_packed(bdir)

    # The packer only probes, so a capture can start in the middle of a pack run; the pack then stops.
    started = []

    def probe() -> str | None:
        started.append(None)
        if len(started) < 3:
            return cli._close_capture_reason(tmp_path)
        with cli._close_capture_running(tmp_path):
            return cli._close_capture_reason(tmp_path)

    assert _pack(tmp_path, stop_reason=probe).stopped_reason == "close_capture_running"
    assert not is_packed(bdir) and verify_bundle_directory(bdir)
    capsys.readouterr()
    assert cli.main([*base, "pack-bundles"]) == 0
    assert json.loads(capsys.readouterr().out)["packed_count"] == 1


def test_capture_close_still_runs_when_the_marker_cannot_be_written(tmp_path: Path) -> None:
    (tmp_path / "state").write_text("not a directory")
    with cli._close_capture_running(tmp_path):
        ran = True
    assert ran


def test_pack_command_reports_failures_with_exit_code_2(tmp_path, monkeypatch, capsys) -> None:
    _corrupt_content(_write(tmp_path))
    policy = _policy_file(tmp_path / "policy.json", archive_sources=[MARKET])
    monkeypatch.setattr(cli, "_utcnow", lambda: NOW)
    assert cli.main(["--policy-file", str(policy), "--root-dir", str(tmp_path), "pack-bundles"]) == 2
    assert json.loads(capsys.readouterr().out)["failed_count"] == 1


# ---- retention ----


def test_retention_by_source_and_pack_state(tmp_path: Path) -> None:
    now = datetime(2028, 12, 20, tzinfo=timezone.utc)
    expired = _write(tmp_path, day="2026-12-20", run_id="expired")  # 731 days
    expired_unpacked = _write(tmp_path, day="2026-12-20", run_id="unpacked")
    kept = _write(tmp_path, day="2026-12-21")  # exactly 730 days
    half = _write(tmp_path, day="2026-12-21", run_id="half")
    recent_unpacked = _write(tmp_path, day="2028-12-01")
    news_old, news_new = _write(tmp_path, source=NEWS, day="2028-09-01"), _write(tmp_path, source=NEWS, day="2028-12-01")
    other_market = _write(tmp_path, source=MARKET_2, day="2028-09-01")
    pack_bundle(other_market)  # packed, but its source is not listed: the 90-day rule applies
    for bdir in (expired, kept):
        pack_bundle(bdir)
    shutil.copytree(half / "raw", tmp_path / "copy")
    pack_bundle(half)
    shutil.copytree(tmp_path / "copy", half / "raw")  # interrupted before the loose files were removed

    result = prune_bundles(tmp_path, archive_sources=[MARKET], now=now)

    assert set(result.removed) == {expired, news_old.parent, other_market.parent}
    assert result.unpacked_retained == [expired_unpacked, half]
    assert not expired.exists() and not news_old.parent.exists() and not other_market.parent.exists()
    assert all(p.exists() for p in (expired_unpacked, kept, half, recent_unpacked, news_new))
    for bdir in (expired_unpacked, kept, half, recent_unpacked):
        verify_bundle_directory(bdir)

    pack_bundle(expired_unpacked)
    assert prune_bundles(tmp_path, archive_sources=[MARKET], now=now).removed == [expired_unpacked]
    assert not expired_unpacked.parent.exists()  # the empty date directory goes too


def test_interrupted_removal_is_finished_and_never_reported_as_unpacked(tmp_path, monkeypatch) -> None:
    now = datetime(2028, 12, 20, tzinfo=timezone.utc)
    bdir = _write(tmp_path, day="2026-10-01")
    pack_bundle(bdir)
    real = shutil.rmtree

    def dying(path, *args, **kwargs):
        (Path(path) / RAW_ARCHIVE_NAME).unlink()
        raise _Crash

    monkeypatch.setattr(bundle_mod.shutil, "rmtree", dying)
    with pytest.raises(_Crash):
        prune_bundles(tmp_path, archive_sources=[MARKET], now=now)
    monkeypatch.setattr(bundle_mod.shutil, "rmtree", real)
    result = prune_bundles(tmp_path, archive_sources=[MARKET], now=now)
    assert result.unpacked_retained == [] and not bdir.parent.exists()


def test_prune_command_reports_unpacked_bundles_only_when_sources_are_listed(tmp_path, capsys) -> None:
    bdir = _write(tmp_path, day="2020-01-02")
    policy = _policy_file(tmp_path / "policy.json", archive_sources=[MARKET])
    base = ["--root-dir", str(tmp_path), "prune", "--max-age-days", "90"]
    assert cli.main(["--policy-file", str(policy), *base]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["removed_count"], report["unpacked_retained_paths"]) == (0, [str(bdir)])
    assert bdir.exists()
    unlisted = _policy_file(tmp_path / "unlisted.json")
    assert cli.main(["--policy-file", str(unlisted), *base]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "pruned", "max_age_days": 90, "removed_count": 1, "removed_paths": [str(bdir.parent)]}
    assert not bdir.exists()


# ---- readers ----


def test_status_recollect_recovery_accepts_a_packed_bundle(tmp_path, test_hasher, fixtures_dir) -> None:
    from collector_stack.fetchers import FetchResponse, FixtureTransport
    from collector_stack.runner import CollectorRunner

    base = json.loads((fixtures_dir / "twse_mi_index_20261110.json").read_text(encoding="utf-8"))
    transport = FixtureTransport()
    transport.register("https://www.twse.com.tw/", lambda url: FetchResponse(
        requested_url=url, final_url=url, http_status=200, headers={},
        body=json.dumps({**base, "date": "20261110"}).encode()))
    runner = CollectorRunner(load_collector_config(DEFAULT_POLICY_PATH, env={}), root_dir=tmp_path,
                             hasher=test_hasher, transport=transport)
    runner.run_source(MARKET, run_id="status-recollect-2026-11-10",
                      collect_kwargs={"dates": ["2026-11-10"], "status_only": True})
    bdir = next((tmp_path / "bundles" / MARKET).glob("*/status-recollect-2026-11-10"))
    pack_bundle(bdir)
    assert is_packed(bdir)
    result = run_backfill(runner, MARKET, ["2026-11-10"], status_only=True, sleep_fn=lambda _: None)
    assert result.skipped_already_done == ["2026-11-10"] and result.fetched == []


def test_server_answers_the_same_for_loose_and_packed_raw_files(tmp_path: Path) -> None:
    bdir = _write(tmp_path)
    server = ReadOnlyBundleServer(tmp_path, bearer_token=TOKEN)
    base = f"/{bdir.relative_to(tmp_path)}"
    paths = [f"{base}/raw/{name}" for name in _raw(bdir)]
    paths += [f"{base}/raw/{'0' * 64}.json", f"{base}/raw", f"{base}/raw/", f"{base}/raw/x/y",
              f"{base}/manifest.json", f"{base}/items.jsonl", f"{base}/raw/../manifest.json"]
    requests = [(verb, path, headers) for path in paths for verb in ("GET", "HEAD", "POST", "PUT", "DELETE")
                for headers in (AUTH, {}, {"Authorization": "Bearer wrong"})]

    def answers():
        return [server.handle_request(method=v, path=p, headers=h) for v, p, h in requests]

    loose = answers()
    pack_bundle(bdir)
    assert answers() == loose

    by_request = {(v, p): r for (v, p, h), r in zip(requests, loose, strict=True) if h is AUTH}
    get, head = by_request["GET", paths[0]], by_request["HEAD", paths[0]]
    assert get.headers["Content-Type"] == "application/json"  # as Caddy sends it for the loose file
    assert get.status_code == 200 and get.headers["Content-Length"] == str(len(get.body))
    assert head.headers == get.headers and head.body == b""
    assert {r.status_code for (v, p, h), r in zip(requests, loose, strict=True) if h is not AUTH and v in ("GET", "HEAD")} == {401}
    assert {r.status_code for (v, _, _), r in zip(requests, loose, strict=True) if v not in ("GET", "HEAD")} == {405}
    assert by_request["GET", f"{base}/raw/{'0' * 64}.json"].status_code == 404


def test_server_reports_a_damaged_archive_and_hides_unfinished_files(tmp_path: Path) -> None:
    bdir = _write(tmp_path)
    name = next(iter(_raw(bdir)))
    server = ReadOnlyBundleServer(tmp_path, bearer_token=TOKEN)
    base = f"/{bdir.relative_to(tmp_path)}"

    def get(path: str) -> int:
        return server.handle_request(method="GET", path=path, headers=AUTH).status_code

    pack_bundle(bdir)
    assert get(f"{base}/raw/{name}") == 200
    (bdir / ".raw.zip.partial").write_bytes(b"half")
    assert get(f"{base}/.raw.zip.partial") == 404
    replacement = tmp_path / "junk"
    replacement.write_bytes(b"junk")
    replacement.replace(bdir / RAW_ARCHIVE_NAME)
    assert get(f"{base}/raw/{name}") == 500
    assert get(f"{base}/raw/a\x00b") == 403


def test_http_front_serves_packed_bytes_and_keeps_401_404_405(tmp_path: Path) -> None:
    bdir = _write(tmp_path)
    name, body = next(iter(_raw(bdir).items()))
    pack_bundle(bdir)
    path = f"/{bdir.relative_to(tmp_path)}/raw/{name}"
    httpd = make_http_server(ReadOnlyBundleServer(tmp_path, bearer_token=TOKEN), host="127.0.0.1", port=0)

    def ask(verb: str, target: str, token: str | None = TOKEN) -> tuple[int, dict[str, str], bytes]:
        ours, theirs = socket.socketpair()  # no network: the handler talks to one end of a local pair
        with ours, theirs:
            auth = f"Authorization: Bearer {token}\r\n" if token else ""
            ours.sendall(f"{verb} {target} HTTP/1.1\r\nHost: x\r\n{auth}\r\n".encode())
            httpd.RequestHandlerClass(theirs, ("127.0.0.1", 1), httpd)
            theirs.shutdown(socket.SHUT_WR)
            reply = b"".join(iter(lambda: ours.recv(65536), b""))
        head, _, payload = reply.partition(b"\r\n\r\n")
        first, *lines = head.decode().split("\r\n")
        return int(first.split()[1]), dict(line.split(": ", 1) for line in lines), payload

    try:
        status, headers, payload = ask("GET", path)
        assert (status, payload, headers["Content-Length"]) == (200, body, str(len(body)))
        assert ask("HEAD", path) == (200, headers, b"")
        assert ask("GET", path, token=None)[0] == ask("GET", path, token="wrong")[0] == 401
        assert ask("GET", path + "x")[0] == ask("GET", "/secret.txt")[0] == 404
        assert ask("GET", "/bundles/%2e%2e/%2e%2e/etc/passwd")[0] == 403
        assert {ask(verb, path)[0] for verb in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "PROPFIND")} == {405}
    finally:
        httpd.server_close()


def test_serve_command_needs_a_strong_token(tmp_path, monkeypatch) -> None:
    from http.server import ThreadingHTTPServer

    served = []
    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", lambda self: served.append(self.server_address))
    monkeypatch.delenv("COLLECTOR_BUNDLE_TOKEN", raising=False)
    command = ["--root-dir", str(tmp_path), "serve-bundles", "--port", "0"]
    with pytest.raises(SystemExit):
        cli.main(command)
    monkeypatch.setenv("COLLECTOR_BUNDLE_TOKEN", TOKEN)
    assert cli.main(command) == 0
    assert len(served) == 1 and served[0][0] == "127.0.0.1"
    assert _tree(tmp_path) == {}
