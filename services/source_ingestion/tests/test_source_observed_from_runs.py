"""SRC-OBSERVED-STATE-FROM-RUNS-R2: completed ingest runs update the instance's observed state."""
from __future__ import annotations

import contextlib
from datetime import datetime
from pathlib import Path

import pytest

from services.source_ingestion.chip_publication_schedule import CHIP_PUBLICATION_SCHEDULES
from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2  # noqa: F401
from services.source_ingestion.source_management_commands import (
    COLLECTOR_OFFERING_REASON,
    RUN_DERIVED_REASON,
    build_run_derived_observed_state,
    build_unoffered_collector_observed_state,
    record_run_observed_state,
    record_unoffered_collector_observed_state,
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
    monkeypatch.setattr(runtime, "_scan_latest_source_records", boom)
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
def test_r6_cold_cache_failed_run_without_pointer_reads_pending(tmp_path, monkeypatch, previous_state):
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
        # R2 no-startup-index: no evidence-table recovery any more. A legacy/hidden pointer reads the named
        # pending reason (the failed outcome itself stays degraded) until the next completed run writes it.
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        if previous_state == 'legacy_import':
            assert 'pending_next_completed_run' in observed.reasons, observed.reasons
            assert observed.health_state.value == 'degraded'
        else:
            # A command snapshot only hides the pointer from the newest snapshot; the bounded keyed
            # snapshot read still finds it, so the record is re-read by key (one lookup) and ranked.
            expected = runtime._connector_freshness_summary(cid)
            assert 'pending_next_completed_run' not in observed.reasons
            assert observed.freshness['status'] == expected['status']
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
    original_latest = rt.SourceIngestionRuntime._latest_source_record_by_connector

    def observe(self, *args, **kwargs):
        active.append(True)
        try:
            return original_observe(self, *args, **kwargs)
        finally:
            active.pop()

    def latest(self, *args, **kwargs):
        result = original_latest(self, *args, **kwargs)
        if active:
            scans.append(self._latest_record_scan_count)
        return result

    monkeypatch.setattr(rt.SourceIngestionRuntime, 'record_run_observed_state', observe)
    monkeypatch.setattr(rt.SourceIngestionRuntime, '_latest_source_record_by_connector', latest)
    test_r6_cold_cache_failed_run_without_pointer_reads_pending(tmp_path, monkeypatch, 'legacy_import')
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


# R2 no-startup-index: legacy connector (no winner, no pointer) reads nothing and reports pending.
from services.source_ingestion import runtime as rt  # noqa: E402
from services.source_ingestion.tests.test_runtime_latest_source_record import _make_record  # noqa: E402


def _arm_zero_evidence_reads(runtime, monkeypatch):
    """Count every evidence-repository read the run hook could make (any store type)."""
    reads: list[str] = []
    repo = runtime.evidence_repository
    for name in ("get_source_record", "list_source_records", "read_source_records_page", "_get_connection",
                 "list_source_records_page", "iter_source_records"):
        if hasattr(repo, name):
            original = getattr(repo, name)

            def spy(*a, _n=name, _o=original, **k):
                reads.append(_n)
                return _o(*a, **k)

            monkeypatch.setattr(repo, name, spy)
    return reads


def _legacy_chip_runtime(tmp_path, monkeypatch, previous_state):
    """Chip connector with a completed receipt/run + stored rows, imported legacy (no pointer)."""
    from dataclasses import replace
    from services.source_ingestion.connectors import TaifexDerivativesChipAdapter
    from services.source_ingestion.tests.test_chip_readback_published_session_freshness import freshness

    now = datetime.fromisoformat('2026-11-29T23:40:00+00:00')
    monkeypatch.setenv('SOURCE_INGEST_DATA_DIR', str(tmp_path))
    runtime = rt.SourceIngestionRuntime(data_dir=tmp_path)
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

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(rt, 'datetime', Clock)
    import_configured_connectors(management_store=runtime.source_management_store, connector_store=runtime.connector_store,
        schedule_config_store=runtime.schedule_config_store, runtime=runtime, exclude_test_fixtures=False)
    instance = runtime.source_management_store.get_instance_by_connector_id(cid)
    if previous_state == 'command_snapshot':
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip', records=[row])
        prior = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        runtime.source_management_store.save_observed_snapshot(replace(prior,
            observed_revision=prior.observed_revision + 1, reasons=('source:command',), usage={}))
    runtime._run_winner_records.clear()  # process restart
    return runtime, cid, instance, row


def test_legacy_connector_without_pointer_reads_pending_with_zero_evidence_reads(tmp_path, monkeypatch):
    runtime, cid, instance, row = _legacy_chip_runtime(tmp_path, monkeypatch, 'legacy_import')
    try:
        reads = _arm_zero_evidence_reads(runtime, monkeypatch)
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip')
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert reads == [], f'legacy path read the evidence table: {reads}'
        assert 'pending_next_completed_run' in observed.reasons
        assert observed.health_state.value == 'unknown'
        assert 'freshness_input' not in (observed.usage or {})
        # Failed run keeps its real outcome and still reads nothing.
        assert runtime.record_run_observed_state(cid, run_status='failed')
        failed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert reads == []
        assert failed.health_state.value == 'degraded'
        assert any(r.startswith('run_failed:') for r in failed.reasons)
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_pending_legacy_connector_turns_run_derived_on_its_next_completed_run(tmp_path, monkeypatch):
    runtime, cid, instance, row = _legacy_chip_runtime(tmp_path, monkeypatch, 'legacy_import')
    try:
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip')
        pending = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert 'pending_next_completed_run' in pending.reasons
        reads = _arm_zero_evidence_reads(runtime, monkeypatch)
        # Next completed run: its own rows (passed in, not read) write the pointer.
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip', records=[row])
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert reads == []
        assert 'pending_next_completed_run' not in observed.reasons
        assert observed.health_state.value == 'healthy'
        assert observed.usage['freshness_input'] == {'run_id': 'run-chip', 'source_id': 'chip-friday'}
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_pending_read_cost_does_not_grow_with_stored_history_in_postgres_shaped_store(tmp_path, monkeypatch):
    """Postgres owner: any connection use on the legacy path is a failure, however many rows are stored."""
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository

    runtime, cid, instance, row = _legacy_chip_runtime(tmp_path, monkeypatch, 'legacy_import')
    try:
        for i in range(2000):
            runtime.evidence_repository.add_source_record(_make_record(
                f'history-{i}', cid, dataset='taifex_tx_daily', run_id=f'old-{i}', trade_date='2026-11-20',
                available_time='2026-11-20T16:30:00Z', created_at='2026-11-20T23:00:00Z'))
        pg = PostgresSourceEvidenceRepository.__new__(PostgresSourceEvidenceRepository)
        calls: list[str] = []

        def boom(*a, **k):
            calls.append('connection')
            raise AssertionError('evidence table touched on the legacy observed-state path')

        monkeypatch.setattr(PostgresSourceEvidenceRepository, '_get_connection', boom)
        for name in ('get_source_record', 'list_source_records'):
            monkeypatch.setattr(PostgresSourceEvidenceRepository, name, lambda *a, _n=name, **k: calls.append(_n), raising=False)
        runtime.evidence_repository = pg
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip')
        assert calls == []
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert 'pending_next_completed_run' in observed.reasons
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_no_run_index_or_recovery_helpers_remain():
    for name in ('_recover_run_winner_bounded', '_read_run_source_records', '_install_run_index', '_index_source_run'):
        assert not hasattr(rt.SourceIngestionRuntime, name), name


def test_pg_store_declares_no_run_index():
    from services.source_ingestion import pg_store

    assert not hasattr(pg_store, '_SOURCE_RUN_ID_EXPR')
    assert 'source_evidence_source_run_idx' not in {n for n, _ in pg_store._CONCURRENT_LOOKUP_INDEX_SPECS}


@pytest.mark.parametrize('cache', ['warm', 'cold_pointer'])
@pytest.mark.parametrize('store_shape', ['file', 'pg_keyed_only'])
def test_zero_record_completed_run_stays_run_derived(tmp_path, monkeypatch, cache, store_shape):
    """A completed run that delivered no rows carries the previous winner/pointer forward (no pending, no scan)."""
    from dataclasses import replace

    runtime, cid, instance, row = _legacy_chip_runtime(tmp_path, monkeypatch, 'legacy_import')
    try:
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip', records=[row])
        first = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert first.usage['freshness_input'] == {'run_id': 'run-chip', 'source_id': 'chip-friday'}
        # A second completed run: same session still served, nothing new delivered.
        old_run = runtime.store.read_connector_latest_freshness_facts(cid)['runs'][-1]
        old_receipt = runtime.store.read_connector_latest_freshness_facts(cid)['receipts'][-1]
        runtime.store.upsert_run(replace(old_run, ingest_run_id='run-chip-2', started_at='2026-11-29T23:41:00Z',
                                         finished_at='2026-11-29T23:41:01Z'))
        runtime.store.upsert_receipt(replace(old_receipt, ingest_run_id='run-chip-2', started_at='2026-11-29T23:41:00Z',
                                             finished_at='2026-11-29T23:41:01Z'))
        if cache == 'cold_pointer':
            runtime._run_winner_records.clear()
        reads = _arm_zero_evidence_reads(runtime, monkeypatch)
        if store_shape == 'pg_keyed_only':
            repo = runtime.evidence_repository
            for name in ('list_source_records', 'read_source_records_page', 'list_source_records_page', 'iter_source_records'):
                monkeypatch.setattr(repo, name, lambda *a, _n=name, **k: (_ for _ in ()).throw(AssertionError(_n)), raising=False)
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id='run-chip-2', records=[])
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert 'pending_next_completed_run' not in observed.reasons
        assert observed.health_state.value != 'unknown'
        assert observed.usage['freshness_input'] == {'run_id': 'run-chip-2', 'source_id': 'chip-friday'}
        assert set(reads) <= {'get_source_record'}, reads  # keyed lookup only, never a scan
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


