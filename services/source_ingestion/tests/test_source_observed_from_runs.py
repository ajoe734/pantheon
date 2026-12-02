"""SRC-OBSERVED-STATE-FROM-RUNS-R2: completed ingest runs update the instance's observed state."""
from __future__ import annotations

import contextlib
from datetime import datetime
from pathlib import Path

import pytest

from services.source_ingestion.chip_publication_schedule import CHIP_PUBLICATION_SCHEDULES
from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2  # noqa: F401
from services.source_ingestion.source_management_commands import (
    RUN_DERIVED_REASON,
    build_run_derived_observed_state,
    record_run_observed_state,
)
from services.source_ingestion.source_management_import import import_configured_connectors
from services.source_ingestion.source_management_models import (
    CanaryState,
    CredentialState,
    EffectiveLifecycleState,
    HealthState,
    ReconciliationStatus,
    SourceObservedState,
    ValidationState,
)
from services.source_ingestion.source_management_store import (
    JsonlSourceManagementStore,
    PostgresSourceManagementStore,
)
from services.source_ingestion.tests.test_chip_readback_published_session_freshness import freshness
from services.source_ingestion.tests.test_collector_outcome_truth import setup_governed_pipeline


def _prior(instance_id: str, *, revision: int = 1, cred=CredentialState.CREDENTIAL_UNAVAILABLE, reasons=("source:legacy_projection",)):
    return SourceObservedState(
        source_instance_id=instance_id, desired_revision=1, observed_revision=revision,
        reconciliation_status=ReconciliationStatus.DRIFTED, effective_lifecycle=EffectiveLifecycleState.ENABLED,
        definition={"definition_id": "d", "deployment_sha": "sha", "state": "supported"},
        credential_state=cred, validation_state=ValidationState.PASSED, canary_state=CanaryState.PASSED,
        health_state=HealthState.DEGRADED,
        freshness={"last_success_at": "2026-11-20T08:11:53Z", "watermark": None, "age_seconds": 1, "sla_seconds": 3600},
        reasons=reasons, observed_at="2026-11-20T08:14:54Z",
    )


class _Inst:
    data_source_id = "src-x"
    definition_id = "d"


class _Desired:
    revision = 1
    desired_lifecycle = "enabled"


def _build(freshness_summary, run_status, prior=None):
    return build_run_derived_observed_state(
        prior=prior if prior is not None else _prior("src-x"),
        desired=_Desired(), instance=_Inst(), freshness=freshness_summary, run_status=run_status,
    )


@pytest.mark.parametrize("connector_id", [c for c in CHIP_PUBLICATION_SCHEDULES if c.startswith("tw-taifex-")])
def test_not_yet_published_chip_session_reads_healthy_not_degraded(connector_id):
    now = datetime.fromisoformat("2026-11-30T23:40:00+00:00")  # Tuesday 07:40 Taipei, prior session pending
    summary, _ = freshness(connector_id, now, "2026-11-27")
    assert summary["status"] == "not_yet_published"
    obs = _build(summary, "completed")
    assert obs.health_state == HealthState.HEALTHY
    assert "not_yet_published" in obs.reasons
    assert obs.freshness["status"] == "not_yet_published"
    assert obs.freshness["last_success_at"] == summary["last_success_at"]


def test_provider_publication_late_reads_stale_with_named_reason():
    connector_id = next(c for c in CHIP_PUBLICATION_SCHEDULES if c.startswith("tw-taifex-"))
    summary, _ = freshness(connector_id, datetime.fromisoformat("2026-12-01T01:30:00+00:00"), "2026-11-27")
    assert summary["status"] == "provider_publication_late"
    obs = _build(summary, "completed")
    assert obs.health_state == HealthState.STALE
    assert "freshness_provider_publication_late" in obs.reasons


def test_failed_run_reads_degraded_with_named_reason():
    summary = {"status": "degraded", "last_typed_failure": {"code": "upstream_timeout", "category": "network"},
               "latest_run": {"ingest_run_id": "run-9", "status": "failed", "finished_at": "2026-12-01T01:00:00Z"}}
    obs = _build(summary, "failed")
    assert obs.health_state == HealthState.DEGRADED
    assert "run_failed:upstream_timeout" in obs.reasons
    assert obs.last_run["ingest_run_id"] == "run-9"
    assert obs.credential_state == CredentialState.CREDENTIAL_UNAVAILABLE  # a network failure proves nothing


def test_completed_run_proves_credential_and_records_booleans_only():
    obs = _build({"status": "fresh", "last_success_at": "2026-12-01T00:00:00Z"}, "completed")
    assert obs.credential_state == CredentialState.READY
    assert obs.usage["credential"] == {"required": True, "present": True, "valid": True}
    not_required = _build({"status": "fresh"}, "completed", prior=_prior("src-x", cred=CredentialState.NOT_REQUIRED))
    assert not_required.usage["credential"] == {"required": False, "present": True, "valid": True}


def test_auth_failure_marks_credential_invalid():
    obs = _build({"status": "degraded", "last_typed_failure": {"code": "401", "category": "auth"}}, "failed")
    assert obs.credential_state == CredentialState.INVALID
    assert obs.usage["credential"]["valid"] is False


def test_revision_rewritten_in_place_after_first_run_derived_record():
    first = _build({"status": "fresh"}, "completed", prior=_prior("src-x", revision=1))
    assert first.observed_revision == 2 and RUN_DERIVED_REASON in first.reasons
    second = _build({"status": "fresh"}, "completed", prior=first)
    assert second.observed_revision == 2


def _jsonl_store(tmp_path, cap=5):
    return JsonlSourceManagementStore(tmp_path, max_observed_snapshots_per_instance=cap)


