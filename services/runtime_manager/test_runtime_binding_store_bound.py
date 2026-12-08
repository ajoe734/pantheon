"""Two-tier runtime binding store: hot working set + compact archive."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.runtime_manager.runtime_binding import (
    RuntimeBinding,
    RuntimeBindingStore,
)

NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def _b(bid, pool="pool-1", status="active", retired_days=None, parent=None, **meta):
    m = {"tenant_id": "t1", "persona_id": "p1", "junk": "x" * 500, **meta}
    if parent:
        m.update(replacement_parent_binding_id=parent, replacement_kind="forward")
    return RuntimeBinding(
        binding_id=bid, runtime_id="rt", capital_pool_id=pool, artifact_id="a",
        artifact_version="1", deployment_mode="paper", effective_at=_iso(200),
        status=status, plan_id=f"plan-{bid}", persona_capital_binding_id="pcb",
        retired_at=_iso(retired_days) if retired_days is not None else None,
        metadata=m,
    )


def _store(tmp: Path, **kw) -> RuntimeBindingStore:
    return RuntimeBindingStore(tmp / "runtime_bindings.json", now_fn=lambda: NOW, **kw)


def _seed(tmp: Path, records) -> None:
    s = _store(tmp)
    s._bindings = {b.binding_id: b for b in records}
    s._save()


def test_old_terminal_rotates_and_detail_read_serves_archive(tmp_path):
    _seed(tmp_path, [_b("old", status="retired", retired_days=90),
                     _b("recent", status="retired", retired_days=5, parent="old"),
                     _b("live", parent="recent")])
    s = _store(tmp_path)
    assert {b.binding_id for b in s.list_all()} == {"recent", "live"}
    old = s.get("old")
    assert old is not None and old.status == "retired"
    assert old.metadata["tenant_id"] == "t1" and "junk" not in old.metadata
    assert (tmp_path / "runtime_bindings_archive.jsonl").exists()


def test_pool_and_plan_reads_include_archived_lineage(tmp_path):
    _seed(tmp_path, [_b("old", status="retired", retired_days=90),
                     _b("live", parent="old")])
    s = _store(tmp_path)
    assert {b.binding_id for b in s.find_by_pool("pool-1")} == {"live"}
    assert {b.binding_id for b in s.find_by_pool("pool-1", include_archived=True)} == {"old", "live"}
    assert [b.binding_id for b in s.find_by_plan("plan-old", include_archived=True)] == ["old"]


def test_lifecycle_across_move(tmp_path):
    s = _store(tmp_path)
    s.create(_b("a"))
    new = _b("b", parent="a")
    s.cutover("a", new, retired_at=_iso(60))
    # next save rotates the 60-day-old retired source
    s.patch_metadata("b", {"k": 1})
    assert s.get("a").status == "retired"
    assert "a" not in {b.binding_id for b in s.list_all()}
    s.transition_status("b", "pending_pause")
    s.transition_status("b", "paused")
    s.transition_status("b", "active")
    with pytest.raises(Exception):
        s.transition_status("a", "active")  # archived is terminal
    with pytest.raises(Exception):
        s.create(_b("a"))  # id already used by archive
    reloaded = _store(tmp_path)
    assert reloaded.get("a").status == "retired" and reloaded.get("b").status == "active"


def test_crash_between_archive_and_canonical_keeps_binding(tmp_path):
    _seed(tmp_path, [_b("old", status="retired", retired_days=90), _b("live")])
    s = _store(tmp_path)  # old already archived; simulate crash window by duplicating
    canonical = tmp_path / "runtime_bindings.json"
    import json
    recs = json.loads(canonical.read_text())
    recs.append(_b("old", status="retired", retired_days=90).to_dict())
    canonical.write_text(json.dumps(recs))
    r = _store(tmp_path)
    assert r.get("old") is not None
    assert "old" not in {b.binding_id for b in r.list_archived()} or "old" not in {b.binding_id for b in r.list_all()}


def test_failed_canonical_write_does_not_lose_binding(tmp_path, monkeypatch):
    s = _store(tmp_path)
    s.create(_b("old", status="retired", retired_days=90))  # created terminal; rotates on this save
    s.create(_b("live", pool="p2"))
    orig = RuntimeBindingStore._write_records
    def boom(path, records, backup=None):
        if path.name == "runtime_bindings.json":
            raise OSError("disk")
        return orig(path, records, backup)
    monkeypatch.setattr(RuntimeBindingStore, "_write_records", staticmethod(boom))
    with pytest.raises(OSError):
        s.create(_b("x", pool="p3"))
    monkeypatch.setattr(RuntimeBindingStore, "_write_records", staticmethod(orig))
    r = _store(tmp_path)
    assert r.get("old") is not None and r.get("live") is not None


def test_bak_recovery_still_works(tmp_path):
    s = _store(tmp_path)
    s.create(_b("live"))
    (tmp_path / "runtime_bindings.json").unlink()
    assert _store(tmp_path).get("live") is not None


def test_archive_cap_evicts_only_fully_retired_pools(tmp_path):
    recs = [_b(f"r{i}", pool=f"dead-{i}", status="retired", retired_days=100 + i) for i in range(6)]
    recs += [_b("anc", pool="alive", status="retired", retired_days=400),
             _b("alive-now", pool="alive")]
    _seed(tmp_path, recs)
    s = _store(tmp_path, archive_max_records=4)
    s._save()
    ids = {b.binding_id for b in s.list_archived()}
    assert "anc" in ids  # live account lineage never truncated
    assert len(ids) <= 4 + 1
    assert "r5" not in ids  # oldest fully retired evicted first


def test_legacy_copies_dry_run_and_apply(tmp_path):
    _seed(tmp_path, [_b("live")])
    for n in ("runtime_bindings.json.bak.pre-null-lineage-retire-20261002T161440Z",
              "runtime_bindings.json.pre-null-lineage-retire-20261002T161440Z"):
        (tmp_path / n).write_text("[]")
    # construction already applied cleanup; recreate and dry-run explicitly
    for n in ("runtime_bindings.json.bak.pre-null-lineage-retire-20261002T161440Z",
              "runtime_bindings.json.pre-null-lineage-retire-20261002T161440Z"):
        (tmp_path / n).write_text("[]")
    s = RuntimeBindingStore(tmp_path / "runtime_bindings.json")
    assert len(s.legacy_cleanup_report["removed"]) == 2
    for n in s.legacy_cleanup_report["removed"]:
        (tmp_path / n).write_text("[]")
    dry = s.cleanup_legacy_copies(dry_run=True)
    assert len(dry["files"]) == 2 and not dry["removed"]
    assert (tmp_path / "runtime_bindings.json").exists()


def test_http_detail_pool_and_desired_state(tmp_path):
    import importlib.util, os, sys
    from unittest import mock
    root = Path(__file__).resolve().parents[1] / "runtime-manager"
    sys.path.insert(0, str(root))
    store_path = tmp_path / "runtime_bindings.json"
    _seed(tmp_path, [
        _b("old", status="retired", retired_days=90),
        _b("recent", status="retired", retired_days=5, parent="old"),
        _b("live", parent="recent"),
    ])
    spec = importlib.util.spec_from_file_location("rm_main_store_bound", root / "main.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {
        "PANTHEON_RUNTIME_BINDING_STORE_PATH": str(store_path),
        "PANTHEON_SINGLE_RUNTIME_ENFORCED": "true",
    }):
        spec.loader.exec_module(mod)
        client = mod.app.test_client()
        auth = {"Authorization": "Bearer test-token:operator"}
        r = client.get("/api/runtime-bindings/old", headers=auth)
        assert r.status_code == 200 and r.get_json()["status"] == "retired"
        r = client.get("/api/runtime-bindings?pool_id=pool-1", headers=auth)
        assert {b["binding_id"] for b in r.get_json()["bindings"]} == {"old", "recent", "live"}
        r = client.get("/api/runtime-fleet/desired-state?include_excluded=true", headers=auth)
        body = r.get_json()
        txt = str(body)
        assert "recent" in txt and "'old'" not in txt.replace("replacement_parent_binding_id': 'old'", "")


# ---------------------------------------------------------------------------
# Review-round additions: startup rotation, eviction, .bak, archived immutability,
# real lineage verifier, service.replace across rotation, true mid-move failure.
# ---------------------------------------------------------------------------
import json


def test_startup_load_rotates_preexisting_old_terminal(tmp_path):
    canonical = tmp_path / "runtime_bindings.json"
    recs = [_b("old", status="retired", retired_days=90), _b("live")]
    canonical.write_text(json.dumps([b.to_dict() for b in recs]))
    s = _store(tmp_path)  # no later write happens
    assert {b.binding_id for b in s.list_all()} == {"live"}
    assert s.get("old") is not None
    assert "old" not in {r["binding_id"] for r in json.loads(canonical.read_text())}
    assert "old" in (tmp_path / "runtime_bindings_archive.jsonl").read_text()


def test_eviction_does_not_protect_pools_rotated_in_same_save(tmp_path):
    recs = [_b(f"r{i}", pool=f"dead-{i}", status="retired", retired_days=100 + i) for i in range(6)]
    canonical = tmp_path / "runtime_bindings.json"
    canonical.write_text(json.dumps([b.to_dict() for b in recs]))
    s = _store(tmp_path, archive_max_records=4)  # rotation + eviction in one save
    assert len(s.list_archived()) <= 4
    assert "r5" not in {b.binding_id for b in s.list_archived()}


def test_empty_hot_set_does_not_resurrect_stale_bak(tmp_path):
    canonical = tmp_path / "runtime_bindings.json"
    canonical.write_text(json.dumps([_b("old", status="retired", retired_days=90).to_dict()]))
    s = _store(tmp_path)
    assert s.list_all() == []
    canonical.unlink()  # force recovery path
    r = _store(tmp_path)
    assert r.list_all() == [] and r.get("old") is not None


def test_patch_metadata_rejects_archived_binding(tmp_path):
    canonical = tmp_path / "runtime_bindings.json"
    canonical.write_text(json.dumps([_b("old", status="retired", retired_days=90).to_dict(),
                                     _b("live").to_dict()]))
    s = _store(tmp_path)
    with pytest.raises(Exception):
        s.patch_metadata("old", {"k": 1})
    assert "old" not in {b.binding_id for b in s.list_all()}
    assert "k" not in s.get("old").metadata


def test_verified_paper_account_lineage_across_archived_predecessor(tmp_path):
    from services.execution.lean_runtime.paper_runtime import verified_paper_account_lineage

    canonical = tmp_path / "runtime_bindings.json"
    canonical.write_text(json.dumps([
        _b("old", status="retired", retired_days=90).to_dict(),
        _b("live", parent="old").to_dict(),
    ]))
    s = _store(tmp_path)
    assert "old" not in {b.binding_id for b in s.list_all()}
    catalog = [b.to_dict() for b in s.find_by_pool("pool-1", include_archived=True)]
    live = next(b for b in catalog if b["binding_id"] == "live")
    chain = verified_paper_account_lineage(live, catalog)
    assert [b["binding_id"] for b in chain] == ["old", "live"]
    # Without the archived predecessor the verifier fails closed (why archive is included).
    with pytest.raises(ValueError):
        verified_paper_account_lineage(live, [live])


def test_service_replace_and_replay_across_rotation(tmp_path):
    import importlib.util as ilu
    from services.runtime_manager import RuntimeManagerService

    helper_path = Path(__file__).resolve().parents[1] / "runtime-manager/test_runtime_manager.py"
    spec = ilu.spec_from_file_location("store_bound_replace_helpers", helper_path)
    helpers = ilu.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    path = tmp_path / "bindings.json"
    svc = RuntimeManagerService(store_path=path)
    old = svc.deploy(helpers._valid_deploy_request(runtime_id="rt-store-bound"))
    request = helpers._valid_replace_request(old.binding_id, runtime_id=old.runtime_id)
    first = svc.replace(request)
    new_id = first["new_binding"]["binding_id"]
    # Move the clock past the hot window; the next save rotates the retired source.
    later = datetime.now(timezone.utc) + timedelta(days=60)
    svc.store._now_fn = lambda: later
    # An attached retirement emitter holds an unacked retirement hot; ack it.
    svc.store.patch_metadata(
        old.binding_id,
        {"retirement_telemetry_event_id": "e", "retirement_telemetry_acked_at": "2026-12-08T00:00:00Z"},
    )
    svc.store.patch_metadata(new_id, {"touch": 1})
    assert old.binding_id not in {b.binding_id for b in svc.store.list_all()}
    assert svc.get(old.binding_id).status == "retired"
    replay = svc.replace(request)
    assert replay["replayed"] is True
    assert replay["new_binding"]["binding_id"] == new_id


def test_mid_move_canonical_write_failure_keeps_binding_in_a_file(tmp_path, monkeypatch):
    clock = {"now": NOW - timedelta(days=100)}
    s = RuntimeBindingStore(tmp_path / "runtime_bindings.json", now_fn=lambda: clock["now"])
    s.create(_b("old", status="retired", retired_days=90))
    s.create(_b("live", pool="p2"))
    canonical = tmp_path / "runtime_bindings.json"
    archive = tmp_path / "runtime_bindings_archive.jsonl"
    assert "old" in {r["binding_id"] for r in json.loads(canonical.read_text())}
    clock["now"] = NOW  # old is now past the hot window: next save moves it
    orig = RuntimeBindingStore._write_records

    def boom(path, records, backup=None):
        if path.name == "runtime_bindings.json":
            # archive already holds the moved record when canonical write is attempted
            assert "old" in archive.read_text()
            raise OSError("disk")
        return orig(path, records, backup)

    monkeypatch.setattr(RuntimeBindingStore, "_write_records", staticmethod(boom))
    with pytest.raises(OSError):
        s.create(_b("x", pool="p3"))
    monkeypatch.setattr(RuntimeBindingStore, "_write_records", staticmethod(orig))
    assert "old" in {b.binding_id for b in s.list_all()}  # memory unchanged
    assert "old" in {r["binding_id"] for r in json.loads(canonical.read_text())}  # never in neither
    r = RuntimeBindingStore(canonical, now_fn=lambda: NOW)
    assert r.get("old") is not None and r.get("live") is not None
    assert r.get("x") is None


class _FakeSenderObserver:
    def __call__(self, binding):
        pass


def test_unacked_retirement_stays_hot_and_ack_lands_in_archive(tmp_path):
    store = _store(tmp_path)
    store.add_retirement_observer(_FakeSenderObserver())
    store.create(_b("rb-old", pool="p-old"))
    store.retire("rb-old", retired_at=_iso(90))
    assert store.list_archived() == []  # unacked: held hot
    store.patch_metadata(
        "rb-old",
        {"retirement_telemetry_event_id": "e1", "retirement_telemetry_acked_at": _iso(0)},
    )
    store.create(_b("rb-new", pool="p-new"))  # next save rotates the acked one
    assert [b.binding_id for b in store.list_archived()] == ["rb-old"]
    store.patch_metadata("rb-old", {"retirement_telemetry_acked_at": "2026-12-09T00:00:00Z"})
    reloaded = _store(tmp_path)
    assert reloaded.get("rb-old").metadata["retirement_telemetry_acked_at"] == "2026-12-09T00:00:00Z"
    with pytest.raises(Exception):
        store.patch_metadata("rb-old", {"other": 1})