from dataclasses import replace as _dc_replace
from services.source_ingestion.connectors import SourceRecordStatus as _SRS
from services.source_ingestion.tests.test_runtime_latest_source_record import _make_record as _mk_rec


def test_mixed_accepted_rejected_batch_ranks_only_accepted_rows(tmp_path, monkeypatch):
    runtime, cid, instance, _ = _legacy_chip_runtime(tmp_path, monkeypatch, 'legacy_import')
    try:
        facts = runtime.store.read_connector_latest_freshness_facts(cid)
        run_id = 'mixed-completed'
        runtime.store.upsert_run(_dc_replace(facts['runs'][-1], ingest_run_id=run_id,
            started_at='2026-11-29T23:39:30Z', finished_at='2026-11-29T23:39:31Z',
            raw_count=2, normalized_count=1, rejected_count=1))
        runtime.store.upsert_receipt(_dc_replace(facts['receipts'][-1], ingest_run_id=run_id,
            started_at='2026-11-29T23:39:30Z', finished_at='2026-11-29T23:39:31Z',
            raw_count=2, normalized_count=1, rejected_count=1))
        accepted = _mk_rec('accepted-thursday', cid, dataset='taifex_tx_daily',
            run_id=run_id, trade_date='2026-11-26', available_time='2026-11-26T16:30:00Z')
        rejected = _dc_replace(_mk_rec('rejected-friday', cid, dataset='taifex_tx_daily',
            run_id=run_id, trade_date='2026-11-27', available_time='2026-11-27T16:30:00Z'),
            status=_SRS.REJECTED)
        # persist_source_evidence_refs persists only the accepted record from this completed batch.
        runtime.evidence_repository.add_source_record(accepted)
        assert runtime.record_run_observed_state(cid, run_status='completed', run_id=run_id,
            records=[accepted, rejected])
        observed = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        full = runtime._connector_freshness_summary(cid)
        assert observed.usage['freshness_input']['source_id'] == 'accepted-thursday'
        # Cold read: no in-process winner, the persisted pointer must name the accepted row.
        runtime._run_winner_records.clear()
        assert runtime._persisted_run_winner(cid, run_id).source_id == 'accepted-thursday'
        assert observed.freshness['status'] == full['status'], {
            'observed': observed.freshness, 'health': observed.health_state.value,
            'pointer': observed.usage.get('freshness_input'), 'full': full}
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


_ARXIV_HOSTED_PAUSED_REASON = (
    "auto_paused_after_2_consecutive_blocks:http_403:"
    "https://export.arxiv.org/api/query?search_query=%28cat%3Aq-fin.%2A+OR+cat%3Astat.ML%29"
    "+AND+%28all%3A%22quantitative+finance%22+OR+all%3A%22machine+learning%22%29&max_results=10;"
    "http_403:https://export.arxiv.org/api/query?search_query=%28cat%3Aq-fin.%2A+OR+cat%3Astat.ML%29"
    "+AND+%28all%3A%22quantitative+finance%22+OR+all%3A%22machine+learning%22%29&max_results=10"
)