def test_jsonl_run_writes_are_append_only_and_bounded(tmp_path):
    store = _jsonl_store(tmp_path, cap=3)
    obs = _prior("src-x", revision=1)
    store.save_observed_snapshot(obs)
    run_obs = _build({"status": "fresh"}, "completed", prior=obs)
    path = tmp_path / "source_observed_snapshots.jsonl"
    store.save_run_observed_snapshot(run_obs)
    lines_after_one = len(path.read_text().splitlines())
    for _ in range(50):
        store.save_run_observed_snapshot(_build({"status": "fresh"}, "completed", prior=store.get_latest_observed_snapshot("src-x")))
    assert len(store.list_observed_snapshots("src-x")) == 2  # legacy rev 1 + one run-derived rev
    assert len(path.read_text().splitlines()) == lines_after_one + 50  # appends, never a rewrite per run
    reopened = _jsonl_store(tmp_path, cap=3)
    assert reopened.get_latest_observed_snapshot("src-x").observed_revision == 2


def test_jsonl_compacts_after_append_bound(tmp_path, monkeypatch):
    import services.source_ingestion.source_management_store as module

    monkeypatch.setattr(module, "OBSERVED_FILE_COMPACT_AFTER_APPENDS", 10)
    store = _jsonl_store(tmp_path)
    obs = _build({"status": "fresh"}, "completed", prior=_prior("src-x"))
    for _ in range(25):
        store.save_run_observed_snapshot(obs)
    lines = (tmp_path / "source_observed_snapshots.jsonl").read_text().splitlines()
    assert len(lines) <= 11


def test_jsonl_prunes_at_cap_when_commands_add_revisions(tmp_path):
    store = _jsonl_store(tmp_path, cap=3)
    prior = _prior("src-x", revision=1)
    store.save_observed_snapshot(prior)
    for _ in range(6):
        run_obs = _build({"status": "fresh"}, "completed", prior=store.get_latest_observed_snapshot("src-x"))
        store.save_run_observed_snapshot(run_obs)
        cmd = _prior("src-x", revision=run_obs.observed_revision + 1)  # a command writes the next revision
        store.save_observed_snapshot(cmd)
    revs = [o.observed_revision for o in store.list_observed_snapshots("src-x")]
    assert len(revs) == 3 and revs == sorted(revs, reverse=True)
    assert _jsonl_store(tmp_path, cap=3).get_latest_observed_snapshot("src-x").observed_revision == revs[0]


class _FakeConn:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=()):
        self.log.append((" ".join(sql.split()), params))
        return self


def test_postgres_run_write_is_one_upsert_plus_capped_prune(monkeypatch):
    store = PostgresSourceManagementStore("postgresql://localhost/test", bootstrap=False,
                                          max_observed_snapshots_per_instance=7)
    log: list = []

    @contextlib.contextmanager
    def fake_connect():
        yield _FakeConn(log)

    monkeypatch.setattr(store, "_connect", fake_connect)
    store.save_run_observed_snapshot(_build({"status": "fresh"}, "completed"))
    assert len(log) == 2  # O(1): no read, no scan
    upsert, prune = log
    assert upsert[0].startswith("INSERT INTO source_ingest.source_observed_snapshots")
    assert "ON CONFLICT (source_instance_id, observed_revision) DO UPDATE" in upsert[0]
    assert prune[0].startswith("DELETE FROM source_ingest.source_observed_snapshots")
    assert prune[1][-1] == 7 and prune[1][0] == "src-x"


def _hosted_runtime(tmp_path, monkeypatch):
    runtime, connector, _ = setup_governed_pipeline(tmp_path, monkeypatch, "macro", producer=True)
    runtime.schedule_config_store.upsert_schedule(connector.connector_id, interval_seconds=60, enabled=True)
    import_configured_connectors(
        management_store=runtime.source_management_store, connector_store=runtime.connector_store,
        schedule_config_store=runtime.schedule_config_store, runtime=runtime, exclude_test_fixtures=False,
    )
    return runtime, connector


def test_scheduled_run_updates_observed_state_through_store(tmp_path, monkeypatch):
    from services.source_ingestion.api_models import RunScheduledRequest

    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    store = runtime.source_management_store
    instance = store.get_instance_by_connector_id(connector.connector_id)
    before = store.get_latest_observed_snapshot(instance.data_source_id)
    assert before is not None and RUN_DERIVED_REASON not in before.reasons
    out = runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[connector.connector_id]))
    assert not out["failed"], out
    after = store.get_latest_observed_snapshot(instance.data_source_id)
    assert RUN_DERIVED_REASON in after.reasons
    run_id = out["ran"][0]["receipt"]["ingest_run_id"]
    assert after.last_run["ingest_run_id"] == run_id
    assert after.freshness["last_success_at"] == out["ran"][0]["receipt"]["finished_at"]
    # Health follows the runtime's own freshness rule (fixture bundle rows carry an old source timestamp).
    rule = runtime._connector_freshness_summary(connector.connector_id)
    assert after.freshness["status"] == rule["status"]
    expected = HealthState.STALE if rule["status"] in {"stale", "provider_publication_late"} else HealthState.HEALTHY
    assert after.health_state == expected
    assert after.observed_at >= before.observed_at
    # Desired state untouched by a run.
    assert store.get_desired_state(instance.data_source_id).revision == 1
    # Second run rewrites the same record.
    runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[connector.connector_id]))
    again = store.get_latest_observed_snapshot(instance.data_source_id)
    assert again.observed_revision == after.observed_revision
    assert len(store.list_observed_snapshots(instance.data_source_id)) == 2


def test_failed_post_processing_run_reads_degraded(tmp_path, monkeypatch):
    import services.source_ingestion.pipeline as module

    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "persist_latest_market_snapshots",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("fixture persistence failure")))
    with pytest.raises(OSError):
        runtime.pipeline.run_job(connector=connector, trace_id="t", trigger_type="scheduled",
                                 fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="t"))
    store = runtime.source_management_store
    obs = store.get_latest_observed_snapshot(store.get_instance_by_connector_id(connector.connector_id).data_source_id)
    assert obs.health_state == HealthState.DEGRADED
    assert any(r.startswith("run_failed:") for r in obs.reasons)


def test_unregistered_connector_is_a_no_op(tmp_path):
    store = _jsonl_store(tmp_path)
    assert record_run_observed_state(store, connector_id="nope", freshness={}, run_status="completed") is None


def test_run_path_never_lists_or_reloads_management_store(tmp_path, monkeypatch):
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    store = runtime.source_management_store

    def boom(*a, **k):
        raise AssertionError("ingest path must not scan the management store")

    for name in ("list_instances", "list_desired_states", "list_observed_snapshots", "reload"):
        monkeypatch.setattr(store, name, boom)
    assert runtime.record_run_observed_state(connector.connector_id, run_status="completed") is True


def test_delivery_ack_failure_writes_observed_state_once_as_failed(tmp_path, monkeypatch):
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    calls: list[str] = []
    original = runtime.record_run_observed_state

    def spy(connector_id, *, run_status):
        calls.append(run_status)
        return original(connector_id, run_status=run_status)

    monkeypatch.setattr(runtime, "record_run_observed_state", spy)
    fetch = runtime.pipeline.configured_fetch(connector.connector_id, trace_id="t")

    def failing_fetch(*a, **k):
        batch = fetch(*a, **k)
        return batch

    import services.source_ingestion.pipeline as module

    monkeypatch.setattr(
        module, "persist_latest_market_snapshots",
        lambda *a, **k: (_ for _ in ()).throw(OSError("ack-stage stand-in failure")),
    )
    with pytest.raises(OSError):
        runtime.pipeline.run_job(connector=connector, trace_id="t", trigger_type="scheduled", fetch_batch=failing_fetch)
    assert calls == ["failed"]


def test_connector_freshness_snapshot_ignores_unrelated_history(tmp_path, monkeypatch):
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    from services.source_ingestion.api_models import RunScheduledRequest

    runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[connector.connector_id]))
    store = runtime.store
    base = store.read_connector_freshness_snapshot(connector.connector_id)
    # Unrelated history must not be touched by the connector-scoped read.
    class Boom(dict):
        def values(self):
            raise AssertionError("connector snapshot scanned the global map")

    monkeypatch.setattr(store, "_runs", Boom(store._runs))
    monkeypatch.setattr(store, "_receipts", Boom(store._receipts))
    again = store.read_connector_freshness_snapshot(connector.connector_id)
    assert [r.ingest_run_id for r in again["runs"]] == [r.ingest_run_id for r in base["runs"]]
    assert [r.ingest_run_id for r in again["receipts"]] == [r.ingest_run_id for r in base["receipts"]]


def test_genuine_watermark_ack_failure_projects_failed_last_run(tmp_path, monkeypatch):
    """Real post-processing OSError at the delivery-ack stage: last_run and health agree on failed."""
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(
        runtime.store, "update_watermark",
        lambda *a, **k: (_ for _ in ()).throw(OSError("watermark ack failure")),
    )
    with pytest.raises(OSError):
        runtime.pipeline.run_job(connector=connector, trace_id="t", trigger_type="scheduled",
                                 fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="t"))
    store = runtime.source_management_store
    obs = store.get_latest_observed_snapshot(store.get_instance_by_connector_id(connector.connector_id).data_source_id)
    assert obs.health_state == HealthState.DEGRADED
    assert any(r.startswith("run_failed:post_processing_failed") for r in obs.reasons)
    assert obs.last_run["status"] == "failed"


def test_run_write_prunes_only_its_own_instance(tmp_path, monkeypatch):
    store = _jsonl_store(tmp_path, cap=1)
    store.save_observed_snapshot(_prior("src-a", revision=1))
    store.save_observed_snapshot(_prior("src-b", revision=1))

    class _Guard(dict):
        def items(self):
            raise AssertionError("fleet scan on run write path")

    store._observed = _Guard(store._observed)
    store.save_run_observed_snapshot(_prior("src-a", revision=2))
    assert list(store._observed["src-a"]) == [2]


def test_jsonl_disk_bound_survives_restart_each_write(tmp_path):
    import services.source_ingestion.source_management_store as module

    path = tmp_path / "source_observed_snapshots.jsonl"
    for i in range(1, module.OBSERVED_FILE_COMPACT_AFTER_APPENDS + 6):
        store = _jsonl_store(tmp_path, cap=1)  # constructor == restart
        store.save_run_observed_snapshot(_prior("src-x", revision=i))
        assert len(path.read_text().splitlines()) <= 1 + module.OBSERVED_FILE_COMPACT_AFTER_APPENDS + 1
    reopened = _jsonl_store(tmp_path, cap=1)
    assert len(reopened.list_observed_snapshots("src-x")) == 1
    assert len(path.read_text().splitlines()) <= 1 + module.OBSERVED_FILE_COMPACT_AFTER_APPENDS


def test_jsonl_reload_compacts_duplicate_revisions(tmp_path):
    import services.source_ingestion.source_management_store as module

    store = _jsonl_store(tmp_path, cap=5)
    obs = _prior("src-x", revision=1)
    for _ in range(module.OBSERVED_FILE_COMPACT_AFTER_APPENDS + 50):
        store._append_line(store._observed_path, "source_observed_snapshot", "src-x::1", obs.to_dict())
    reopened = _jsonl_store(tmp_path, cap=5)
    assert len(reopened._observed_path.read_text().splitlines()) == 1


def _guard_global_reads(runtime, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("run-derived write must not read fleet freshness or scan all source records")

    monkeypatch.setattr(runtime, "_grouped_freshness_snapshot", boom)
    monkeypatch.setattr(runtime, "_sync_and_list_source_records", boom)
    monkeypatch.setattr(runtime, "_latest_source_record_by_connector", boom)


def _no_store_record_reads(runtime, monkeypatch):
    """Any record read from the evidence store (page index or tenant scan) fails the test."""
    import services.source_ingestion.pg_store as pg

    def boom(*a, **k):
        raise AssertionError("run-derived write must not read stored source records")

    monkeypatch.setattr(pg, "read_source_records_page", boom)
    monkeypatch.setattr(runtime.evidence_repository, "list_source_records", boom)
    _guard_global_reads(runtime, monkeypatch)


def _chip_runtime(tmp_path, monkeypatch):
    import services.source_ingestion.runtime as module
    from services.source_ingestion.api_models import RunScheduledRequest

    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[connector.connector_id]))
    chip_id = next(iter(CHIP_PUBLICATION_SCHEDULES))
    monkeypatch.setitem(module.CHIP_PUBLICATION_SCHEDULES, connector.connector_id, CHIP_PUBLICATION_SCHEDULES[chip_id])
    return runtime, connector