def _setup_paused_arxiv_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_doc: dict):
    """Build a real runtime with collector-paper-arxiv at legacy rev 1 and realistic receipts."""
    import json as _json
    from services.source_ingestion import runtime as _rt
    from services.source_ingestion.connectors import collector_bundle as _cb
    from services.source_ingestion.connectors import (
        IngestRun,
        IngestRunStatus,
    )
    from services.source_ingestion.scheduler import IngestReceipt

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_INGEST_EVIDENCE_BACKEND", "jsonl")
    monkeypatch.setenv("SOURCE_MANAGEMENT_STORE_BACKEND", "jsonl")
    monkeypatch.setenv("SOURCE_INGEST_STORAGE_BACKEND", "jsonl")
    monkeypatch.delenv("PANTHEON_COLLECTOR_BUNDLE_TOKEN", raising=False)
    monkeypatch.setenv("PANTHEON_COLLECTOR_HOST", "collector.example.test")

    status_reads: list[str] = []

    def _fake_read(self, relative_path: str, *, max_bytes: int = 0) -> bytes:
        status_reads.append(relative_path)
        if relative_path != "status.json":
            raise AssertionError(f"provider/bundle read must not happen while paused: {relative_path}")
        return _json.dumps(status_doc).encode("utf-8")

    monkeypatch.setattr(_cb.HttpBundleTransport, "read", _fake_read)

    runtime = _rt.SourceIngestionRuntime(data_dir=tmp_path)
    cid = "collector-paper-arxiv"
    from services.source_ingestion.api_models import PersonaSourceProvisioningRequest

    personas = [{
        "persona_id": "persona-source-ingest-public-market",
        "required_data_sources": [{
            "market": "GLOBAL",
            "dataset": "strategy_seed_metadata",
            "cadence": "daily",
            "source_class": "live_pull",
            "connector_candidates": [cid],
            "policy_gates": [
                "require_connector_approved",
                "require_schedule_active",
                "require_source_health_ok",
                "no_live_capital",
            ],
        }],
    }]
    sha = runtime._desired_state_digest(personas)
    init_resp = runtime._persona_source_provisioning_payload(
        PersonaSourceProvisioningRequest(
            personas=personas,
            authoritative_snapshot=True,
            desired_state_sha256=sha,
            source_authority="test://desired",
            dry_run=False,
        )
    )
    assert init_resp["summary"]["conflicts"] == 0 and init_resp["summary"]["unsupported"] == 0, init_resp
    status_reads.clear()

    # Seed realistic Root 47182018543 history: prior completed receipt Nov 15, latest failed intake Nov 29.
    runtime.store.upsert_run(IngestRun(
        ingest_run_id="ingest-prev-ok",
        connector_id=cid,
        source_type="paper",
        trace_id="trace-prev-ok",
        trigger_type="scheduled",
        status=IngestRunStatus.COMPLETED,
        started_at="2026-11-15T06:25:00Z",
        finished_at="2026-11-15T06:25:06Z",
        raw_count=4,
        normalized_count=4,
        rejected_count=0,
    ))
    runtime.store.upsert_receipt(IngestReceipt(
        ingest_run_id="ingest-prev-ok",
        connector_id=cid,
        trace_id="trace-prev-ok",
        trigger_type="scheduled",
        status="completed",
        started_at="2026-11-15T06:25:00Z",
        finished_at="2026-11-15T06:25:06Z",
        watermark="2026-11-15T06:25:06Z#run-prev-ok",
        raw_count=4,
        normalized_count=4,
        rejected_count=0,
        source_timestamp="2026-11-11T18:16:51Z",
        source_timestamp_status="valid",
    ))
    runtime.store.upsert_run(IngestRun(
        ingest_run_id="ingest-31a6bef1febc",
        connector_id=cid,
        source_type="paper",
        trace_id="trace-nov29-fail",
        trigger_type="scheduled",
        status=IngestRunStatus.FAILED,
        started_at="2026-11-29T16:05:25Z",
        finished_at="2026-11-29T16:05:30Z",
        raw_count=0,
        normalized_count=0,
        rejected_count=0,
    ))
    runtime.store.upsert_receipt(IngestReceipt(
        ingest_run_id="ingest-31a6bef1febc",
        connector_id=cid,
        trace_id="trace-nov29-fail",
        trigger_type="scheduled",
        status="failed",
        started_at="2026-11-29T16:05:25Z",
        finished_at="2026-11-29T16:05:30Z",
        watermark=None,
        raw_count=0,
        normalized_count=0,
        rejected_count=0,
        source_timestamp=None,
        source_timestamp_status="missing",
    ))

    import_configured_connectors(
        management_store=runtime.source_management_store,
        connector_store=runtime.connector_store,
        schedule_config_store=runtime.schedule_config_store,
        runtime=runtime,
        exclude_test_fixtures=False,
    )
    instance = runtime.source_management_store.get_instance_by_connector_id(cid)
    assert instance is not None
    # Pin legacy rev 1 to match hosted Root 47182018543 state before reconcile.
    legacy = SourceObservedState(
        source_instance_id=instance.data_source_id,
        desired_revision=1,
        observed_revision=1,
        reconciliation_status=ReconciliationStatus.DRIFTED,
        effective_lifecycle=EffectiveLifecycleState.ENABLED,
        definition={"definition_id": "srcdef-collector-paper-arxiv", "deployment_sha": "sha", "state": "supported"},
        credential_state=CredentialState.CREDENTIAL_UNAVAILABLE,
        validation_state=ValidationState.PASSED,
        canary_state=CanaryState.PASSED,
        health_state=HealthState.DEGRADED,
        freshness={"last_success_at": "2026-11-15T06:25:06Z", "sla_seconds": 86400},
        last_run={"ingest_run_id": "ingest-8a5699591822", "completed_at": "2026-11-19T06:24:27Z", "row_count": 0},
        reasons=("source:legacy_projection", "legacy_error:source_evidence_rejected"),
        observed_at="2026-11-20T08:14:54Z",
    )
    runtime.source_management_store.save_observed_snapshot(legacy)
    return runtime, cid, instance, status_reads


def test_paused_collector_reconcile_updates_legacy_observed_state_faithfully_and_idempotently(tmp_path, monkeypatch):
    """Faithful Root 47182018543 regression: genuine Collector pause updates observed state once via reconcile."""
    from services.control_plane.bff.console_gap.datasources import (
        _project_source_health,
        _project_v2_source_summary_item,
    )
    from services.source_ingestion.api_models import PersonaSourceProvisioningRequest
    from services.source_ingestion.controller_worker import select_collector_pull_connectors
    from services.source_ingestion.source_management_models import DesiredLifecycleState

    status_doc = {
        "sources": {
            "collector-paper-arxiv": {
                "offered": True,
                "status": "paused",
                "reason": None,
                "last_run_at": "2026-12-02T12:19:22Z",
                "last_run_id": "run-20261202T121922Z",
                "paused_reason": _ARXIV_HOSTED_PAUSED_REASON,
            }
        }
    }
    runtime, cid, instance, status_reads = _setup_paused_arxiv_runtime(tmp_path, monkeypatch, status_doc)
    try:
        store = runtime.source_management_store
        receipt_count_before = len(runtime.store.list_receipts())
        save_calls: list[int] = []
        orig_save = store.save_run_observed_snapshot

        def _counting_save(obs):
            save_calls.append(obs.observed_revision)
            return orig_save(obs)

        monkeypatch.setattr(store, "save_run_observed_snapshot", _counting_save)
        monkeypatch.setattr(store, "list_instances", lambda *a, **k: (_ for _ in ()).throw(AssertionError("list_instances forbidden")))
        monkeypatch.setattr(store, "reload", lambda *a, **k: (_ for _ in ()).throw(AssertionError("reload forbidden")))
        secret_tok = "collector-secret-tok-dec04-never-persist"
        monkeypatch.setenv("PANTHEON_COLLECTOR_BUNDLE_TOKEN", secret_tok)

        # 1. Read-only controller readback must not mutate source_management_store.
        readback = runtime._controller_readback_payload()
        assert save_calls == []
        assert store.get_latest_observed_snapshot(instance.data_source_id).observed_revision == 1
        assert any(
            c["connector_id"] == cid and c.get("collector_offering", {}).get("offered") is False
            for c in readback["connectors"]
        )

        personas = [{
            "persona_id": "persona-source-ingest-public-market",
            "required_data_sources": [{
                "market": "GLOBAL",
                "dataset": "strategy_seed_metadata",
                "cadence": "daily",
                "source_class": "live_pull",
                "connector_candidates": [cid],
                "policy_gates": [
                    "require_connector_approved",
                    "require_schedule_active",
                    "require_source_health_ok",
                    "no_live_capital",
                ],
            }],
        }]
        sha = runtime._desired_state_digest(personas)

        # 2. Dry-run reconcile must perform zero writes.
        dry_req = PersonaSourceProvisioningRequest(
            personas=personas,
            authoritative_snapshot=True,
            desired_state_sha256=sha,
            source_authority="test://desired",
            dry_run=True,
        )
        runtime._persona_source_provisioning_payload(dry_req)
        assert save_calls == []
        assert store.get_latest_observed_snapshot(instance.data_source_id).observed_revision == 1

        # 3. Live reconcile updates legacy rev 1 -> rev 2 with genuine pause truth (1 bounded write).
        live_req = PersonaSourceProvisioningRequest(
            personas=personas,
            authoritative_snapshot=True,
            desired_state_sha256=sha,
            source_authority="test://desired",
            dry_run=False,
        )
        reconcile_resp = runtime._persona_source_provisioning_payload(live_req)
        assert reconcile_resp["summary"]["conflicts"] == 0, reconcile_resp
        assert reconcile_resp["summary"]["unsupported"] == 0, reconcile_resp
        assert save_calls == [2], (reconcile_resp["summary"], reconcile_resp["post_readback"]["connectors"])
        assert set(status_reads) == {"status.json"}  # no bundle/provider fetch
        assert len(runtime.store.list_receipts()) == receipt_count_before  # no manufactured receipt

        obs = store.get_latest_observed_snapshot(instance.data_source_id)
        desired = store.get_desired_state(instance.data_source_id)
        assert obs is not None and desired is not None
        assert obs.observed_revision == 2
        assert len(store.list_observed_snapshots(instance.data_source_id)) == 2
        assert obs.health_state == HealthState.DEGRADED
        assert obs.reconciliation_status == ReconciliationStatus.DRIFTED
        assert obs.effective_lifecycle == EffectiveLifecycleState.ENABLED
        assert desired.desired_lifecycle == DesiredLifecycleState.ENABLED
        assert desired.revision == 1
        assert "source:legacy_projection" not in obs.reasons
        assert COLLECTOR_OFFERING_REASON in obs.reasons
        assert "freshness:stale" in obs.reasons
        expected_bounded = _ARXIV_HOSTED_PAUSED_REASON[:200]
        expected_primary = f"collector_source_paused:{expected_bounded}"
        assert obs.reasons[0] == expected_primary
        assert obs.freshness["last_success_at"] == "2026-11-15T06:25:06Z"
        assert obs.freshness["source_timestamp"] == "2026-11-11T18:16:51Z"
        assert obs.freshness["status"] == "stale"
        assert obs.freshness["stale"] is True
        assert obs.last_run["ingest_run_id"] == "ingest-31a6bef1febc"
        assert obs.last_run["status"] == "failed"
        assert obs.last_run["completed_at"] == "2026-11-29T16:05:30Z"
        assert obs.last_run["collector_offered"] is False
        assert obs.last_run["collector_status"] == "paused"
        assert obs.last_run["paused_reason"] == expected_bounded
        # Credential boundary preserved: no unearned READY/valid, booleans only.
        assert obs.credential_state == CredentialState.CREDENTIAL_UNAVAILABLE
        assert obs.usage["credential"] == {"required": True, "present": False, "valid": False}

        # 4. Normal ingest gate still excludes the paused connector.
        post_actual = dict(reconcile_resp["post_readback"])
        post_actual["connectors"] = [
            {
                **c,
                "fetch_binding": {"mode": "provider_owned_adapter", "adapter": "collector_bundle"},
            }
            for c in post_actual["connectors"]
        ]
        assert select_collector_pull_connectors(post_actual, reconcile_resp) == []

        # 5. Merged BFF #8400 projector renders paused=True + single reason while preserving desired enabled.
        projected_health = _project_source_health(desired.to_dict(), obs.to_dict())
        projected_summary = _project_v2_source_summary_item(
            instance.to_dict(), obs.to_dict(), desired=desired.to_dict()
        )
        assert projected_health["health_state"] == "degraded"
        assert projected_health["desired_lifecycle"] == "enabled"
        assert projected_health["effective_lifecycle"] == "enabled"
        assert projected_health["paused"] is True
        assert projected_health["pause_reasons"] == [expected_primary]
        assert projected_summary["status"] == "degraded"
        assert projected_summary["freshness"] == "stale"
        assert projected_summary["reason"] == expected_primary

        # 6. Subsequent reconcile ticks while still paused perform ZERO writes (even as wall-clock age grows).
        obs_path = tmp_path / "source_observed_snapshots.jsonl"
        obs_raw = obs_path.read_text(encoding="utf-8")
        assert secret_tok not in obs_raw
        lines_before = len(obs_raw.splitlines())
        for _ in range(5):
            runtime._persona_source_provisioning_payload(live_req)
        assert save_calls == [2]  # still only the 1 initial write
        assert len(obs_path.read_text(encoding="utf-8").splitlines()) == lines_before
        assert store.get_latest_observed_snapshot(instance.data_source_id).observed_revision == 2

        # 7. Recovery: when Collector unpauses and a real run completes, rev 2 is reused in place and pause clears.
        status_doc["sources"][cid].update(status="complete", paused_reason=None)
        from services.source_ingestion.connectors import IngestRun, IngestRunStatus
        from services.source_ingestion.scheduler import IngestReceipt

        runtime.store.upsert_run(IngestRun(
            ingest_run_id="ingest-recovered-1",
            connector_id=cid,
            source_type="paper",
            trace_id="trace-rec-1",
            trigger_type="scheduled",
            status=IngestRunStatus.COMPLETED,
            started_at="2026-12-04T02:00:00Z",
            finished_at="2026-12-04T02:00:05Z",
            raw_count=3,
            normalized_count=3,
            rejected_count=0,
        ))
        runtime.store.upsert_receipt(IngestReceipt(
            ingest_run_id="ingest-recovered-1",
            connector_id=cid,
            trace_id="trace-rec-1",
            trigger_type="scheduled",
            status="completed",
            started_at="2026-12-04T02:00:00Z",
            finished_at="2026-12-04T02:00:05Z",
            watermark="2026-12-04T02:00:05Z#run-rec-1",
            raw_count=3,
            normalized_count=3,
            rejected_count=0,
            source_timestamp="2026-12-04T01:55:00Z",
            source_timestamp_status="valid",
        ))
        assert runtime.record_run_observed_state(cid, run_status="completed", run_id="ingest-recovered-1")
        recovered = store.get_latest_observed_snapshot(instance.data_source_id)
        assert recovered.observed_revision == 2  # reused in place, no rev 3
        assert len(store.list_observed_snapshots(instance.data_source_id)) == 2
        assert RUN_DERIVED_REASON in recovered.reasons
        assert not any("collector_source_paused" in r for r in recovered.reasons)
        assert "paused_reason" not in recovered.last_run
        assert recovered.last_run["ingest_run_id"] == "ingest-recovered-1"
        rec_health = _project_source_health(desired.to_dict(), recovered.to_dict())
        assert rec_health["paused"] is False
        assert rec_health["pause_reasons"] is None
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_paused_collector_skipped_by_scheduler_updates_observed_state_once_without_fake_run(tmp_path, monkeypatch):
    """Direct run_scheduled_connectors skip also reconciles observed state once without minting receipts."""
    from services.source_ingestion.api_models import RunScheduledRequest

    status_doc = {
        "sources": {
            "collector-paper-arxiv": {
                "offered": True,
                "status": "paused",
                "paused_reason": "auto_paused_after_2_consecutive_blocks:http_403",
            }
        }
    }
    runtime, cid, instance, status_reads = _setup_paused_arxiv_runtime(tmp_path, monkeypatch, status_doc)
    try:
        store = runtime.source_management_store
        receipts_before = len(runtime.store.list_receipts())
        saves: list[int] = []
        orig_save = store.save_run_observed_snapshot
        monkeypatch.setattr(store, "save_run_observed_snapshot", lambda o: (saves.append(o.observed_revision), orig_save(o))[1])

        out1 = runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[cid]))
        assert out1["skipped"] == [cid]
        assert out1["ran"] == [] and out1["failed"] == []
        assert len(runtime.store.list_receipts()) == receipts_before
        assert set(status_reads) == {"status.json"}
        assert saves == [2]

        obs = store.get_latest_observed_snapshot(instance.data_source_id)
        assert obs.observed_revision == 2
        assert obs.health_state == HealthState.DEGRADED
        assert "collector_source_paused:auto_paused_after_2_consecutive_blocks:http_403" in obs.reasons
        assert obs.freshness["last_success_at"] == "2026-11-15T06:25:06Z"

        # Second scheduled skip while still paused: zero additional writes.
        out2 = runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(exclusive_connector_ids=[cid]))
        assert out2["skipped"] == [cid]
        assert saves == [2]
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_already_run_derived_collector_paused_later_rewrites_same_revision_in_place(tmp_path):
    """A connector already at run-derived rev 2 rewrites rev 2 in place when Collector pauses it."""
    store = _jsonl_store(tmp_path, cap=5)
    from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2
    from services.source_ingestion.source_management_models import (
        CommandType,
        DesiredLifecycleState,
        ReceiptStatus,
        SourceDesiredState,
        SourceManagementReceipt,
    )

    inst = DataSourceEntryV2(
        data_source_id="src-arxiv",
        connector_id="collector-paper-arxiv",
        definition_id="srcdef-collector-paper-arxiv",
        provider="arXiv",
        source_class="news",
        datasets=({"dataset_id": "strategy_seed_metadata", "dataset_class": "news"},),
        markets=("GLOBAL",),
        license_scope="collector_public_web",
        allowed_use=("research_data",),
        retention_policy_ref="ret-default",
        deletion_policy_ref="del-default",
        lifecycle_state="enabled",
        entitlement_tags=("public",),
        revision=1,
    )
    desired = SourceDesiredState(
        source_instance_id="src-arxiv",
        revision=1,
        desired_lifecycle=DesiredLifecycleState.ENABLED,
        definition_id="srcdef-collector-paper-arxiv",
        definition_deployment_sha="sha",
        connector_config={"public": {}},
        schedule={"enabled": True, "cadence": "daily", "interval_seconds": 86400},
        limits={"max_records": 500, "max_bytes": 1000000, "timeout_seconds": 30},
        allowed_hosts=("collector.example.test",),
    )
    rcp = SourceManagementReceipt(
        receipt_id="rcp-1",
        command_id="cmd-1",
        idempotency_key_hash="hash-1",
        source_instance_id="src-arxiv",
        command_type=CommandType.CREATE,
        status=ReceiptStatus.SUCCEEDED,
        before_revision=0,
        after_revision=1,
        effect_refs=(),
        readback={},
        actor_id="test",
        service_deployment_sha="sha",
    )
    store.create_instance(inst, desired, rcp)
    store.save_observed_snapshot(_prior("src-arxiv", revision=1, cred=CredentialState.READY))
    run_obs = build_run_derived_observed_state(
        prior=store.get_latest_observed_snapshot("src-arxiv"),
        desired=desired,
        instance=inst,
        freshness={"status": "fresh", "last_success_at": "2026-12-01T00:00:00Z"},
        run_status="completed",
    )
    store.save_run_observed_snapshot(run_obs)
    assert run_obs.observed_revision == 2

    paused = record_unoffered_collector_observed_state(
        store,
        connector_id="collector-paper-arxiv",
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        freshness={"status": "stale", "stale": True, "last_success_at": "2026-12-01T00:00:00Z"},
    )
    assert paused is not None
    assert paused.observed_revision == 2  # rewritten in place, never rev 3
    assert len(store.list_observed_snapshots("src-arxiv")) == 2
    assert paused.reasons[0] == "collector_source_paused:http_403"
    assert paused.freshness["last_success_at"] == "2026-12-01T00:00:00Z"
    assert paused.usage["credential"] == {"required": True, "present": True, "valid": True}
    # Second call with different age_seconds only is a no-op.
    assert record_unoffered_collector_observed_state(
        store,
        connector_id="collector-paper-arxiv",
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        freshness={"status": "stale", "stale": True, "last_success_at": "2026-12-01T00:00:00Z", "age_seconds": 999999},
    ) is None