def _rows(connector_id, run_id, sessions):
    from services.source_ingestion.connectors import SourceRecord

    return [
        SourceRecord(
            source_id=f"row-{i}", connector_id=connector_id, source_type="market", title="t",
            content_ref=f"ref-{i}", status="normalized",
            metadata={"available_time": session, "date": session, "source_ingest_run_id": run_id},
            trace_id="t", created_at=datetime(2026, 11, 28, 1, 0, 0),
        )
        for i, session in enumerate(sessions)
    ]


def _captured_latest_record(runtime, monkeypatch):
    seen: list = []
    original = runtime._connector_freshness_summary_from_snapshot

    def spy(*a, **k):
        seen.append(k.get("latest_record"))
        return original(*a, **k)

    monkeypatch.setattr(runtime, "_connector_freshness_summary_from_snapshot", spy)
    return seen


def test_chip_run_write_uses_run_winner_without_any_store_record_read(tmp_path, monkeypatch):
    """Chip/TW connectors take the latest-record input from the finished run's own rows."""
    runtime, connector = _chip_runtime(tmp_path, monkeypatch)
    run_id = runtime.store.read_connector_latest_freshness_facts(connector.connector_id)["receipts"][-1].ingest_run_id
    _no_store_record_reads(runtime, monkeypatch)
    assert runtime.record_run_observed_state(
        connector.connector_id, run_status="completed", records=_rows(connector.connector_id, run_id, ["2026-11-27"]),
        run_id=run_id,
    ) is True


def test_run_winner_matches_full_rank_beyond_200_mixed_session_rows(tmp_path, monkeypatch):
    """One 11/27 row followed by 200 11/26 rows of the same run: the existing full rank picks 11/27."""
    runtime, connector = _chip_runtime(tmp_path, monkeypatch)
    cid = connector.connector_id
    run_id = runtime.store.read_connector_latest_freshness_facts(cid)["receipts"][-1].ingest_run_id
    rows = _rows(cid, run_id, ["2026-11-27"] + ["2026-11-26"] * 200)
    seen = _captured_latest_record(runtime, monkeypatch)
    _no_store_record_reads(runtime, monkeypatch)
    assert runtime.record_run_observed_state(cid, run_status="completed", records=rows, run_id=run_id)
    active = module_active_symbols()
    full = max(rows, key=lambda r: runtime._source_record_rank_key(r, run_id, active))
    assert seen[-1].source_id == full.source_id == "row-0"


def test_run_winner_ignored_when_its_run_is_not_the_latest_completed(tmp_path, monkeypatch):
    runtime, connector = _chip_runtime(tmp_path, monkeypatch)
    cid = connector.connector_id
    runtime._run_winner_records[cid] = ("some-unaccepted-run", _rows(cid, "some-unaccepted-run", ["2026-11-27"])[0])
    seen = _captured_latest_record(runtime, monkeypatch)
    assert runtime.record_run_observed_state(cid, run_status="failed")
    # R6: the unaccepted run's cached winner is never used; with no pointer the existing latest-record
    # rule recovers the receipt-bound record (legacy instances), never the cached unaccepted row.
    assert seen[-1] is None or seen[-1].source_id != "row-0"


def test_legacy_connector_without_tenant_metadata_still_gets_run_record(tmp_path, monkeypatch):
    runtime, connector = _chip_runtime(tmp_path, monkeypatch)
    cid = connector.connector_id
    run_id = runtime.store.read_connector_latest_freshness_facts(cid)["receipts"][-1].ingest_run_id
    import services.source_ingestion.pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module, "_resolve_connector_tenant", lambda *a, **k: None)
    seen = _captured_latest_record(runtime, monkeypatch)
    assert runtime.record_run_observed_state(
        cid, run_status="completed", records=_rows(cid, run_id, ["2026-11-27"]), run_id=run_id
    )
    assert seen[-1] is not None and seen[-1].source_id == "row-0"


def module_active_symbols():
    from services.source_ingestion.runtime import _active_contract_symbols

    return _active_contract_symbols()


def test_latest_freshness_facts_match_full_snapshot_and_survive_demotion(tmp_path, monkeypatch):
    """Maintained winners equal the full-history rule, including after a receipt is replaced."""
    from dataclasses import replace

    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    from services.source_ingestion.api_models import RunScheduledRequest

    cid = connector.connector_id
    for _ in range(3):
        runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[cid]))
    store = runtime.store

    def check():
        full = store.read_connector_freshness_snapshot(cid)
        facts = store.read_connector_latest_freshness_facts(cid)
        ordered = full["receipts"]
        assert facts["receipts"][-1].ingest_run_id == ordered[-1].ingest_run_id
        assert next(r for r in reversed(facts["receipts"]) if r.status == "completed").ingest_run_id == \
            next(r for r in reversed(ordered) if r.status == "completed").ingest_run_id
        full_failed = next((r for r in reversed(ordered) if r.typed_failure is not None), None)
        fact_failed = next((r for r in reversed(facts["receipts"]) if r.typed_failure is not None), None)
        assert (fact_failed and fact_failed.ingest_run_id) == (full_failed and full_failed.ingest_run_id)
        assert len(facts["runs"]) <= 1 and len(facts["receipts"]) <= 3

    check()
    last = store.read_connector_freshness_snapshot(cid)["receipts"][-1]
    with store._lock:
        store._put_receipt_unlocked(replace(last, status="failed"))
    check()  # the winner was demoted: rebuilt from the connector's own index, not stale