def test_unoffered_collector_variants_lifecycle_guards_and_postgres_bound(tmp_path, monkeypatch):
    """Non-paused unoffered states, disabled/retired guards, release-undefined skips, and Postgres SQL bound."""
    from services.control_plane.bff.console_gap.datasources import (
        _project_source_health,
        _project_v2_source_summary_item,
    )
    from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2
    from services.source_ingestion.source_management_models import (
        CommandType,
        DesiredLifecycleState,
        ReceiptStatus,
        SourceDesiredState,
        SourceManagementReceipt,
    )

    # 1. partial and not_installed do not falsely claim paused=True in BFF projector.
    partial_obs = build_unoffered_collector_observed_state(
        prior=_prior("src-x", revision=1),
        desired=_Desired(),
        instance=_Inst(),
        freshness={"status": "stale", "stale": True, "last_success_at": "2026-11-15T00:00:00Z"},
        offering={"offered": False, "collector_status": "partial", "reason": "parse_failed: bad number"},
    )
    assert partial_obs.reasons[0] == "collector_source_partial:parse_failed: bad number"
    assert "paused_reason" not in partial_obs.last_run
    partial_health = _project_source_health({"desired_lifecycle": "enabled"}, partial_obs.to_dict())
    assert partial_health["paused"] is False and partial_health["pause_reasons"] is None
    assert _project_v2_source_summary_item({"data_source_id": "src-x"}, partial_obs.to_dict(), desired={"desired_lifecycle": "enabled"})["reason"] == "collector_source_partial:parse_failed: bad number"

    not_inst_obs = build_unoffered_collector_observed_state(
        prior=_prior("src-x", revision=1),
        desired=_Desired(),
        instance=_Inst(),
        freshness={"status": "never_ingested"},
        offering={"offered": False, "reason": "collector_source_not_installed"},
    )
    assert not_inst_obs.reasons[0] == "collector_source_not_installed"
    assert "paused_reason" not in not_inst_obs.last_run
    not_inst_health = _project_source_health({"desired_lifecycle": "enabled"}, not_inst_obs.to_dict())
    assert not_inst_health["paused"] is False and not_inst_health["pause_reasons"] is None

    # 2. Undefined release, disabled, and retired instances are never mutated.
    store = _jsonl_store(tmp_path, cap=5)
    for idx, (lifecycle, desired_lc) in enumerate([
        ("disabled", DesiredLifecycleState.DISABLED),
        ("retired", DesiredLifecycleState.RETIRED),
        ("enabled", DesiredLifecycleState.ENABLED),
    ]):
        sid = f"src-{lifecycle}"
        cid = f"collector-{lifecycle}"
        store.create_instance(
            DataSourceEntryV2(
                data_source_id=sid, connector_id=cid, definition_id="srcdef-collector-paper-arxiv",
                provider="arXiv", source_class="news",
                datasets=({"dataset_id": "strategy_seed_metadata", "dataset_class": "news"},), markets=("GLOBAL",),
                license_scope="collector_public_web", allowed_use=("research_data",),
                retention_policy_ref="ret-default", deletion_policy_ref="del-default",
                lifecycle_state=lifecycle, revision=1,
            ),
            SourceDesiredState(
                source_instance_id=sid, revision=1, desired_lifecycle=desired_lc,
                definition_id="srcdef-collector-paper-arxiv", definition_deployment_sha="sha",
                connector_config={"public": {}},
                schedule={"enabled": lifecycle == "enabled", "cadence": "daily", "interval_seconds": 86400},
                limits={"max_records": 500, "max_bytes": 1000000, "timeout_seconds": 30},
                allowed_hosts=("collector.example.test",),
            ),
            SourceManagementReceipt(
                receipt_id=f"rcp-{idx}", command_id=f"cmd-{idx}", idempotency_key_hash=f"h-{idx}",
                source_instance_id=sid, command_type=CommandType.CREATE, status=ReceiptStatus.SUCCEEDED,
                before_revision=0, after_revision=1, effect_refs=(), readback={},
                actor_id="test", service_deployment_sha="sha",
            ),
        )
        store.save_observed_snapshot(_prior(sid, revision=1))

    assert record_unoffered_collector_observed_state(
        store, connector_id="collector-disabled",
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        freshness={"status": "disabled"},
    ) is None
    assert record_unoffered_collector_observed_state(
        store, connector_id="collector-retired",
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        freshness={"status": "disabled"},
    ) is None
    assert record_unoffered_collector_observed_state(
        store, connector_id="collector-enabled",
        offering={"offered": False, "reason": "not-defined-by-this-release: unknown"},
        freshness={"status": "stale"},
    ) is None

    # 3. Postgres SQL capture: one upsert + capped DELETE (bounded, same as run-derived).
    pg_store = PostgresSourceManagementStore(
        "postgresql://localhost/test", bootstrap=False, max_observed_snapshots_per_instance=7
    )
    sql_log: list = []

    @contextlib.contextmanager
    def _fake_connect():
        yield _FakeConn(sql_log)

    monkeypatch.setattr(pg_store, "_connect", _fake_connect)
    pg_store.save_run_observed_snapshot(partial_obs)
    assert len(sql_log) == 2
    assert sql_log[0][0].startswith("INSERT INTO source_ingest.source_observed_snapshots")
    assert "ON CONFLICT (source_instance_id, observed_revision) DO UPDATE" in sql_log[0][0]
    assert sql_log[1][0].startswith("DELETE FROM source_ingest.source_observed_snapshots")
    assert sql_log[1][1][-1] == 7


def test_delayed_unoffered_stale_preread_keeps_pause_without_regressing_newer_completed_run(tmp_path):
    """Exact DEC04_8411 regression: stale 01:00 pre-read never clobbers a newer 01:05 completed run."""
    from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2
    from services.source_ingestion.source_management_models import (
        CommandType,
        DesiredLifecycleState,
        ReceiptStatus,
        SourceDesiredState,
        SourceManagementReceipt,
    )

    connector = "collector-paper-arxiv"
    instance_id = "src-collector-paper-arxiv"
    inst = DataSourceEntryV2(
        data_source_id=instance_id,
        connector_id=connector,
        definition_id=f"srcdef-{connector}",
        provider="arXiv",
        source_class="news",
        datasets=({"dataset_id": "strategy_seed_metadata", "dataset_class": "news"},),
        markets=("GLOBAL",),
        license_scope="collector_public_web",
        allowed_use=("research_data",),
        retention_policy_ref="ret-default",
        deletion_policy_ref="del-default",
        lifecycle_state="enabled",
        entitlement_tags=("public",),
        revision=1,
    )
    desired = SourceDesiredState(
        source_instance_id=instance_id,
        revision=1,
        desired_lifecycle=DesiredLifecycleState.ENABLED,
        definition_id=inst.definition_id,
        definition_deployment_sha="sha",
        connector_config={"public": {}},
        schedule={"enabled": True, "cadence": "daily", "interval_seconds": 86400},
        limits={"max_records": 500, "max_bytes": 1000000, "timeout_seconds": 30},
        allowed_hosts=("collector.example.test",),
    )
    creation = SourceManagementReceipt(
        receipt_id="rcp-1",
        command_id="cmd-1",
        idempotency_key_hash="hash-1",
        source_instance_id=instance_id,
        command_type=CommandType.CREATE,
        status=ReceiptStatus.SUCCEEDED,
        before_revision=0,
        after_revision=1,
        effect_refs=(),
        readback={},
        actor_id="fixture",
        service_deployment_sha="sha",
    )
    pause = {"offered": False, "collector_status": "paused", "reason": "http_403"}
    old_ts = "2026-12-04T01:00:00Z"
    new_ts = "2026-12-04T01:05:00Z"
    old_id = "ingest-fixture-older"
    new_id = "ingest-fixture-newer"

    def _inputs(run_id: str, finished: str, count: int, watermark: str) -> dict:
        row = {
            "ingest_run_id": run_id,
            "status": "completed",
            "finished_at": finished,
            "normalized_count": count,
            "trigger_type": "scheduled",
        }
        return {
            "status": "fresh",
            "stale": False,
            "last_success_at": finished,
            "last_watermark": watermark,
            "source_timestamp": finished,
            "latest_run": row,
            "latest_receipt": row,
        }

    old_fresh = _inputs(old_id, old_ts, 4, "fixture-old")
    new_fresh = _inputs(new_id, new_ts, 9, "fixture-new")

    store = _jsonl_store(tmp_path, cap=5)
    store.create_instance(inst, desired, creation)

    # 1. Control: normal pause with matching 01:00 snapshot preserves 4-row ingest.
    record_run_observed_state(
        store,
        connector_id=connector,
        freshness=old_fresh,
        run_status="completed",
        observed_at=old_ts,
        freshness_input={"run_id": old_id, "source_id": "fixture-old-source"},
    )
    steady = record_unoffered_collector_observed_state(
        store,
        connector_id=connector,
        offering=pause,
        freshness=old_fresh,
        observed_at="2026-12-04T01:01:00Z",
    )
    assert steady is not None
    assert steady.reasons[0] == "collector_source_paused:http_403"
    assert steady.last_run["ingest_run_id"] == old_id
    assert steady.last_run["row_count"] == 4
    assert steady.last_run["paused_reason"] == "http_403"
    assert steady.freshness["last_success_at"] == old_ts
    assert steady.freshness["watermark"] == "fixture-old"
    assert steady.usage["freshness_input"] == {"run_id": old_id, "source_id": "fixture-old-source"}

    # 2. Newer completed 01:05 run writes next (9 rows, fixture-new, ingest-fixture-newer).
    newer = record_run_observed_state(
        store,
        connector_id=connector,
        freshness=new_fresh,
        run_status="completed",
        observed_at=new_ts,
        freshness_input={"run_id": new_id, "source_id": "fixture-new-source"},
    )
    assert newer is not None and newer.observed_revision == 1
    assert newer.last_run["ingest_run_id"] == new_id and newer.last_run["row_count"] == 9

    # 3. Delayed unoffered observation consumes stale 01:00 pre-read:
    #    must keep actual Collector paused state AND preserve newer 01:05 receipt, lineage, watermark.
    delayed = record_unoffered_collector_observed_state(
        store,
        connector_id=connector,
        offering=pause,
        freshness=old_fresh,
        observed_at="2026-12-04T01:06:00Z",
    )
    assert delayed is not None
    after = store.get_latest_observed_snapshot(instance_id)
    reopened = _jsonl_store(tmp_path, cap=5)
    reloaded = reopened.get_latest_observed_snapshot(instance_id)
    assert after is not None and reloaded is not None
    assert after.to_dict() == reloaded.to_dict()
    for snap in (after, reloaded):
        assert snap.observed_revision == 1
        assert snap.health_state == HealthState.DEGRADED
        assert snap.reconciliation_status == ReconciliationStatus.DRIFTED
        assert snap.reasons[0] == "collector_source_paused:http_403"
        assert COLLECTOR_OFFERING_REASON in snap.reasons
        assert "freshness:fresh" in snap.reasons
        assert snap.last_run["ingest_run_id"] == new_id
        assert snap.last_run["row_count"] == 9
        assert snap.last_run["completed_at"] == new_ts
        assert snap.last_run["collector_offered"] is False
        assert snap.last_run["collector_status"] == "paused"
        assert snap.last_run["paused_reason"] == "http_403"
        assert snap.freshness["last_success_at"] == new_ts
        assert snap.freshness["watermark"] == "fixture-new"
        assert snap.freshness["source_timestamp"] == new_ts
        assert snap.freshness["status"] == "fresh"
        assert snap.usage["freshness_input"] == {"run_id": new_id, "source_id": "fixture-new-source"}

    # 4. Repeated delayed stale pre-read or caught-up 01:05 pre-read performs zero extra writes.
    lines_before = len((tmp_path / "source_observed_snapshots.jsonl").read_text(encoding="utf-8").splitlines())
    assert record_unoffered_collector_observed_state(
        store, connector_id=connector, offering=pause, freshness=old_fresh, observed_at="2026-12-04T01:01:00Z",
    ) is None
    assert record_unoffered_collector_observed_state(
        store, connector_id=connector, offering=pause, freshness=new_fresh, observed_at="2026-12-04T01:07:00Z",
    ) is None
    assert len((tmp_path / "source_observed_snapshots.jsonl").read_text(encoding="utf-8").splitlines()) == lines_before