def test_latest_freshness_facts_do_not_walk_history(tmp_path, monkeypatch):
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    from services.source_ingestion.api_models import RunScheduledRequest

    cid = connector.connector_id
    runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[cid]))
    store = runtime.store
    store.read_connector_latest_freshness_facts(cid)

    class Boom(dict):
        def values(self):
            raise AssertionError("bounded facts read walked stored history")

        def items(self):
            raise AssertionError("bounded facts read walked stored history")

    monkeypatch.setitem(store._conn_runs, cid, Boom(store._conn_runs[cid]))
    monkeypatch.setitem(store._conn_receipts, cid, Boom(store._conn_receipts[cid]))
    monkeypatch.setattr(store, "_runs", Boom(store._runs))
    monkeypatch.setattr(store, "_receipts", Boom(store._receipts))
    assert store.read_connector_latest_freshness_facts(cid)["receipts"]

from dataclasses import replace as _r3_replace  # noqa: F401
from services.source_ingestion.connectors.base import IngestRun
from services.source_ingestion.runtime import _ordered_run_receipts
from services.source_ingestion.scheduler import IngestReceipt, JsonlIngestScheduleStore


# R3 review regressions: failed-outcome bounded work and runtime tie-rule parity.
@pytest.mark.parametrize('history', [100, 200])
def test_watermark_failure_does_not_rebuild_entire_connector_history(tmp_path, monkeypatch, history):
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    stamp = '2026-11-20T00:00:00Z'
    for i in range(history):
        rid = f'history-{i}'
        runtime.store.upsert_run(IngestRun(ingest_run_id=rid, connector_id=connector.connector_id,
            source_type=connector.source_type, trigger_type='scheduled', trace_id='review',
            status='completed', started_at=stamp, finished_at=stamp))
        runtime.store.upsert_receipt(IngestReceipt(ingest_run_id=rid, connector_id=connector.connector_id,
            status='completed', trigger_type='scheduled', trace_id='review', started_at=stamp,
            finished_at=stamp, raw_count=1, normalized_count=1, rejected_count=0, watermark=None,
            source_timestamp=stamp, source_timestamp_status='valid'))
    calls = []
    original = runtime.store._rebuild_facts_unlocked

    def rebuild(cid):
        calls.append((len(runtime.store._conn_runs.get(cid, {})),
                      len(runtime.store._conn_receipts.get(cid, {}))))
        return original(cid)

    monkeypatch.setattr(runtime.store, '_rebuild_facts_unlocked', rebuild)
    monkeypatch.setattr(runtime.store, 'update_watermark',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('fixture watermark failure')))
    with pytest.raises(OSError, match='fixture watermark failure'):
        runtime.pipeline.run_job(
            connector=connector, trace_id='review', trigger_type='scheduled',
            fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id='review'))
    assert calls == [], f'failed-run observed write scanned connector run/receipt histories: {calls}'


def test_maintained_success_matches_existing_runtime_tie_rule(tmp_path):
    store = JsonlIngestScheduleStore(tmp_path / 'schedule.jsonl')
    stamp = '2026-12-01T00:00:00Z'
    run = IngestRun(ingest_run_id='run-backed', connector_id='cid', source_type='market',
                    trigger_type='scheduled', trace_id='review', status='completed',
                    started_at=stamp, finished_at=stamp)
    store.upsert_run(run)
    def receipt(rid, source_stamp):
        return IngestReceipt(ingest_run_id=rid, connector_id='cid', status='completed',
            trigger_type='scheduled', trace_id='review', started_at=stamp, finished_at=stamp,
            raw_count=1, normalized_count=1, rejected_count=0, watermark=None,
            source_timestamp=source_stamp, source_timestamp_status='valid')
    store.upsert_receipt(receipt('run-backed', '2026-12-01T00:00:00Z'))
    store.upsert_receipt(receipt('legacy-receipt-only', '2026-11-20T00:00:00Z'))
    full = store.read_freshness_snapshot()
    existing = _ordered_run_receipts(full['receipts'], full['runs'])[-1]
    facts = store.read_connector_latest_freshness_facts('cid')
    observed = _ordered_run_receipts(facts['receipts'], facts['runs'])[-1]
    assert observed.ingest_run_id == existing.ingest_run_id, (
        f'existing={existing.ingest_run_id}/{existing.source_timestamp}; '
        f'run-derived={observed.ingest_run_id}/{observed.source_timestamp}')


def test_failed_run_freshness_matches_full_rule_with_empty_winner_cache(tmp_path, monkeypatch):
    """R5 P1: after a restart the winner cache is empty; the persisted pointer keeps the record input."""
    from dataclasses import replace as _replace
    from datetime import datetime as _dt

    from services.source_ingestion import runtime as rt
    from services.source_ingestion.connectors import TaifexDerivativesChipAdapter
    from services.source_ingestion.connectors.base import IngestRun
    from services.source_ingestion.source_management_import import import_configured_connectors
    from services.source_ingestion.tests.test_chip_readback_published_session_freshness import freshness
    from services.source_ingestion.tests.test_runtime_latest_source_record import _make_record

    now = _dt.fromisoformat("2026-11-29T23:40:00+00:00")

    class Clock(_dt):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)
    try:
        cid = "tw-taifex-tx-daily"
        conn = _replace(TaifexDerivativesChipAdapter().connector(), connector_id=cid)
        runtime.manager.register_connector(conn)
        runtime.connector_store.upsert_config(conn, {"mode": "static_records", "records": []})
        runtime.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)
        _, receipt = freshness(cid, now, "2026-11-27")
        runtime.store.upsert_run(IngestRun(ingest_run_id="run-chip", connector_id=cid, source_type=conn.source_type, trigger_type="scheduled", trace_id="t", status="completed", started_at="2026-11-29T23:39:00Z", finished_at="2026-11-29T23:39:01Z"))
        runtime.store.upsert_receipt(_replace(receipt, started_at="2026-11-29T23:39:00Z", finished_at="2026-11-29T23:39:01Z"))
        row = _make_record("chip-friday", cid, dataset="taifex_tx_daily", run_id="run-chip", trade_date="2026-11-27", available_time="2026-11-27T16:30:00Z", created_at=now.isoformat())
        runtime.evidence_repository.add_source_record(row)
        monkeypatch.setattr(rt, "datetime", Clock)
        import_configured_connectors(management_store=runtime.source_management_store, connector_store=runtime.connector_store, schedule_config_store=runtime.schedule_config_store, runtime=runtime, exclude_test_fixtures=False)
        # The completed run's own observed write persists the record pointer.
        runtime._note_run_winner_record(cid, "run-chip", [row])
        assert runtime.record_run_observed_state(cid, run_status="completed", run_id="run-chip", records=[row])
        runtime.store.upsert_run(IngestRun(ingest_run_id="run-failed", connector_id=cid, source_type=conn.source_type, trigger_type="scheduled", trace_id="t", status="failed", started_at="2026-11-29T23:39:59Z", finished_at="2026-11-29T23:40:00Z"))
        runtime.store.upsert_receipt(_replace(receipt, ingest_run_id="run-failed", status="failed", started_at="2026-11-29T23:39:59Z", finished_at="2026-11-29T23:40:00Z", typed_failure={"category": "network", "code": "timeout"}))
        expected = runtime._connector_freshness_summary(cid)
        runtime._run_winner_records.clear()  # process restart
        assert runtime.record_run_observed_state(cid, run_status="failed")
        inst = runtime.source_management_store.get_instance_by_connector_id(cid)
        cold = runtime.source_management_store.get_latest_observed_snapshot(inst.data_source_id)
        assert cold.freshness["status"] == expected["status"]
        assert cold.freshness["stale"] == expected["stale"]
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