def test_runtime_reconcile_preread_and_fallback_ordering_preserve_newer_run(tmp_path, monkeypatch):
    """Runtime reconcile stale pre-read keeps pause+newer run; fallback reads management prior before connector facts."""
    from services.control_plane.bff.console_gap.datasources import (
        _project_source_health,
        _project_v2_source_summary_item,
    )
    from services.source_ingestion.connectors import IngestRun, IngestRunStatus
    from services.source_ingestion.scheduler import IngestReceipt, SourceWatermark

    status_doc = {
        "sources": {
            "collector-paper-arxiv": {
                "offered": True,
                "status": "paused",
                "paused_reason": "http_403",
            }
        }
    }
    runtime, cid, instance, _ = _setup_paused_arxiv_runtime(tmp_path, monkeypatch, status_doc)
    try:
        # 1. Seed older watermark and capture pre-read post_readback BEFORE a newer 01:05 run writes.
        runtime.store.update_watermark(SourceWatermark(
            connector_id=cid,
            source_type="paper",
            value="2026-11-15T06:25:06Z#older",
            updated_at="2026-11-15T06:25:06Z",
            last_ingest_run_id="ingest-prev-ok",
        ))
        stale_readback = runtime._controller_readback_payload()

        runtime.store.upsert_run(IngestRun(
            ingest_run_id="ingest-newer-0105",
            connector_id=cid,
            source_type="paper",
            trace_id="trace-0105",
            trigger_type="scheduled",
            status=IngestRunStatus.COMPLETED,
            started_at="2026-12-04T01:04:55Z",
            finished_at="2026-12-04T01:05:00Z",
            raw_count=9,
            normalized_count=9,
            rejected_count=0,
        ))
        runtime.store.upsert_receipt(IngestReceipt(
            ingest_run_id="ingest-newer-0105",
            connector_id=cid,
            trace_id="trace-0105",
            trigger_type="scheduled",
            status="completed",
            started_at="2026-12-04T01:04:55Z",
            finished_at="2026-12-04T01:05:00Z",
            watermark="2026-12-04T01:05:00Z#newer",
            raw_count=9,
            normalized_count=9,
            rejected_count=0,
            source_timestamp="2026-12-04T01:04:00Z",
            source_timestamp_status="valid",
        ))
        runtime.store.update_watermark(SourceWatermark(
            connector_id=cid,
            source_type="paper",
            value="2026-12-04T01:05:00Z#newer",
            updated_at="2026-12-04T01:05:00Z",
            last_ingest_run_id="ingest-newer-0105",
        ))
        assert runtime.record_run_observed_state(cid, run_status="completed", run_id="ingest-newer-0105")
        before = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        assert before is not None and before.last_run["ingest_run_id"] == "ingest-newer-0105"

        # Delayed reconcile consumes stale_readback (with Nov 15 / Nov 29 freshness) + paused offering.
        assert runtime._reconcile_unoffered_collector_observations(stale_readback) == 1
        after = runtime.source_management_store.get_latest_observed_snapshot(instance.data_source_id)
        desired = runtime.source_management_store.get_desired_state(instance.data_source_id)
        assert after is not None and desired is not None
        assert after.observed_revision == before.observed_revision
        assert after.reasons[0] == "collector_source_paused:http_403"
        assert after.last_run["ingest_run_id"] == "ingest-newer-0105"
        assert after.last_run["row_count"] == 9
        assert after.last_run["paused_reason"] == "http_403"
        assert after.freshness["last_success_at"] == "2026-12-04T01:05:00Z"
        assert after.freshness["watermark"] == "2026-12-04T01:05:00Z#newer"
        # BFF #8400 projector still sees paused=True with desired enabled.
        proj_health = _project_source_health(desired.to_dict(), after.to_dict())
        proj_summary = _project_v2_source_summary_item(instance.to_dict(), after.to_dict(), desired=desired.to_dict())
        assert proj_health["paused"] is True and proj_health["desired_lifecycle"] == "enabled"
        assert proj_summary["reason"] == "collector_source_paused:http_403"

        # 2. Fallback path (freshness=None) reads management prior BEFORE connector freshness facts.
        call_order: list[str] = []
        orig_prior = runtime.source_management_store.get_latest_observed_snapshot
        orig_facts = runtime.store.read_connector_latest_freshness_facts

        def _spy_prior(sid):
            call_order.append("management_prior")
            return orig_prior(sid)

        def _spy_facts(c):
            call_order.append("connector_facts")
            return orig_facts(c)

        monkeypatch.setattr(runtime.source_management_store, "get_latest_observed_snapshot", _spy_prior)
        monkeypatch.setattr(runtime.store, "read_connector_latest_freshness_facts", _spy_facts)

        runtime.record_unoffered_collector_observed_state(
            cid, offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        )
        assert call_order == ["management_prior", "connector_facts"]

        # Unregistered connector exits early without touching connector freshness facts.
        call_order.clear()
        assert runtime.record_unoffered_collector_observed_state(
            "collector-unregistered",
            offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        ) is False
        assert call_order == []
    finally:
        runtime.snapshot_universe.stop_background_sweeps()