@pytest.mark.parametrize('previous_state', ['legacy_import', 'command_snapshot'])
def test_r6_cold_cache_failed_run_recovers_receipt_bound_record(tmp_path, monkeypatch, previous_state):
    from dataclasses import replace
    from services.source_ingestion import runtime as rt
    from services.source_ingestion.connectors import TaifexDerivativesChipAdapter
    from services.source_ingestion.connectors.base import IngestRun
    from services.source_ingestion.tests.test_chip_readback_published_session_freshness import freshness
    from services.source_ingestion.tests.test_runtime_latest_source_record import _make_record
    now = datetime.fromisoformat('2026-11-29T23:40:00+00:00')
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setenv('SOURCE_INGEST_DATA_DIR', str(tmp_path))
    runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)
    try:
        cid = 'tw-taifex-tx-daily'
        conn = replace(TaifexDerivativesChipAdapter().connector(), connector_id=cid)
        runtime.manager.register_connector(conn)
        runtime.connector_store.upsert_config(conn, {'mode': 'static_records', 'records': []})
        runtime.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)
        _, receipt = freshness(cid, now, '2026-11-27')
        runtime.store.upsert_run(IngestRun(ingest_run_id='run-chip', connector_id=cid, source_type=conn.source_type,
            trigger_type='scheduled', trace_id='t', status='completed', started_at='2026-11-29T23:39:00Z', finished_at='2026-11-29T23:39:01Z'))
        runtime.store.upsert_receipt(replace(receipt, started_at='2026-11-29T23:39:00Z', finished_at='2026-11-29T23:39:01Z'))
        row = _make_record('chip-friday', cid, dataset='taifex_tx_daily', run_id='run-chip', trade_date='2026-11-27',
                           available_time='2026-11-27T16:30:00Z', created_at=now.isoformat())
        runtime.evidence_repository.add_source_record(row)
        monkeypatch.setattr(rt, 'datetime', Clock)
        import_configured_connectors(management_store=runtime.source_management_store, connector_store=runtime.connector_store,
            schedule_config_store=runtime.schedule_config_store, runtime=runtime, exclude_test_fixtures=False)
        instance = runtime.source_management_store.get_instance_by_connector_id(cid)
        if previous_state == 'command_snapshot':
            assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip', records=[row])
            prior = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
            # Existing validate/canary handlers create fresh observed snapshots without copying usage.
            runtime.source_management_store.save_observed_snapshot(replace(prior,
                observed_revision=prior.observed_revision + 1, reasons=('source:command',), usage={}))
        runtime._run_winner_records.clear()
        runtime.store.upsert_run(IngestRun(ingest_run_id='run-failed', connector_id=cid, source_type=conn.source_type,
            trigger_type='scheduled', trace_id='t', status='failed', started_at='2026-11-29T23:39:59Z', finished_at='2026-11-29T23:40:00Z'))
        runtime.store.upsert_receipt(replace(receipt, ingest_run_id='run-failed', status='failed',
            started_at='2026-11-29T23:39:59Z', finished_at='2026-11-29T23:40:00Z', typed_failure={'category': 'network', 'code': 'timeout'}))
        assert runtime.record_run_observed_state(cid, run_status='failed')
        expected = runtime._connector_freshness_summary(cid)  # hook-before-read: no prior health read seeds the winner
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert observed.freshness['status'] == expected['status'], (observed.freshness, expected)
        assert observed.freshness['stale'] == expected['stale']
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_r6_credential_valid_flag_is_boolean_on_every_outcome():
    from dataclasses import replace
    from services.source_ingestion.source_management_commands import build_run_derived_observed_state
    from services.source_ingestion.source_management_models import CredentialState
    import types

    def run(prior_valid, completed, category=None, required=True):
        usage = {"credential": {"valid": prior_valid}}
        prior = types.SimpleNamespace(
            credential_state=CredentialState.READY if required else CredentialState.NOT_REQUIRED,
            usage=usage, definition={"definition_id": "d", "deployment_sha": "x", "state": "active"}, freshness={}, reasons=(), observed_revision=1,
            effective_lifecycle=None, validation_state=None, canary_state=None,
            dlq_unresolved_count=0, quota={}, dependent_refs=())
        from services.source_ingestion.source_management_models import EffectiveLifecycleState, ValidationState, CanaryState
        prior.effective_lifecycle = EffectiveLifecycleState.ENABLED
        prior.validation_state = ValidationState.PENDING
        prior.canary_state = CanaryState.NOT_RUN
        desired = types.SimpleNamespace(revision=1, desired_lifecycle="active")
        inst = types.SimpleNamespace(data_source_id="i", definition_id="d")
        fail = {"category": category} if category else None
        out = build_run_derived_observed_state(
            prior=prior, desired=desired, instance=inst,
            freshness={"status": "fresh", "last_typed_failure": fail},
            run_status="completed" if completed else "failed")
        return out.usage["credential"]

    assert run(None, True)["valid"] is True
    assert run(True, False, "network")["valid"] is True      # known validity preserved
    assert run(None, False, "network")["valid"] is False     # not proven, still boolean
    assert run(True, False, "auth")["valid"] is False
    assert run(None, True, required=False)["valid"] is True
    for flags in (run(None, False, "network"), run(None, True, required=False)):
        assert all(isinstance(v, bool) for v in flags.values())

from datetime import timezone
from services.source_ingestion import runtime as rt
from services.source_ingestion.connectors.base import IngestRun
from services.source_ingestion.scheduler import IngestReceipt




def test_r7_legacy_recovery_does_not_scan_all_source_records(tmp_path, monkeypatch):
    active = []
    scans = []
    original_observe = rt.SourceIngestionRuntime.record_run_observed_state
    original_sync = rt.SourceIngestionRuntime._sync_and_list_source_records

    def observe(self, *args, **kwargs):
        active.append(True)
        try:
            return original_observe(self, *args, **kwargs)
        finally:
            active.pop()

    def sync(self, *args, **kwargs):
        result = original_sync(self, *args, **kwargs)
        if active:
            scans.append(len(result))
        return result

    monkeypatch.setattr(rt.SourceIngestionRuntime, 'record_run_observed_state', observe)
    monkeypatch.setattr(rt.SourceIngestionRuntime, '_sync_and_list_source_records', sync)
    test_r6_cold_cache_failed_run_recovers_receipt_bound_record(tmp_path, monkeypatch, 'legacy_import')
    assert scans == [], f'run hook read the complete source-record population: {scans}'


def test_r7_run_hook_preserves_full_rule_receipt_tie_order(tmp_path, monkeypatch):
    runtime, connector = _hosted_runtime(tmp_path, monkeypatch)
    cid = connector.connector_id
    stamp = '2026-12-02T00:00:00Z'
    later = '2026-12-02T00:00:02Z'
    now = datetime(2026, 12, 2, 0, 0, 3, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(rt, 'datetime', Clock)
    runtime.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)
    try:
        for rid, status, run_at, receipt_at in (
            ('z-failed', 'failed', stamp, later),
            ('a-success', 'completed', stamp, later),
            ('m-latest-run', 'completed', '2026-12-02T00:00:01Z', '2026-12-02T00:00:01Z'),
        ):
            runtime.store.upsert_run(IngestRun(
                ingest_run_id=rid, connector_id=cid, source_type=connector.source_type,
                trigger_type='scheduled', trace_id='review-r7', status=status,
                started_at=stamp, finished_at=run_at,
            ))
            runtime.store.upsert_receipt(IngestReceipt(
                ingest_run_id=rid, connector_id=cid, status=status, trigger_type='scheduled',
                trace_id='review-r7', started_at=stamp, finished_at=receipt_at,
                raw_count=1, normalized_count=1, rejected_count=0, watermark=None,
                source_timestamp=stamp, source_timestamp_status='valid',
                typed_failure={'category': 'network', 'code': 'timeout'} if status == 'failed' else None,
            ))
        expected = runtime._connector_freshness_summary(cid)
        facts = runtime.store.read_connector_latest_freshness_facts(cid)
        assert facts['receipts'][-1].ingest_run_id == 'a-success'
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='a-success')
        instance = runtime.source_management_store.get_instance_by_connector_id(cid)
        actual = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert actual.freshness['status'] == expected['status'], (actual.freshness, expected)
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


# R9: receipt-bound bounded recovery (run-id filtered; no full-population listing)
from services.source_ingestion import runtime as rt  # noqa: E402
from services.source_ingestion.tests.test_runtime_latest_source_record import _make_record  # noqa: E402


def test_r9_cold_recovery_survives_501_unaccepted_failed_run_rows(tmp_path, monkeypatch):
    original = rt.SourceIngestionRuntime._recover_run_winner_bounded

    def recover(self, cid, rid):
        # A failed post-processing run may already have persisted its record batch.
        for i in range(501):
            self.evidence_repository.add_source_record(_make_record(
                f'failed-row-{i}', cid, dataset='taifex_tx_daily', run_id='run-failed',
                trade_date='2026-11-27', available_time='2026-11-27T16:30:00Z',
                created_at='2026-11-29T23:40:00Z'))
        return original(self, cid, rid)

    monkeypatch.setattr(rt.SourceIngestionRuntime, '_recover_run_winner_bounded', recover)
    test_r6_cold_cache_failed_run_recovers_receipt_bound_record(tmp_path, monkeypatch, 'legacy_import')


def test_r9_local_cold_recovery_does_not_list_whole_evidence_population(tmp_path, monkeypatch):
    original = rt.SourceIngestionRuntime._recover_run_winner_bounded
    scanned = []

    def recover(self, cid, rid):
        original_list = self.evidence_repository.list_source_records
        def list_all(*a, **kw):
            rows = original_list(*a, **kw)
            scanned.append(len(rows))
            return rows
        monkeypatch.setattr(self.evidence_repository, 'list_source_records', list_all)
        try:
            return original(self, cid, rid)
        finally:
            monkeypatch.setattr(self.evidence_repository, 'list_source_records', original_list)

    monkeypatch.setattr(rt.SourceIngestionRuntime, '_recover_run_winner_bounded', recover)
    test_r6_cold_cache_failed_run_recovers_receipt_bound_record(tmp_path, monkeypatch, 'legacy_import')
    assert scanned == [], f'run hook lists all evidence before slicing: {scanned}'