def test_store_monotonic_guards_jsonl_desired_scope_reload_and_postgres_sql_contract(tmp_path, monkeypatch):
    """JSONL save/reload and Postgres SQL contract reject stale receipts, revisions, and desired scope."""
    import json as _json
    from services.source_ingestion.registry.data_source_registry import DataSourceEntryV2
    from services.source_ingestion.source_management_models import (
        CommandType,
        DesiredLifecycleState,
        ReceiptStatus,
        SourceDesiredState,
        SourceManagementReceipt,
    )

    store = _jsonl_store(tmp_path, cap=5)
    inst = DataSourceEntryV2(
        data_source_id="src-order",
        connector_id="collector-paper-arxiv",
        definition_id="srcdef-collector-paper-arxiv",
        provider="arXiv",
        source_class="news",
        datasets=({"dataset_id": "strategy_seed_metadata", "dataset_class": "news"},),
        markets=("GLOBAL",),
        license_scope="collector_public_web",
        allowed_use=("research_data",),
        retention_policy_ref="ret-default",
        deletion_policy_ref="del-default",
        lifecycle_state="enabled",
        entitlement_tags=("public",),
        revision=1,
    )
    desired_v1 = SourceDesiredState(
        source_instance_id="src-order",
        revision=1,
        desired_lifecycle=DesiredLifecycleState.ENABLED,
        definition_id=inst.definition_id,
        definition_deployment_sha="sha",
        connector_config={"public": {}},
        schedule={"enabled": True, "cadence": "daily", "interval_seconds": 86400},
        limits={"max_records": 500, "max_bytes": 1000000, "timeout_seconds": 30},
        allowed_hosts=("collector.example.test",),
    )
    rcp1 = SourceManagementReceipt(
        receipt_id="rcp-1", command_id="cmd-1", idempotency_key_hash="hash-1",
        source_instance_id="src-order", command_type=CommandType.CREATE,
        status=ReceiptStatus.SUCCEEDED, before_revision=0, after_revision=1,
        effect_refs=(), readback={}, actor_id="test", service_deployment_sha="sha",
    )
    store.create_instance(inst, desired_v1, rcp1)

    newer_obs = build_run_derived_observed_state(
        prior=None,
        desired=desired_v1,
        instance=inst,
        freshness={
            "status": "fresh",
            "last_success_at": "2026-12-04T01:05:00Z",
            "last_watermark": "wm-new",
            "source_timestamp": "2026-12-04T01:05:00Z",
            "latest_run": {"ingest_run_id": "run-new", "status": "completed", "finished_at": "2026-12-04T01:05:00Z", "normalized_count": 9},
        },
        run_status="completed",
        observed_at="2026-12-04T01:05:00Z",
        freshness_input={"run_id": "run-new", "source_id": "src-row-new"},
    )
    stale_obs = build_unoffered_collector_observed_state(
        prior=None,
        desired=desired_v1,
        instance=inst,
        freshness={
            "status": "fresh",
            "last_success_at": "2026-12-04T01:00:00Z",
            "last_watermark": "wm-old",
            "source_timestamp": "2026-12-04T01:00:00Z",
            "latest_run": {"ingest_run_id": "run-old", "status": "completed", "finished_at": "2026-12-04T01:00:00Z", "normalized_count": 4},
        },
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        observed_at="2026-12-04T01:06:00Z",
    )
    same_sec_diff_run_obs = build_unoffered_collector_observed_state(
        prior=None,
        desired=desired_v1,
        instance=inst,
        freshness={
            "status": "fresh",
            "last_success_at": "2026-12-04T01:05:00Z",
            "last_watermark": "wm-other",
            "source_timestamp": "2026-12-04T01:05:00Z",
            "latest_run": {"ingest_run_id": "run-other", "status": "completed", "finished_at": "2026-12-04T01:05:00Z", "normalized_count": 2},
        },
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        observed_at="2026-12-04T01:06:00Z",
    )

    # 1. Direct stale save_run_observed_snapshot and same-second run-id swap are rejected in JSONL.
    store.save_run_observed_snapshot(newer_obs)
    store.save_run_observed_snapshot(stale_obs)
    store.save_run_observed_snapshot(same_sec_diff_run_obs)
    cur = store.get_latest_observed_snapshot("src-order")
    assert cur is not None
    assert cur.last_run["ingest_run_id"] == "run-new"
    assert cur.freshness["watermark"] == "wm-new"

    # 2. Even if an out-of-order stale line was appended on disk by another process, reload preserves newer_obs.
    obs_path = tmp_path / "source_observed_snapshots.jsonl"
    with obs_path.open("a", encoding="utf-8") as fh:
        fh.write(_json.dumps({
            "record_type": "source_observed_snapshot",
            "record_id": "src-order::1",
            "payload": stale_obs.to_dict(),
            "written_at": "2026-12-04T01:06:00Z",
        }, sort_keys=True) + "\n")
    reloaded = _jsonl_store(tmp_path, cap=5).get_latest_observed_snapshot("src-order")
    assert reloaded is not None and reloaded.last_run["ingest_run_id"] == "run-new"
    assert reloaded.freshness["last_success_at"] == "2026-12-04T01:05:00Z"

    # 3. Advancing desired scope to rev 2 blocks any stale desired_revision=1 write.
    desired_v2 = SourceDesiredState(
        source_instance_id="src-order",
        revision=2,
        desired_lifecycle=DesiredLifecycleState.DISABLED,
        definition_id=inst.definition_id,
        definition_deployment_sha="sha",
        connector_config={"public": {}},
        schedule={"enabled": False, "cadence": "daily", "interval_seconds": 86400},
        limits={"max_records": 500, "max_bytes": 1000000, "timeout_seconds": 30},
        allowed_hosts=("collector.example.test",),
    )
    rcp2 = SourceManagementReceipt(
        receipt_id="rcp-2", command_id="cmd-2", idempotency_key_hash="hash-2",
        source_instance_id="src-order", command_type=CommandType.DISABLE,
        status=ReceiptStatus.SUCCEEDED, before_revision=1, after_revision=2,
        effect_refs=(), readback={}, actor_id="test", service_deployment_sha="sha",
    )
    store.update_desired_state("src-order", 1, desired_v2, rcp2, new_lifecycle="disabled")
    newer_paused_stale_desired = build_unoffered_collector_observed_state(
        prior=newer_obs,
        desired=desired_v1,
        instance=inst,
        freshness={
            "status": "fresh",
            "last_success_at": "2026-12-04T01:05:00Z",
            "last_watermark": "wm-new",
            "source_timestamp": "2026-12-04T01:05:00Z",
            "latest_run": {"ingest_run_id": "run-new", "status": "completed", "finished_at": "2026-12-04T01:05:00Z", "normalized_count": 9},
        },
        offering={"offered": False, "collector_status": "paused", "reason": "http_403"},
        observed_at="2026-12-04T01:07:00Z",
    )
    store.save_run_observed_snapshot(newer_paused_stale_desired)
    after_desired = store.get_latest_observed_snapshot("src-order")
    assert after_desired is not None and after_desired.reasons[0] == RUN_DERIVED_REASON

    # 4. Postgres SQL contract: 2 statements (guarded INSERT..ON CONFLICT DO UPDATE + capped DELETE).
    pg_store = PostgresSourceManagementStore(
        "postgresql://localhost/test", bootstrap=False, max_observed_snapshots_per_instance=7
    )
    sql_log: list = []

    @contextlib.contextmanager
    def _fake_connect():
        yield _FakeConn(sql_log)

    monkeypatch.setattr(pg_store, "_connect", _fake_connect)
    pg_store.save_run_observed_snapshot(stale_obs)
    assert len(sql_log) == 2
    upsert_sql, upsert_params = sql_log[0]
    prune_sql, prune_params = sql_log[1]
    assert upsert_sql.startswith("INSERT INTO source_ingest.source_observed_snapshots")
    assert "FROM source_ingest.source_desired_states d WHERE d.source_instance_id = %s::text AND d.revision > %s::integer" in upsert_sql
    assert "FROM source_ingest.source_observed_snapshots newer WHERE newer.source_instance_id = %s::text AND newer.observed_revision > %s::integer" in upsert_sql
    assert "ON CONFLICT (source_instance_id, observed_revision) DO UPDATE SET" in upsert_sql
    assert "EXCLUDED.desired_revision >= source_ingest.source_observed_snapshots.desired_revision" in upsert_sql
    assert "NULLIF(EXCLUDED.payload -> 'freshness' ->> 'last_success_at', '')::timestamptz >=" in upsert_sql
    assert "NULLIF(EXCLUDED.payload -> 'last_run' ->> 'completed_at', '')::timestamptz >=" in upsert_sql
    assert "NULLIF(EXCLUDED.payload -> 'freshness' ->> 'source_timestamp', '')::timestamptz >=" in upsert_sql
    assert "COALESCE(EXCLUDED.payload -> 'reasons', '[]'::jsonb) @> '[\"source:collector_offering\"]'::jsonb" in upsert_sql
    assert "IS DISTINCT FROM NULLIF(source_ingest.source_observed_snapshots.payload -> 'last_run' ->> 'ingest_run_id', '')" in upsert_sql
    assert len(upsert_params) == 11
    assert upsert_params[0] == "src-order" and upsert_params[1] == 1 and upsert_params[2] == 1
    assert upsert_params[7:] == ("src-order", 1, "src-order", 1)
    assert prune_sql.startswith("DELETE FROM source_ingest.source_observed_snapshots")
    assert prune_params == ("src-order", "src-order", 7)