# R10: exact winner for an arbitrarily large mixed-session run; inspected rows = that run's rows only
def test_r10_cold_recovery_keeps_winner_of_large_mixed_session_run(tmp_path, monkeypatch):
    original = rt.SourceIngestionRuntime._recover_run_winner_bounded

    def recover(self, cid, rid):
        for i in range(501):
            self.evidence_repository.add_source_record(_make_record(
                f'older-accepted-{i}', cid, dataset='taifex_tx_daily', run_id=rid,
                trade_date='2026-11-26', available_time='2026-11-26T16:30:00Z',
                created_at='2026-11-29T23:39:01Z'))
        return original(self, cid, rid)

    monkeypatch.setattr(rt.SourceIngestionRuntime, '_recover_run_winner_bounded', recover)
    test_r6_cold_cache_failed_run_recovers_receipt_bound_record(tmp_path, monkeypatch, 'legacy_import')


def test_r10_cold_recovery_inspects_only_the_runs_rows(tmp_path, monkeypatch):
    original = rt.SourceIngestionRuntime._recover_run_winner_bounded
    inspected = []

    def recover(self, cid, rid):
        for i in range(1000):
            self.evidence_repository.add_source_record(_make_record(
                f'unrelated-{i}', 'unrelated-connector', dataset='taifex_tx_daily', run_id='unrelated-run',
                trade_date='2026-11-27', available_time='2026-11-27T16:30:00Z', created_at='2026-11-29T23:39:01Z'))
        orig_rank = self._source_record_rank_key

        def rank(record, *a, **kw):
            inspected.append(record.source_id)
            return orig_rank(record, *a, **kw)

        monkeypatch.setattr(self, '_source_record_rank_key', rank)
        try:
            return original(self, cid, rid)
        finally:
            monkeypatch.setattr(self, '_source_record_rank_key', orig_rank)

    monkeypatch.setattr(rt.SourceIngestionRuntime, '_recover_run_winner_bounded', recover)
    test_r6_cold_cache_failed_run_recovers_receipt_bound_record(tmp_path, monkeypatch, 'legacy_import')
    assert inspected == ['chip-friday'], inspected  # only the run's rows, not the 1000 unrelated ones


# ---- R11: lazy-Postgres keyed run recovery (needs SOURCE_INGEST_TEST_POSTGRES_DSN) ----
import os as _r11_os
import uuid as _r11_uuid

_R11_DSN = _r11_os.environ.get("SOURCE_INGEST_TEST_POSTGRES_DSN", "")
_r11_pg = pytest.mark.skipif(not _R11_DSN, reason="SOURCE_INGEST_TEST_POSTGRES_DSN not set")


def _r11_row(source_id="best", run="accepted"):
    base = _make_record(source_id, "tw-taifex-tx-daily", run_id=run, dataset="taifex_tx_daily", trade_date="2026-11-27")
    return _r3_replace(base, metadata={**base.metadata, "tenant_id": "pantheon-dev", "source_dedupe_key": source_id})


@pytest.fixture
def r11_pg():
    import psycopg
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    schema = "r11_" + _r11_uuid.uuid4().hex[:10]
    repo = PostgresSourceEvidenceRepository(_R11_DSN, table=f"{schema}.source_evidence", startup_replay=False)
    yield repo
    with psycopg.connect(_R11_DSN, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")


def _r11_runtime(repo):
    runtime = rt.SourceIngestionRuntime.__new__(rt.SourceIngestionRuntime)
    runtime.evidence_repository = repo
    runtime._source_ids_by_run = {}
    runtime._install_run_index()
    return runtime


@_r11_pg
def test_r11_pg_keyed_run_read_is_repeatable_and_ignores_lazy_dedupe_index(r11_pg):
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    r11_pg.add_source_record(_r11_row())
    cold = PostgresSourceEvidenceRepository(_R11_DSN, table=r11_pg.table.replace('"', ""), bootstrap=False, startup_replay=False)
    runtime = _r11_runtime(cold)

    def read():
        return [r.source_id for r in runtime._read_run_source_records(
            cold, "pantheon-dev", connector_id="tw-taifex-tx-daily", run_id="accepted")]

    assert read() == ["best"] and read() == ["best"]
    # a lazy dedupe hit returns the persisted owner without making it resident; the read must still find it
    dup = _r3_replace(_r11_row(), source_id="dup", metadata={**_r11_row().metadata, "source_ingest_run_id": "failed"})
    cold.add_source_record(dup)
    assert not cold._source_records_by_tenant
    assert read() == ["best"]


@_r11_pg
def test_r11_pg_run_read_is_index_bounded_by_unrelated_history(r11_pg):
    import psycopg
    from services.source_ingestion.pg_store import _SOURCE_CONNECTOR_EXPR, _SOURCE_RUN_ID_EXPR

    r11_pg.add_source_record(_r11_row())
    query = (
        f"SELECT append_id, payload FROM {r11_pg.table} WHERE record_type = 'source_record' AND evidence_tenant_id = %s "
        f"AND {_SOURCE_CONNECTOR_EXPR} = %s AND {_SOURCE_RUN_ID_EXPR} = %s ORDER BY append_id DESC LIMIT %s"
    )
    removed = []
    with psycopg.connect(_R11_DSN, autocommit=True) as conn:
        for count in (1000, 10000):
            conn.execute(f"DELETE FROM {r11_pg.table} WHERE record_id LIKE 'unrelated-%'")
            conn.execute(
                f"INSERT INTO {r11_pg.table} (record_id, record_type, payload) SELECT 'unrelated-'||g, 'source_record', "
                "jsonb_build_object('connector_id', 'tw-taifex-tx-daily', 'metadata', "
                "jsonb_build_object('tenant_id', 'pantheon-dev', 'source_ingest_run_id', 'other-'||g)) "
                "FROM generate_series(1, %s) g", (count,))
            conn.execute(f"ANALYZE {r11_pg.table}")
            plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + query,
                                ("pantheon-dev", "tw-taifex-tx-daily", "accepted", 500)).fetchone()[0][0]["Plan"]

            def walk(p):
                return p.get("Rows Removed by Filter", 0) + sum(walk(c) for c in p.get("Plans", []))
            removed.append(walk(plan))
    assert max(removed) <= 500, removed
