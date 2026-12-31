"""SOURCE-COLLECTOR-BUNDLE-CONNECTOR-20261110 acceptance tests (SD-STRATEGY-DISCOVERY §7)."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.source_ingestion.configured import JsonlConfiguredConnectorStore, JsonlConnectorScheduleStore
from services.source_ingestion.connector_definitions import (
    DEPLOYED_CONNECTOR_DEFINITIONS,
    get_connector_definition,
)
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.collector_bundle import (
    COLLECTOR_BUNDLE_ADAPTER_TOKEN,
    BundleTransport,
    CollectorBundleAdapter,
    compute_bundle_sha256,
    observed_from_collector_status,
)
from services.source_ingestion.provider_adapters import ALLOWED_PROVIDER_ADAPTERS, is_provider_adapter_allowed
from services.source_ingestion.source_management_commands import SourceCommandEngine
from services.source_ingestion.source_management_models import (
    CanaryStageName,
    CanaryStageStatus,
    CanaryState,
    CanaryStatus,
    CommandType,
    HealthState,
    SourceManagementCommand,
)
from services.source_ingestion.source_management_store import JsonlSourceManagementStore

HOST = "collector.example.test"
ACTOR = {"actor_type": "operator", "actor_id": "op", "roles": ["operator"]}
FETCHED = "2026-11-10T02:00:00Z"
PUBLISHED = "2026-11-10T01:00:00Z"


class FakeTransport(BundleTransport):
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def read(self, relative_path: str, *, max_bytes: int) -> bytes:
        return self.files[relative_path]


def make_bundle(source_id="collector-tw-ptt-stock", run_id="run1", date="2026-11-10", attribution=None,
                finished="2026-11-10T02:05:00Z", status="complete", author="hmac-abc", extra_item=None,
                fetched=FETCHED):
    raw = {"a": b"<html>post a</html>", "b": b"<html>post b</html>"}
    manifest_items, rows = [], []
    for item_id, body in raw.items():
        sha = hashlib.sha256(body).hexdigest()
        manifest_items.append({"item_id": item_id, "url": f"https://example.test/{item_id}", "http_status": 200,
                               "content_sha256": sha, "raw_path": f"raw/{sha}.html", "bytes": len(body)})
        rows.append({"id": item_id, "url": f"https://example.test/{item_id}", "fetched_at": fetched,
                     "published_at": PUBLISHED, "text": f"text {item_id}", "lang": "zh-TW",
                     "hashed_author": author, "metrics": {"likes": 1}, "title": f"t {item_id}"})
    manifest = {
        "schema_version": "collector_bundle.v1", "source_id": source_id, "run_id": run_id,
        "collector_version": "1.0.0", "started_at": "2026-11-10T02:00:00Z", "finished_at": finished,
        "fetch_policy_hash": "fph", "robots_decision": "allowed", "terms_ref": "https://example.test/terms",
        "items": manifest_items, "status": status,
        "bundle_sha256": compute_bundle_sha256([m["content_sha256"] for m in manifest_items]),
    }
    if attribution:
        manifest["attribution"] = attribution
    base = f"bundles/{source_id}/{date}/{run_id}"
    files = {f"{base}/manifest.json": json.dumps(manifest).encode(),
             f"{base}/items.jsonl": "\n".join(json.dumps(r) for r in rows).encode()}
    for item_id, body in raw.items():
        files[f"{base}/raw/{hashlib.sha256(body).hexdigest()}.html"] = body
    entry = {"source_id": source_id, "date": date, "run_id": run_id, "finished_at": finished}
    return files, entry, manifest


def adapter_for(files, entries, tmp_path, **kw):
    files = dict(files)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    kw.setdefault("source_id", "collector-tw-ptt-stock")
    kw.setdefault("source_type", "social")
    kw.setdefault("platform", "ptt")
    return CollectorBundleAdapter(connector_id="conn-x", raw_root=str(tmp_path / "store"),
                                  transport=FakeTransport(files), host=HOST, **kw)


def raw_files(tmp_path):
    return [p for p in (tmp_path / "store").rglob("*") if p.is_file()] if (tmp_path / "store").exists() else []


def _news_refetch_records(tmp_path):
    """Real adapter outputs with the run differences measured on hosted news rows.

    The second bundle contains only a, so its batch hash changes even though
    article a's raw bytes, title, URL and text are identical.
    """
    from services.source_ingestion.connectors.base import SourceRecord

    records = []
    for hour in (2, 3):
        run = f"run-20261127T{hour:02d}0000Z"
        fetched = f"2026-11-27T{hour:02d}:00:00Z"
        finished = f"2026-11-27T{hour:02d}:05:00Z"
        files, entry, manifest = make_bundle(
            source_id="collector-news-rss", date="2026-11-27", run_id=run,
            fetched=fetched, finished=finished,
        )
        base = f"bundles/collector-news-rss/2026-11-27/{run}"
        if hour == 3:
            manifest["items"] = manifest["items"][:1]
            manifest["bundle_sha256"] = compute_bundle_sha256(
                [manifest["items"][0]["content_sha256"]]
            )
            files[f"{base}/manifest.json"] = json.dumps(manifest).encode()
            files[f"{base}/items.jsonl"] = files[f"{base}/items.jsonl"].splitlines()[0]
        adapter = adapter_for(
            files, [entry], tmp_path / run, source_id="collector-news-rss", source_type="news",
        )
        result = adapter.pull(trace_id=f"trace-{run}")
        payload = result.records[0].to_dict()
        payload["created_at"] = finished
        payload["metadata"].update(
            tenant_id="tenant-dev", source_ingest_run_id=f"ingest-{run}", ingest_time=finished,
        )
        records.append(SourceRecord.from_dict(payload))
    return tuple(records)


def test_news_refetch_preserves_observation_fields_but_has_one_content_identity(tmp_path):
    from services.source_ingestion.distillation_worker import source_version_digest

    first, later = _news_refetch_records(tmp_path)
    assert first.source_id == later.source_id
    assert first.metadata["body"] == later.metadata["body"]
    for key in ("available_time", "ingest_time", "raw_uri", "source_ingest_run_id", "trace_id"):
        assert first.metadata[key] != later.metadata[key]
    for key in ("run_id", "bundle_sha256"):
        assert first.metadata["collector"][key] != later.metadata["collector"][key]
    assert first.metadata["pit"]["available_time"] != later.metadata["pit"]["available_time"]
    assert first.created_at != later.created_at
    assert first.trace_id != later.trace_id
    assert source_version_digest(first) == source_version_digest(later)


# AC1 ------------------------------------------------------------------------------
def test_single_adapter_token_allowlisted_and_each_source_has_definition():
    assert is_provider_adapter_allowed(COLLECTOR_BUNDLE_ADAPTER_TOKEN)
    assert COLLECTOR_BUNDLE_ADAPTER_TOKEN in ALLOWED_PROVIDER_ADAPTERS
    ids = {d.definition_id for d in DEPLOYED_CONNECTOR_DEFINITIONS if d.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN}
    assert {"collector-tw-threads", "collector-tw-instagram-popular", "collector-tw-cmoney-forum", "collector-tw-ptt-stock",
            "collector-youtube-finance", "collector-news-rss", "collector-tw-macro-cbc", "collector-tw-macro-ndc",
            "collector-tw-macro-dgbas", "collector-gdelt", "collector-library-books", "strategy-seed-paper-corpus",
            "collector-tw-twse-t86", "collector-tw-twse-price-history", "collector-tw-tpex-price-history"} <= ids
    assert "collector-tw-tpex-flows" not in ids


def _engine(tmp_path):
    store = JsonlSourceManagementStore(tmp_path)
    return SourceCommandEngine(store=store, connector_store=JsonlConfiguredConnectorStore(tmp_path / "c.jsonl"),
                               schedule_config_store=JsonlConnectorScheduleStore(tmp_path / "s.jsonl"),
                               deployment_sha="t"), store


def _cmd(kind, iid, n, **params):
    return SourceManagementCommand(command_id=f"c-{n}", idempotency_key=f"i-{n}", command_type=kind,
                                   source_instance_id=iid, expected_revision=None if kind == CommandType.CREATE else 1,
                                   actor=ACTOR, reason="test", parameters=params)


def test_every_collector_definition_is_created_disabled(tmp_path):
    engine, store = _engine(tmp_path)
    defs = [d for d in DEPLOYED_CONNECTOR_DEFINITIONS if d.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN]
    for i, d in enumerate(defs):
        engine.execute_command(_cmd(CommandType.CREATE, f"ds-{d.definition_id}", i, definition_id=d.definition_id,
                                    connector_id=f"conn-{d.definition_id}", connector_config={"public": {}}))
        inst = store.get_instance(f"ds-{d.definition_id}")
        desired = store.get_desired_state(f"ds-{d.definition_id}")
        assert inst.lifecycle_state == "configured_disabled"
        assert desired.schedule["enabled"] is False
        assert inst.license_scope == "collector_public_web"


# AC2 ------------------------------------------------------------------------------
@pytest.mark.parametrize("tamper", ["raw", "bundle", "source"])
def test_mismatch_rejected_with_no_partial_write(tmp_path, tamper):
    files, entry, manifest = make_bundle()
    base = "bundles/collector-tw-ptt-stock/2026-11-10/run1"
    if tamper == "raw":
        key = next(k for k in files if "/raw/" in k)
        files[key] = b"tampered"
    elif tamper == "bundle":
        manifest["bundle_sha256"] = "0" * 64
        files[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    else:
        manifest["source_id"] = "collector-tw-threads"
        files[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    adapter = adapter_for(files, [entry], tmp_path)
    with pytest.raises(SourceEvidenceError):
        adapter.pull()
    assert raw_files(tmp_path) == []


def test_good_bundle_followed_by_bad_bundle_writes_nothing(tmp_path):
    good, e1, _ = make_bundle(run_id="r1", finished="2026-11-10T02:05:00Z")
    bad, e2, _ = make_bundle(run_id="r2", finished="2026-11-10T03:05:00Z")
    bad[next(k for k in bad if "/raw/" in k)] = b"tampered"
    adapter = adapter_for({**good, **bad}, [e1, e2], tmp_path)
    with pytest.raises(SourceEvidenceError):
        adapter.pull()
    assert raw_files(tmp_path) == []


def test_unknown_schema_and_traversal_rejected(tmp_path):
    files, entry, manifest = make_bundle()
    manifest["schema_version"] = "v9"
    files["bundles/collector-tw-ptt-stock/2026-11-10/run1/manifest.json"] = json.dumps(manifest).encode()
    with pytest.raises(SourceEvidenceError):
        adapter_for(files, [entry], tmp_path).pull()


# AC3 + AC4 ------------------------------------------------------------------------
def test_social_records_pass_external_contract_and_raw_is_stored(tmp_path):
    files, entry, _ = make_bundle()
    result = adapter_for(files, [entry], tmp_path).pull()
    assert len(result.records) == 2
    md = result.records[0].metadata
    assert result.records[0].source_type.value == "social"
    assert md["author_id_hash"] == "hmac-abc" and md["platform"] == "ptt" and md["post_id"]
    assert md["platform_policy_ref"] == "https://example.test/terms"
    assert md["direct_execution_allowed"] is False and md["pit"]["validated"] is True
    assert md["redistribution_allowed"] is False and md["license_policy"]["redistribution_allowed"] is False
    assert md["available_time"] == "2026-11-10T02:00:00Z" and md["event_time"] == "2026-11-10T01:00:00Z"
    assert len([p for p in raw_files(tmp_path) if p.suffix == ".html"]) == 2
    assert result.next_cursor.endswith("#run1")


def test_social_without_hashed_author_is_rejected(tmp_path):
    files, entry, _ = make_bundle(author="")
    with pytest.raises(SourceEvidenceError):
        adapter_for(files, [entry], tmp_path).pull()
    assert raw_files(tmp_path) == []


@pytest.mark.parametrize("stype,kw", [("news", {"publisher": "cna"}), ("macro", {}), ("paper", {})])
def test_news_macro_paper_records_pass_contract(tmp_path, stype, kw):
    files, entry, _ = make_bundle(source_id="collector-x")
    adapter = adapter_for(files, [entry], tmp_path, source_id="collector-x", source_type=stype, platform=None, **kw)
    records = adapter.pull().records
    assert len(records) == 2
    for r in records:
        assert r.source_type.value == stype
        assert r.metadata["pit"]["validated"] is True and r.metadata["content_hash"].startswith("sha256:")
        assert r.metadata["entitlement_tags"] and r.metadata["license_scope"]
    if stype == "news":
        assert records[0].metadata["publisher"] == "cna"


def test_attribution_required_sources_carry_text_or_reject(tmp_path):
    text = "資料來源：國家發展委員會（data.gov.tw）"
    files, entry, _ = make_bundle(source_id="collector-tw-macro-ndc", attribution=text)
    kw = dict(source_id="collector-tw-macro-ndc", source_type="macro", platform=None, attribution_required=True)
    records = adapter_for(files, [entry], tmp_path, **kw).pull().records
    assert all(r.metadata["attribution_text"] == text and r.metadata["license_policy"]["attribution_required"] for r in records)
    files2, entry2, _ = make_bundle(source_id="collector-tw-macro-ndc")
    with pytest.raises(SourceEvidenceError):
        adapter_for(files2, [entry2], tmp_path / "b", **kw).pull()


def test_definitions_mark_datagovtw_sources_attribution_required_and_no_redistribution():
    for did in ("collector-tw-macro-ndc", "collector-tw-macro-dgbas"):
        c = get_connector_definition(did).metadata["collector"]
        assert c["attribution_required"] is True and c["redistribution_allowed"] is False
    for d in DEPLOYED_CONNECTOR_DEFINITIONS:
        if d.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN:
            assert d.metadata["collector"]["redistribution_allowed"] is False


# AC5 ------------------------------------------------------------------------------
def test_paper_corpus_points_to_bundle_adapter():
    d = get_connector_definition("strategy-seed-paper-corpus")
    assert d.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN
    assert "StrategySeedPaperCorpusAdapter" not in d.adapter_token


# AC6 ------------------------------------------------------------------------------
def _canary(tmp_path, monkeypatch, env_mode, env_hosts):
    from services.source_ingestion import connector_definitions as cd
    engine, store = _engine(tmp_path)
    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS", env_mode)
    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS", env_hosts)
    did = "collector-tw-ptt-stock"
    default_host = get_connector_definition(did).allowed_host_patterns[0]
    engine.execute_command(_cmd(CommandType.CREATE, "ds-1", 1, definition_id=did, connector_id="conn-1",
                                connector_config={"public": {}}))
    engine.execute_command(_cmd(CommandType.VALIDATE, "ds-1", 2))
    engine.execute_command(_cmd(CommandType.CANARY, "ds-1", 3))
    return store, default_host


def test_egress_canary_fails_when_hosts_differ(tmp_path, monkeypatch):
    store, _ = _canary(tmp_path, monkeypatch, "allowlist", "other.example.test")
    res = store.get_latest_canary_result("ds-1")
    assert res.status == CanaryStatus.FAILED
    egress = next(s for s in res.stages if s.stage_name == CanaryStageName.EGRESS_POLICY_ADMITTED)
    assert egress.status == CanaryStageStatus.FAILED and "egress_policy_mismatch" in egress.error
    assert all(s.status != CanaryStageStatus.PASSED for s in res.stages if s.stage_name == CanaryStageName.PROVIDER_READ)
    assert store.get_latest_observed_snapshot("ds-1").canary_state == CanaryState.FAILED


def test_egress_canary_fails_in_deny_mode(tmp_path, monkeypatch):
    store, _ = _canary(tmp_path, monkeypatch, "deny", "")
    assert store.get_latest_canary_result("ds-1").status == CanaryStatus.FAILED


def test_egress_canary_passes_when_hosts_equal(tmp_path, monkeypatch):
    host = get_connector_definition("collector-tw-ptt-stock").allowed_host_patterns[0]
    store, _ = _canary(tmp_path, monkeypatch, "allowlist", host)
    assert store.get_latest_canary_result("ds-1").status == CanaryStatus.PASSED


# AC7 ------------------------------------------------------------------------------
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


def _status(last_run, status="ok", reason=None):
    return {"sources": {"collector-tw-ptt-stock": {"status": status, "last_run_at": last_run, "paused_reason": reason}}}


def test_status_healthy_paused_and_lagging():
    ok = observed_from_collector_status(_status("2026-11-10T08:00:00Z"), source_id="collector-tw-ptt-stock",
                                        cursor="2026-11-10T08:00:00Z#r", cadence_seconds=21600, now=NOW)
    assert ok["health_state"] == "healthy"
    paused = observed_from_collector_status(_status("2026-11-10T08:00:00Z", "paused", "http_429"),
                                            source_id="collector-tw-ptt-stock", cursor="2026-11-10T08:00:00Z#r", now=NOW)
    assert paused["health_state"] == "degraded" and "collector_source_paused:http_429" in paused["reasons"]
    lag = observed_from_collector_status(_status("2026-11-10T08:00:00Z"), source_id="collector-tw-ptt-stock",
                                         cursor="2026-11-01T08:00:00Z#r", now=NOW)
    assert lag["health_state"] == "degraded" and "cursor_lag_over_7_days" in lag["reasons"]
    edge = observed_from_collector_status(_status("2026-11-10T08:00:00Z"), source_id="collector-tw-ptt-stock",
                                          cursor="2026-11-04T09:00:00Z#r", now=NOW)
    assert edge["health_state"] == "healthy"


def test_readonly_threads_complete_metadata_requires_verified_boundary(tmp_path, monkeypatch):
    # Exact status metadata from the retained 20261113T043111 readonly proof.
    # Payload bytes are generated contract fixtures, not native Threads rows.
    source = "collector-tw-threads"
    run = "run-20261113T001922Z"
    finished = "2026-11-13T00:19:22Z"
    status = {"sources": {source: {"status": "complete", "paused_reason": None,
                                  "last_run_at": finished, "last_run_id": run}}}
    now = datetime(2026, 11, 13, 4, 25, 14, tzinfo=timezone.utc)
    cursor = finished + "#" + run
    observed = observed_from_collector_status(status, source_id=source, cursor=cursor,
                                             cadence_seconds=86400, now=now)
    assert observed["health_state"] == "degraded"
    assert "collector_complete_boundary_unverified" in observed["reasons"]
    files, entry, _ = make_bundle(source_id=source, run_id=run, date="2026-11-13", finished=finished)
    files["status.json"] = json.dumps(status).encode()
    import services.source_ingestion.connectors.collector_bundle as module
    real_observed = module.observed_from_collector_status
    monkeypatch.setattr(module, "observed_from_collector_status",
                        lambda *a, **kw: real_observed(*a, **{**kw, "now": now}))
    adapter = adapter_for(files, [entry], tmp_path, source_id=source)
    first = adapter.pull()
    assert len(first.records) == 2 and first.observed["health_state"] == "healthy"
    assert first.no_new_data is False


@pytest.mark.parametrize("change", ["no_proof", "partial_bundle", "incomplete_delivery", "partial_cursor",
                                   "wrong_cursor", "wrong_source", "missing_run", "wrong_run", "older_time",
                                   "newer_time", "missing_time", "stale", "future", "missing_cadence", "paused_reason"])
def test_complete_status_never_overrides_unverified_or_contradictory_evidence(tmp_path, change):
    from dataclasses import replace
    from services.source_ingestion.connectors.collector_bundle import verify_bundle

    files, entry, _ = make_bundle()
    bundle = verify_bundle(FakeTransport(files), expected_source_id=entry["source_id"], entry=entry)
    status = _status(entry["finished_at"], "complete")
    source = status["sources"][entry["source_id"]]
    source["last_run_id"] = entry["run_id"]
    kwargs = dict(verified_bundle=bundle, delivery_complete=True, cursor=bundle.cursor,
                  cadence_seconds=86400, now=datetime(2026, 11, 10, 3, tzinfo=timezone.utc))
    if change == "no_proof":
        kwargs["verified_bundle"] = None
    elif change == "partial_bundle":
        kwargs["verified_bundle"] = replace(bundle, manifest={**bundle.manifest, "status": "partial"})
    elif change == "incomplete_delivery":
        kwargs["delivery_complete"] = False
    elif change == "partial_cursor":
        kwargs["cursor"] += "|items=1"
    elif change == "wrong_cursor":
        kwargs["cursor"] = "2026-11-10T02:05:00Z#other"
    elif change == "wrong_source":
        kwargs["verified_bundle"] = replace(bundle, source_id="other")
    elif change == "missing_run":
        source.pop("last_run_id")
    elif change == "wrong_run":
        source["last_run_id"] = "other"
    elif change in {"older_time", "newer_time"}:
        source["last_run_at"] = "2026-11-10T02:04:59Z" if change == "older_time" else "2026-11-10T02:05:01Z"
    elif change == "missing_time":
        source.pop("last_run_at")
    elif change == "stale":
        kwargs["now"] += timedelta(days=3)
    elif change == "future":
        kwargs["now"] -= timedelta(hours=2)
    elif change == "missing_cadence":
        kwargs["cadence_seconds"] = None
    elif change == "paused_reason":
        source["paused_reason"] = "login_required"
    observed = observed_from_collector_status(status, source_id=entry["source_id"], **kwargs)
    assert observed["health_state"] == "degraded" and observed["reasons"]


def test_status_reflected_in_observed_state(tmp_path):
    engine, store = _engine(tmp_path)
    engine.execute_command(_cmd(CommandType.CREATE, "ds-1", 1, definition_id="collector-tw-ptt-stock",
                                connector_id="conn-1", connector_config={"public": {}}))
    obs = engine.record_collector_observation("ds-1", status_doc=_status("2026-11-10T08:00:00Z"),
                                              cursor="2026-11-01T08:00:00Z#r", now=NOW)
    assert obs.health_state == HealthState.DEGRADED
    assert store.get_latest_observed_snapshot("ds-1").freshness["cursor_lag_days"] > 7
    obs2 = engine.record_collector_observation("ds-1", status_doc=_status("2026-11-10T08:00:00Z"),
                                               cursor="2026-11-10T08:00:00Z#r", now=NOW)
    assert obs2.health_state == HealthState.HEALTHY


def test_pull_reads_status_into_observed(tmp_path):
    files, entry, _ = make_bundle()
    files["status.json"] = json.dumps(_status("2026-11-10T02:05:00Z", "paused", "login_redirect")).encode()
    res = adapter_for(files, [entry], tmp_path).pull()
    assert res.observed["health_state"] == "degraded"


def test_cursor_skips_already_consumed_bundles(tmp_path):
    f1, e1, _ = make_bundle(run_id="r1", finished="2026-11-10T02:05:00Z")
    f2, e2, _ = make_bundle(run_id="r2", finished="2026-11-10T03:05:00Z")
    adapter = adapter_for({**f1, **f2}, [e1, e2], tmp_path)
    first = adapter.pull()
    assert len(first.records) == 4
    assert len(adapter.pull(cursor=first.next_cursor).records) == 0
    assert len(adapter.pull(cursor="2026-11-10T02:05:00Z#r1").records) == 2


def _multi_symbol_bundle(tmp_path):
    files, entry, _ = make_bundle(source_id="collector-tw-cmoney-forum", run_id="cap1")
    base = "bundles/collector-tw-cmoney-forum/2026-11-10/cap1"
    rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].decode().splitlines()]
    for row in rows:
        row["symbols"] = ["1101.TW", "2317.TW", "2330.TW"]
        row["metrics"] = {"sentiment": "bullish"}
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    return files, entry


def test_capped_community_expansion_flushes_across_empty_cursor_pulls(tmp_path, monkeypatch):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    files, entry = _multi_symbol_bundle(tmp_path)
    files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    monkeypatch.setattr(
        CollectorBundleAdapter, "_instrument_authority",
        lambda self: {"1101": ("1101.TWSE",), "2317": ("2317.TWSE",), "2330": ("2330.TWSE",)},
    )
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    config = {
        "source_id": "collector-tw-cmoney-forum", "source_type": "social", "dataset": "tw_community_daily",
        "platform": "cmoney", "host": HOST, "max_records": 2,
    }
    adapter = CollectorBundleAdapter(connector_id="conn-cap", **{k: v for k, v in config.items() if k != "host"})
    seen: set[str] = set()
    fetch = {"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": config, "request": {}, "max_records": 2}
    raw_returned = False
    for _ in range(6):
        records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id="t")
        assert len(records) <= 2
        seen |= {r.metadata["symbol"] for r in records if r.content_ref.startswith("collector-feature://")}
        raw_returned = raw_returned or any(not r.content_ref.startswith("collector-feature://") for r in records)
        if raw_returned:
            break
    assert seen == {"1101.TWSE", "2317.TWSE", "2330.TWSE"}
    assert raw_returned
    assert adapter.pull(cursor=None, max_records=2).next_cursor is not None


def test_capped_macro_expansion_delivers_every_derived_field_across_pulls(tmp_path, monkeypatch):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    files, entry, _ = make_bundle(source_id="collector-tw-macro-ndc", run_id="mac1")
    base = "bundles/collector-tw-macro-ndc/2026-11-10/mac1"
    rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].decode().splitlines()]
    for row, period in zip(rows, ("2026-09-30", "2026-08-31")):
        row.update({"series_id": "NDC:6099:MONITORING_SCORE", "period_end": period, "value": 28.0,
                    "metrics": {"leading_index": 101.0, "coincident_index": 99.0}})
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    config = {"source_id": "collector-tw-macro-ndc", "source_type": "macro", "dataset": "tw_macro_series",
              "platform": "ndc", "max_records": 2}
    adapter = CollectorBundleAdapter(connector_id="conn-mac", **config)
    fetch = {"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": config, "request": {}, "max_records": 2}
    seen: set[tuple[str, str]] = set()
    raw_returned = False
    for _ in range(12):
        records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id="t")
        assert len(records) <= 2
        for r in records:
            if r.content_ref.startswith("collector-feature://"):
                nr = r.metadata["normalized_row"]
                seen.add((nr["field"], nr["event_time"]))
            else:
                raw_returned = True
        if raw_returned:
            break
    fields = {"monitoring_score", "leading_index", "coincident_index"}
    assert {f for f, _ in seen} == fields
    assert len(seen) == 6
    assert raw_returned


def test_unequal_public_cap_macro_emission_neither_loses_nor_duplicates_across_restarts(tmp_path, monkeypatch):
    """Adapter default cap (500) is larger than the public fetch cap (2): the public path must
    forward the fetch cap, so unreturned derived rows stay pending and emitted ones never repeat."""
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    files, entry, _ = make_bundle(source_id="collector-tw-macro-ndc", run_id="mac2")
    base = "bundles/collector-tw-macro-ndc/2026-11-10/mac2"
    rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].decode().splitlines()]
    for row, period in zip(rows, ("2026-09-30", "2026-08-31")):
        row.update({"series_id": "NDC:6099:MONITORING_SCORE", "period_end": period, "value": 28.0,
                    "metrics": {"leading_index": 101.0, "coincident_index": 99.0}})
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    config = {"source_id": "collector-tw-macro-ndc", "source_type": "macro", "dataset": "tw_macro_series",
              "platform": "ndc"}  # adapter max_records stays at its default (500)
    assert CollectorBundleAdapter(connector_id="conn-mac2", **config).max_records > 2
    fetch = {"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": config, "request": {}, "max_records": 2}
    emitted: list[tuple[str, str]] = []
    raw_returned = False
    for _ in range(12):  # a fresh adapter per tick models a process restart
        adapter = CollectorBundleAdapter(connector_id="conn-mac2", **config)
        records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id="t")
        assert len(records) <= 2
        for r in records:
            if r.content_ref.startswith("collector-feature://"):
                nr = r.metadata["normalized_row"]
                emitted.append((nr["field"], nr["event_time"]))
            else:
                raw_returned = True
        if raw_returned:
            break
    assert len(emitted) == len(set(emitted)), "already-emitted observation was duplicated"
    assert {f for f, _ in emitted} == {"monitoring_score", "leading_index", "coincident_index"}
    assert len(set(emitted)) == 6
    assert raw_returned


def test_unequal_public_cap_community_does_not_lose_unreturned_rows(tmp_path, monkeypatch):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    files, entry = _multi_symbol_bundle(tmp_path)
    files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    monkeypatch.setattr(
        CollectorBundleAdapter, "_instrument_authority",
        lambda self: {"1101": ("1101.TWSE",), "2317": ("2317.TWSE",), "2330": ("2330.TWSE",)},
    )
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    config = {"source_id": "collector-tw-cmoney-forum", "source_type": "social", "dataset": "tw_community_daily",
              "platform": "cmoney", "host": HOST}
    kw = {k: v for k, v in config.items() if k != "host"}
    fetch = {"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": config, "request": {}, "max_records": 2}
    seen: set[str] = set()
    raw_returned = False
    for _ in range(8):
        adapter = CollectorBundleAdapter(connector_id="conn-cap2", **kw)
        records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id="t")
        assert len(records) <= 2
        seen |= {r.metadata["symbol"] for r in records if r.content_ref.startswith("collector-feature://")}
        raw_returned = raw_returned or any(not r.content_ref.startswith("collector-feature://") for r in records)
        if raw_returned:
            break
    assert seen == {"1101.TWSE", "2317.TWSE", "2330.TWSE"}
    assert raw_returned


@pytest.mark.parametrize("source", ["collector-tw-ptt-stock", "collector-tw-threads"])
@pytest.mark.parametrize("symbols", [None, [], ["", "  "], "2330.TW", ["2330.TWSE", "6488.TWO"]])
def test_social_pull_without_bare_symbols_never_reads_price_authority(tmp_path, monkeypatch, source, symbols):
    from services.source_ingestion.connectors import collector_bundle as cb

    files, entry, _ = make_bundle(source_id=source)
    base = f"bundles/{source}/2026-11-10/run1"
    items = [json.loads(line) for line in files[f"{base}/items.jsonl"].decode().splitlines()]
    for item in items:
        item["symbols"] = symbols
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(item) for item in items).encode()

    def forbidden(*args, **kwargs):
        pytest.fail("social pull opened historical price authority without a bare ticker")

    monkeypatch.setattr(cb, "stored_instrument_authority", forbidden)
    def make():
        return adapter_for(files, [entry], tmp_path, source_id=source, dataset="tw_community_daily",
                           clock=lambda: datetime(2026, 11, 11, tzinfo=timezone.utc))
    with cb.deferred_collector_acknowledgement():
        result = make().pull()
    assert result.next_cursor == f"{entry['finished_at']}#run1"
    feature_symbols = {r.metadata["symbol"] for r in result.records
                       if r.content_ref.startswith("collector-feature://")}
    expected = {"2330.TWSE"} if symbols == "2330.TW" else (
        {"2330.TWSE", "6488.TPEX"} if symbols == ["2330.TWSE", "6488.TWO"] else set()
    )
    assert feature_symbols == expected
    assert result.feature_rejected == ()
    # Planning and failed persistence never acknowledge ledger/markers or cursor.
    assert not make()._community_ledger_path().exists()
    assert not make()._resume_cursor_path().exists()
    result.delivery.validate(result.records)
    result.delivery.acknowledge()
    boundary = cb.verify_bundle(make().transport, expected_source_id=source, entry=entry)
    assert make()._has_verified_boundary(boundary, persisted_only=True)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in raw_files(tmp_path)}
    # Fresh adapters model cold process state as well as subsequent empty ticks.
    for _ in range(2):
        with cb.deferred_collector_acknowledgement():
            empty = make().pull(cursor=result.next_cursor)
        assert empty.records == ()
        empty.delivery.validate(empty.records)
        empty.delivery.acknowledge()
    assert {p.relative_to(tmp_path): p.read_bytes() for p in raw_files(tmp_path)} == before
    if not symbols or symbols == ["", "  "]:
        assert not make()._community_ledger_path().exists()
        assert not make()._community_ledger_path().with_name("community_emitted.jsonl").exists()


def test_qualified_social_symbol_rejection_does_not_consult_authority(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.tests.test_feature_catalogue import _post

    monkeypatch.setattr(cb, "stored_instrument_authority", lambda *a: pytest.fail("price scan"))
    adapter = adapter_for({}, [], tmp_path, dataset="tw_community_daily")
    plan = adapter._plan_governed_features([_post(1, "2026-11-10", ["2330.BAD"])])
    assert not plan.rows and not plan.fresh_entries
    assert len(plan.rejected) == 1
    assert not adapter._community_ledger_path().exists()


def test_falsy_social_symbols_stay_empty_refusals_without_authority_scan(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.tests.test_feature_catalogue import _post

    monkeypatch.setattr(cb, "stored_instrument_authority", lambda *a: pytest.fail("price scan"))
    adapter = adapter_for({}, [], tmp_path, dataset="tw_community_daily")
    plan = adapter._plan_governed_features([_post(1, "2026-11-10", [None, False, 0, ""])])
    assert not plan.rows and not plan.fresh_entries
    assert sum("empty" in r["reason"] for r in plan.rejected) == 3  # None/False/0 refused, "" skipped


def test_empty_social_pull_still_flushes_persisted_ledger_after_day_close(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb

    files, entry, _ = make_bundle()
    base = "bundles/collector-tw-ptt-stock/2026-11-10/run1"
    items = [json.loads(line) for line in files[f"{base}/items.jsonl"].decode().splitlines()]
    for item in items:
        item["symbol"] = "2330.TW"
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(item) for item in items).encode()
    monkeypatch.setattr(cb, "stored_instrument_authority", lambda *a: pytest.fail("price scan"))
    early = adapter_for(files, [entry], tmp_path, dataset="tw_community_daily",
                        clock=lambda: datetime(2026, 11, 10, 3, tzinfo=timezone.utc))
    with cb.deferred_collector_acknowledgement():
        first = early.pull()
    first.delivery.validate(first.records)
    first.delivery.acknowledge()
    assert early._community_ledger_path().exists()
    assert not early._community_ledger_path().with_name("community_emitted.jsonl").exists()
    late = replace(early, clock=lambda: datetime(2026, 11, 11, tzinfo=timezone.utc))
    with cb.deferred_collector_acknowledgement():
        flushed = late.pull(cursor=first.next_cursor)
    features = [r.metadata["normalized_row"] for r in flushed.records]
    assert len(features) == 1
    assert features[0]["symbol"] == "2330.TWSE"
    assert features[0]["post_volume"] == 2
    flushed.delivery.validate(flushed.records)
    flushed.delivery.acknowledge()
    with cb.deferred_collector_acknowledgement():
        assert late.pull(cursor=first.next_cursor).records == ()


def test_bare_social_symbols_share_current_governed_evidence_and_refusals(tmp_path, monkeypatch):
    import gzip
    from services.source_ingestion.connectors import collector_bundle as cb

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    raw_root, market_root = tmp_path / "store", tmp_path / "market"
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(market_root))

    def write(root, name, symbols):
        path = root / "normalized/tw_price_daily/date=2026-11-10" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        opener = gzip.open if name.endswith(".gz") else Path.open
        with opener(path, "wt", encoding="utf-8") as handle:
            for symbol in symbols:
                handle.write(json.dumps({"metadata": {"normalized_row": {"symbol_canonical": symbol}}}) + "\n")
        return path

    write(raw_root, "a.jsonl", ["2330.TWSE", "1234.TWSE"])
    changed = write(market_root, "b.jsonl.gz", ["6488.TWO", "1234.TPEX"])
    expected = cb.stored_instrument_authority(raw_root, market_root)
    files, entry, _ = make_bundle()
    base = "bundles/collector-tw-ptt-stock/2026-11-10/run1"
    items = [json.loads(line) for line in files[f"{base}/items.jsonl"].decode().splitlines()]
    for item in items:
        item["symbols"] = ["2330", "6488", "1234", "9999", "1101.TW"]
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(item) for item in items).encode()
    adapter = adapter_for(files, [entry], tmp_path, dataset="tw_community_daily",
                          clock=lambda: datetime(2026, 11, 11, tzinfo=timezone.utc))
    bundle = cb.verify_bundle(adapter.transport, expected_source_id=adapter.source_id, entry=entry)
    records = tuple(adapter._record(bundle, row, trace_id="test") for row in bundle.items)
    original = CollectorBundleAdapter._instrument_authority
    snapshots = []

    def counted(self):
        snapshot = original(self)
        snapshots.append(snapshot)
        return snapshot

    monkeypatch.setattr(CollectorBundleAdapter, "_instrument_authority", counted)
    for _ in range(2):  # cold and warm, never reuse stale authority across requests
        plan = adapter._plan_governed_features(records)
        assert snapshots[-1] == expected
        assert {r["symbol"] for r in plan.rows} == {"2330.TWSE", "6488.TWO", "1101.TWSE"}
        assert sum("ambiguous" in r["reason"] for r in plan.rejected) == 2
        assert sum("no governed instrument" in r["reason"] for r in plan.rejected) == 2
    assert len(snapshots) == 2  # one complete authority snapshot per request, not per post/symbol
    write(market_root, changed.name, ["6488.TWO", "1234.TWSE", "9999.TWSE"])
    updated = adapter._plan_governed_features(records)
    assert {r["symbol"] for r in updated.rows} == {"2330.TWSE", "6488.TWO", "1234.TWSE", "9999.TWSE", "1101.TWSE"}
    changed.unlink()
    removed = adapter._plan_governed_features(records)
    assert {r["symbol"] for r in removed.rows} == {"2330.TWSE", "1234.TWSE", "1101.TWSE"}
    assert len(snapshots) == 4


def _two_bundles(source_id, *, macro=False):
    files, entries = {}, []
    for run_id, finished in (("cap-a", "2026-11-10T02:05:00Z"), ("cap-b", "2026-11-10T03:05:00Z")):
        f, e, _ = make_bundle(source_id=source_id, run_id=run_id, finished=finished)
        if macro:
            base = f"bundles/{source_id}/2026-11-10/{run_id}"
            rows = [json.loads(x) for x in f[f"{base}/items.jsonl"].decode().splitlines()]
            periods = ("2026-09-30", "2026-08-31") if run_id == "cap-a" else ("2026-07-31", "2026-06-30")
            for row, period in zip(rows, periods):
                row.update({"series_id": "NDC:6099:MONITORING_SCORE", "period_end": period, "value": 28.0,
                            "metrics": {"leading_index": 101.0, "coincident_index": 99.0}})
            f[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    return files, entries


def test_raw_only_bundle_larger_than_cap_makes_bounded_progress_across_bundles(tmp_path):
    files, entries = _two_bundles("collector-x")
    cursor, delivered = None, []
    for _ in range(10):
        adapter = adapter_for(files, entries, tmp_path, source_id="collector-x", source_type="news",
                              platform=None, publisher="cna")
        result = adapter.pull(cursor=cursor, max_records=1)
        assert len(result.records) <= 1
        delivered.extend(r.source_id for r in result.records)
        if result.next_cursor == cursor and not result.records:
            break
        cursor = result.next_cursor
    assert len(delivered) == 4
    assert cursor == "2026-11-10T03:05:00Z#cap-b"


def _public_sweep(config, fetch_extra, tmp_path, monkeypatch, files, rounds=40):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    fetch = {"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": config, "request": {},
             "max_records": 1, **fetch_extra}
    derived, raw = [], set()
    for _ in range(rounds):
        adapter = CollectorBundleAdapter(connector_id="conn-capx", **config)  # fresh adapter every call
        records = execute_provider_owned_adapter(connector=adapter.connector(), fetch=fetch, trace_id="t")
        assert len(records) <= 1
        for r in records:
            if r.content_ref.startswith("collector-feature://"):
                nr = r.metadata["normalized_row"]
                derived.append((nr["field"], nr["event_time"]))
            else:
                raw.add(r.metadata["raw_uri"])
    return derived, raw


def test_public_cap_below_bundle_size_macro_progresses_across_bundles_and_fresh_adapters(tmp_path, monkeypatch):
    files, _ = _two_bundles("collector-tw-macro-ndc", macro=True)
    config = {"source_id": "collector-tw-macro-ndc", "source_type": "macro", "dataset": "tw_macro_series",
              "platform": "ndc"}
    derived, raw = _public_sweep(config, {}, tmp_path, monkeypatch, files)
    assert len(derived) == len(set(derived)), "derived observation duplicated"
    assert len(set(derived)) == 12, "every item of every bundle must yield its derived rows"
    assert {f for f, _ in derived} == {"monitoring_score", "leading_index", "coincident_index"}
    assert len(raw) == 4, "raw evidence starved behind a bundle larger than the public cap"
    manifests = list((tmp_path / "raw_store" / "raw").rglob("manifest.json"))
    assert len(manifests) == 2


def test_public_cap_raw_only_reaches_every_item_and_bundle_across_fresh_adapters(tmp_path, monkeypatch):
    files, _ = _two_bundles("collector-x")
    config = {"source_id": "collector-x", "source_type": "news", "publisher": "cna"}
    _, raw = _public_sweep(config, {}, tmp_path, monkeypatch, files, rounds=12)
    assert len(raw) == 4
    assert len(list((tmp_path / "raw_store" / "raw").rglob("manifest.json"))) == 2


# COLLECTOR-HOSTED-ADMISSION-20261112: two-year price history is point-in-time per row ----------------
def _market_files(source_id, rows):
    files, entry, _ = make_bundle(source_id=source_id, attribution="TWSE")
    base = f"bundles/{source_id}/{entry['date']}/{entry['run_id']}"
    items = [
        {"id": item_id, "url": f"https://example.test/{item_id}", "fetched_at": FETCHED, **row}
        for item_id, row in zip(("a", "b"), rows)
    ]
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in items).encode()
    return files, entry


_TWSE_ROW = {"symbol": "2330", "security_name": "台積電", "exchange": "TWSE", "dataset": "tw_price_daily",
             "open": 940.0, "high": 955.0, "low": 938.0, "close": 950.0, "volume_shares": 20000000, "transactions": 12000}


@pytest.mark.parametrize(
    "source_id,dataset,expected_time",
    [
        ("collector-tw-twse-price-history", "tw_price_daily", "T06:30:00Z"),
        ("collector-tw-tpex-price-history", "tw_price_daily", "T06:30:00Z"),
        ("collector-tw-twse-t86", "tw_institutional_flow", "T08:30:00Z"),
    ],
)
def test_backfilled_market_rows_use_their_own_trade_date_as_event_time(tmp_path, source_id, dataset, expected_time):
    rows = [{**_TWSE_ROW, "dataset": dataset, "trade_date": "2024-11-12"},
            {**_TWSE_ROW, "dataset": dataset, "trade_date": "2025-03-04"}]
    files, entry = _market_files(source_id, rows)
    adapter = adapter_for(files, [entry], tmp_path, source_id=source_id, source_type="market", platform=None,
                          attribution_required=True, dataset=dataset)
    records = adapter.pull().records
    # Fetched in 2026, but each row is event-dated by its own trade date.
    assert [r.metadata["event_time"] for r in records] == ["2024-11-12" + expected_time, "2025-03-04" + expected_time]
    assert all(r.metadata["pit"]["validated"] for r in records)
    if dataset == "tw_price_daily":
        # An official price is available from its publication; the fetch time is kept under its own name.
        assert all(r.metadata["available_time"] == r.metadata["event_time"] for r in records)
        assert all(r.metadata["collector_capture_time"] == FETCHED for r in records)
    else:
        # T86 with block trades is produced at 20:00 Taipei (TWSE e-shop), later than the collector's 16:30 label.
        assert [r.metadata["available_time"] for r in records] == ["2024-11-12T12:00:00Z", "2025-03-04T12:00:00Z"]
        assert all(r.metadata["collector_capture_time"] == FETCHED for r in records)
    assert [r.metadata["trade_date"] for r in records] == ["2024-11-12", "2025-03-04"]


def test_market_row_published_on_another_date_than_its_trade_date_is_rejected(tmp_path):
    rows = [{**_TWSE_ROW, "trade_date": "2024-11-12", "published_at": "2026-11-10T06:30:00Z"}, {**_TWSE_ROW, "trade_date": "2024-11-13"}]
    files, entry = _market_files("collector-tw-twse-price-history", rows)
    adapter = adapter_for(files, [entry], tmp_path, source_id="collector-tw-twse-price-history", source_type="market",
                          platform=None, attribution_required=True, dataset="tw_price_daily")
    with pytest.raises(SourceEvidenceError, match="trade_date"):
        adapter.pull()
    assert raw_files(tmp_path) == []


def test_collector_history_rows_agree_with_official_tw_price_daily_and_leave_it_unchanged(tmp_path):
    from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
    from services.source_ingestion.tests.test_taiwan_official_connectors import TWSE_PRICE_HISTORY_PAYLOAD

    official = TaiwanOfficialMarketDatasetAdapter(max_records=10).records_from_price_history_payload(
        "2330.TWSE", "TWSE", TWSE_PRICE_HISTORY_PAYLOAD,
        api_endpoint="bundle://collector-tw-twse-price-history?date=20260601&symbol=2330", trace_id="official",
    )
    before = [r.to_dict() for r in official]
    truth = official[0].metadata["normalized_row"]  # 2330.TWSE 2026-06-09

    rows = [{**_TWSE_ROW, "trade_date": truth["date"]}, {**_TWSE_ROW, "trade_date": "2024-11-12", "close": 900.0}]
    files, entry = _market_files("collector-tw-twse-price-history", rows)
    adapter = adapter_for(files, [entry], tmp_path, source_id="collector-tw-twse-price-history", source_type="market",
                          platform=None, attribution_required=True, dataset="tw_price_daily")
    collector = adapter.pull().records

    same_day = next(r for r in collector if r.metadata["trade_date"] == truth["date"])
    row = same_day.metadata["normalized_row"]
    assert (row["symbol"], row["trade_date"]) == (truth["symbol"], truth["date"])
    for collector_key, official_key in (("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"),
                                        ("volume_shares", "volume"), ("transactions", "transactions")):
        assert row[collector_key] == truth[official_key], collector_key
    # The collector copy is a separate lineage, not an official record, and official truth is untouched.
    assert same_day.connector_id != official[0].connector_id
    assert same_day.source_id.startswith("collector:collector-tw-twse-price-history:")
    assert not same_day.source_id.startswith("tw-official:")
    assert [r.to_dict() for r in official] == before


# COLLECTOR-HOSTED-ADMISSION-20261112: per-pull verification work is bounded by the cap ----------------
class _CountingTransport(FakeTransport):
    def __init__(self, files):
        super().__init__(files)
        self.reads: list[str] = []

    def read(self, relative_path, *, max_bytes):
        self.reads.append(relative_path)
        return super().read(relative_path, max_bytes=max_bytes)


def _day_bundle(source_id, run_no, n_rows, dataset="tw_price_daily"):
    day = f"2024-11-{run_no:02d}"
    run_id = f"run{run_no}"
    finished = f"2026-11-10T02:{run_no:02d}:00Z"
    manifest_items, rows, raw = [], [], {}
    for i in range(n_rows):
        body = f"<r>{run_no}-{i}</r>".encode()
        sha = hashlib.sha256(body).hexdigest()
        item_id = f"i{i}"
        manifest_items.append({"item_id": item_id, "url": f"https://example.test/{run_no}/{i}", "http_status": 200,
                               "content_sha256": sha, "raw_path": f"raw/{sha}.html", "bytes": len(body)})
        rows.append({"id": item_id, "url": f"https://example.test/{run_no}/{i}", "fetched_at": FETCHED,
                     **{**_TWSE_ROW, "dataset": dataset, "symbol": f"{1000 + i}", "trade_date": day}})
        raw[sha] = body
    manifest = {"schema_version": "collector_bundle.v1", "source_id": source_id, "run_id": run_id,
                "collector_version": "1.0.0", "started_at": "2026-11-10T02:00:00Z", "finished_at": finished,
                "fetch_policy_hash": "fph", "robots_decision": "allowed", "terms_ref": "https://example.test/terms",
                "attribution": "TWSE", "items": manifest_items, "status": "complete",
                "bundle_sha256": compute_bundle_sha256([m["content_sha256"] for m in manifest_items])}
    base = f"bundles/{source_id}/{day}/{run_id}"
    files = {f"{base}/manifest.json": json.dumps(manifest).encode(),
             f"{base}/items.jsonl": "\n".join(json.dumps(r) for r in rows).encode()}
    for sha, body in raw.items():
        files[f"{base}/raw/{sha}.html"] = body
    return files, {"source_id": source_id, "date": day, "run_id": run_id, "finished_at": finished}


def test_multi_bundle_history_pull_reads_only_what_the_cap_can_return(tmp_path):
    source_id = "collector-tw-twse-price-history"
    files, entries = {}, []
    for n in (1, 2, 3):
        f, e = _day_bundle(source_id, n, 600)
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    transport = _CountingTransport(files)

    def make():
        return CollectorBundleAdapter(
            connector_id="conn-x", raw_root=str(tmp_path / "store"), transport=transport, host=HOST,
            source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
            max_records=500,
        )

    cursor, seen, max_raw_reads = None, [], 0
    for _ in range(6):
        transport.reads.clear()
        result = make().pull(cursor=cursor)
        raw_reads = [r for r in transport.reads if "/raw/" in r]
        max_raw_reads = max(max_raw_reads, len(raw_reads))
        assert len(raw_reads) <= 500 and len(transport.reads) <= 500 + 8
        seen.extend((r.metadata["trade_date"], r.metadata["event_time"]) for r in result.records)
        cursor = result.next_cursor
        if result.complete:
            break
    # Every one of the 1800 rows is delivered exactly once, event-dated by its own trade date,
    # while no single pull read more than the cap's worth of raw files.
    assert len(seen) == 1800 and len(set(seen)) == 3
    assert max_raw_reads <= 500
    # A tampered raw file beyond the first window is still caught when its window is reached.
    bad = dict(files)
    key = next(k for k in bad if "/run3/raw/" in k)
    bad[key] = b"tampered"
    t2 = _CountingTransport(bad)
    adapter = CollectorBundleAdapter(
        connector_id="conn-y", raw_root=str(tmp_path / "store2"), transport=t2, host=HOST,
        source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily", max_records=500)
    cursor = None
    with pytest.raises(SourceEvidenceError):
        for _ in range(6):
            r = adapter.pull(cursor=cursor)
            cursor = r.next_cursor


# TW-SAME-DAY-CLOSE-VIA-COLLECTOR-20261112: newest trading day is delivered ahead of the backfill sweep ----
def _priority_setup(tmp_path, *, priority=True):
    source_id = "collector-tw-twse-price-history"
    files, entries = {}, []
    for n in (1, 2, 3):  # run3 = newest trade date (2024-11-03); the sweep is oldest-first
        f, e = _day_bundle(source_id, n, 600)
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()

    def make():
        return CollectorBundleAdapter(
            connector_id="conn-p", raw_root=str(tmp_path / "store"), transport=FakeTransport(files), host=HOST,
            source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
            max_records=1000, cadence_seconds=1800 if priority else 86400,
        )
    return make


def test_newest_trade_date_is_delivered_first_even_when_backfill_is_pending(tmp_path):
    make = _priority_setup(tmp_path)
    first = make().pull()
    # newest session first; the remaining cap goes to the oldest-first sweep
    assert {r.metadata["trade_date"] for r in first.records[:600]} == {"2024-11-03"}
    assert {r.metadata["trade_date"] for r in first.records[600:]} == {"2024-11-01"}
    close = first.records[0].metadata["collector_close"]
    assert close["provisional"] is True and close["official"] is False
    assert close["collector_source_id"] == "collector-tw-twse-price-history"
    assert close["exchange_endpoint"].startswith("https://") and len(close["bundle_sha256"]) == 64
    assert first.priority_key and first.priority_done


def test_priority_not_redelivered_after_save_and_sweep_continues(tmp_path):
    make = _priority_setup(tmp_path)
    adapter = make()
    first = adapter.pull(cursor=adapter.load_resume_cursor())
    adapter.save_resume_cursor(first)
    second_adapter = make()
    second = second_adapter.pull(cursor=second_adapter.load_resume_cursor())
    dates = [r.metadata["trade_date"] for r in second.records]
    assert second.priority_key is None  # nothing new to prioritise; the ordinary sweep runs
    assert dates and dates[0] == "2024-11-01"


def test_priority_disabled_keeps_oldest_first_cursor_order(tmp_path):
    make = _priority_setup(tmp_path, priority=False)
    result = make().pull()
    assert result.priority_key is None
    assert result.records[0].metadata["trade_date"] == "2024-11-01"


def test_definitions_pull_price_history_every_30_minutes():
    from services.source_ingestion.connector_definitions import DEPLOYED_CONNECTOR_DEFINITIONS
    defs = {d.definition_id: d for d in DEPLOYED_CONNECTOR_DEFINITIONS}
    for sid in ("collector-tw-twse-price-history", "collector-tw-tpex-price-history"):
        meta = defs[sid].metadata["collector"]
        assert meta["cadence_seconds"] <= 1800
    assert defs["collector-tw-twse-t86"].metadata["collector"]["cadence_seconds"] == 86400


def _oversized_files(source_id):
    files, entries = {}, []
    for n, size in ((1, 600), (2, 1500)):  # run2 = newest day, larger than max_records
        f, e = _day_bundle(source_id, n, size)
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    return files


def test_oversized_newest_day_is_delivered_in_bounded_batches_without_exceeding_cap(tmp_path):
    source_id = "collector-tw-twse-price-history"
    files = _oversized_files(source_id)

    def make():
        return CollectorBundleAdapter(
            connector_id="conn-big", raw_root=str(tmp_path / "store"), transport=FakeTransport(files), host=HOST,
            source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
            max_records=1000, cadence_seconds=600,
        )

    adapter = make()
    first = adapter.pull(cursor=adapter.load_resume_cursor())
    assert len(first.records) == 1000 and not first.priority_done and first.priority_delivered == 1000
    assert {r.metadata["trade_date"] for r in first.records} == {"2024-11-02"}
    adapter.save_resume_cursor(first)
    adapter = make()
    second = adapter.pull(cursor=adapter.load_resume_cursor())
    assert len(second.records) <= 1000 and second.priority_done
    newest = [r for r in second.records if r.metadata["trade_date"] == "2024-11-02"]
    assert len(newest) == 500
    assert {r.source_id for r in newest}.isdisjoint({r.source_id for r in first.records})


def test_pull_honors_a_caller_cap_of_one_for_priority_bundles(tmp_path):
    source_id = "collector-tw-twse-price-history"
    adapter = CollectorBundleAdapter(
        connector_id="conn-cap1", raw_root=str(tmp_path / "store"),
        transport=FakeTransport(_oversized_files(source_id)), host=HOST,
        source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
        max_records=1000, cadence_seconds=600,
    )
    result = adapter.pull(max_records=1)
    assert len(result.records) == 1 and result.priority_delivered == 1 and not result.priority_done


def test_public_path_never_exceeds_fetch_max_records_and_acks_accurately(tmp_path, monkeypatch):
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    source_id = "collector-tw-twse-price-history"
    files = _oversized_files(source_id)
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(files))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    config = {"source_id": source_id, "source_type": "market", "attribution_required": True,
              "dataset": "tw_price_daily", "cadence_seconds": 600, "host": HOST, "max_records": 1000}
    fetch = {"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": config, "request": {}, "max_records": 1000}
    first = execute_provider_owned_adapter(
        connector=CollectorBundleAdapter(connector_id="conn-pub", **config).connector(), fetch=fetch, trace_id="t"
    )
    assert len(first) == 1000
    assert {r.metadata["trade_date"] for r in first} == {"2024-11-02"}
    fetch["max_records"] = 1
    config["max_records"] = 1
    one = execute_provider_owned_adapter(
        connector=CollectorBundleAdapter(connector_id="conn-pub1", **config).connector(), fetch=fetch, trace_id="t"
    )
    assert len(one) == 1


# COLLECTOR-NEWS-PUBLISHED-AT-20261113 ---------------------------------------------
def _news_with_published(tmp_path, literal):
    files, entry, _ = make_bundle(source_id="collector-x")
    key = next(k for k in files if k.endswith("items.jsonl"))
    rows = [json.loads(line) for line in files[key].decode().splitlines()]
    for r in rows:
        r["published_at"] = literal
    files[key] = "\n".join(json.dumps(r) for r in rows).encode()
    return adapter_for(files, [entry], tmp_path, source_id="collector-x", source_type="news",
                       platform=None, publisher="cna")


@pytest.mark.parametrize("literal", ["Tue, 10 Nov 2026 01:00:00 GMT", "2026-11-10T01:00:00Z",
                                     "Tue, 10 Nov 2026 09:00:00 +0800"])
def test_rss_rfc2822_and_iso_published_at_keep_the_same_instant(tmp_path, literal):
    records = _news_with_published(tmp_path, literal).pull().records
    assert {r.metadata["published_at"] for r in records} == {"2026-11-10T01:00:00Z"}


@pytest.mark.parametrize("literal", ["Tue, 10 Nov 2026 01:00:00", "Tue, 10 Nov 2026 01:00:00 -0000",
                                     "yesterday"])
def test_rss_published_at_without_provable_timezone_or_malformed_still_fails(tmp_path, literal):
    adapter = _news_with_published(tmp_path, literal)
    with pytest.raises(SourceEvidenceError, match="ISO-8601"):
        adapter.pull()
    assert raw_files(tmp_path) == []


def test_rss_rfc2822_replay_is_stable_and_hash_mismatch_still_rejected(tmp_path):
    literal = "Tue, 10 Nov 2026 01:00:00 GMT"
    first = _news_with_published(tmp_path / "a", literal).pull().records
    again = _news_with_published(tmp_path / "b", literal).pull().records
    assert [r.metadata["content_hash"] for r in first] == [r.metadata["content_hash"] for r in again]
    files, entry, _ = make_bundle(source_id="collector-x")
    files[next(k for k in files if "/raw/" in k)] = b"tampered"
    with pytest.raises(SourceEvidenceError):
        adapter_for(files, [entry], tmp_path / "c", source_id="collector-x", source_type="news",
                    platform=None, publisher="cna").pull()


def test_rss_published_after_fetch_time_keeps_pit_failure(tmp_path):
    # the exact retained literal is later than this bundle's fetched_at: no time substitution
    adapter = _news_with_published(tmp_path, "Wed, 11 Nov 2026 04:37:00 GMT")
    result = adapter.pull()  # rejected per item, never stored, no time substitution
    assert all("available_time must be >= event_time" in r["detail"] for r in result.observed["rejected_items"])
    assert result.observed["rejected_item_count"] >= 1
    assert not [r for r in result.records if r.metadata["event_time"] > r.metadata["available_time"]]


_BAD_RFC2822 = ["Tue, 10 Nov 2026 01:00:00 +080", "Tue, 10 Nov 2026 01:00:00 +1260",
                "Tue, 10 Nov 2026 01:00:00 GMT trailing", "Tue, 10 Nov 2026 01:00:00 EST",
                "Wed, 10 Nov 2026 01:00:00 GMT", "Tue, 31 Nov 2026 01:00:00 GMT"]


@pytest.mark.parametrize("literal", _BAD_RFC2822)
def test_rss_malformed_or_contradictory_rfc2822_is_rejected_by_verified_reader(tmp_path, literal):
    adapter = _news_with_published(tmp_path, literal)
    with pytest.raises(SourceEvidenceError, match="ISO-8601"):
        adapter.pull()
    assert raw_files(tmp_path) == []


def _recorded_rss_bundle(literal, fetched="2026-11-11T05:00:00Z", raw_tamper=False):
    item_id = "news-cna-202611110105-aspx"
    body = (f"<item><guid>{item_id}</guid><title>t</title><link>https://x.test/{item_id}</link>"
            f"<pubDate>{literal}</pubDate></item>").encode()
    sha = hashlib.sha256(body).hexdigest()
    src, run, date = "collector-news-rss", "run1", "2026-11-11"
    manifest = {
        "schema_version": "collector_bundle.v1", "source_id": src, "run_id": run, "collector_version": "1.0.0",
        "started_at": "2026-11-11T04:59:00Z", "finished_at": fetched, "fetch_policy_hash": "fph",
        "robots_decision": "allowed", "terms_ref": "https://example.test/terms", "status": "complete",
        "items": [{"item_id": item_id, "url": f"https://x.test/{item_id}", "http_status": 200,
                   "content_sha256": sha, "raw_path": f"raw/{sha}.xml", "bytes": len(body)}],
        "bundle_sha256": compute_bundle_sha256([sha]),
    }
    row = {"id": item_id, "url": f"https://x.test/{item_id}", "fetched_at": fetched, "published_at": literal,
           "text": "t", "lang": "zh-TW", "hashed_author": "hmac-abc", "metrics": {}, "title": "t"}
    base = f"bundles/{src}/{date}/{run}"
    files = {f"{base}/manifest.json": json.dumps(manifest).encode(), f"{base}/items.jsonl": json.dumps(row).encode(),
             f"{base}/raw/{sha}.xml": b"tampered" if raw_tamper else body}
    return files, {"source_id": src, "date": date, "run_id": run, "finished_at": fetched}


def _pull_rss(tmp_path, literal, **kw):
    files, entry = _recorded_rss_bundle(literal, **kw)
    return adapter_for(files, [entry], tmp_path, source_id="collector-news-rss", source_type="news",
                       platform=None, publisher="cna").pull()


def test_recorded_rss_bundle_exact_literal_and_equivalent_iso_yield_same_instant_and_hash(tmp_path):
    exact = _pull_rss(tmp_path / "a", "Wed, 11 Nov 2026 04:37:00 GMT").records
    iso = _pull_rss(tmp_path / "b", "2026-11-11T04:37:00Z").records
    assert {r.metadata["published_at"] for r in exact} == {"2026-11-11T04:37:00Z"}
    assert {r.metadata["published_at"] for r in iso} == {"2026-11-11T04:37:00Z"}
    assert exact[0].metadata["content_hash"] == "sha256:" + hashlib.sha256(
        b"<item><guid>news-cna-202611110105-aspx</guid><title>t</title>"
        b"<link>https://x.test/news-cna-202611110105-aspx</link>"
        b"<pubDate>Wed, 11 Nov 2026 04:37:00 GMT</pubDate></item>").hexdigest()
    replay = _pull_rss(tmp_path / "c", "Wed, 11 Nov 2026 04:37:00 GMT").records
    assert replay[0].metadata["content_hash"] == exact[0].metadata["content_hash"]


def test_recorded_rss_bundle_negatives_future_time_order_and_hash(tmp_path):
    future = _pull_rss(tmp_path / "f", "Wed, 11 Nov 2026 04:37:00 GMT", fetched="2026-11-11T04:00:00Z")
    assert future.observed["rejected_item_count"] >= 1
    assert all("available_time must be >= event_time" in r["detail"] for r in future.observed["rejected_items"])
    with pytest.raises(SourceEvidenceError, match="ISO-8601"):
        _pull_rss(tmp_path / "n", "Wed, 11 Nov 2026 04:37:00")
    with pytest.raises(SourceEvidenceError):
        _pull_rss(tmp_path / "h", "Wed, 11 Nov 2026 04:37:00 GMT", raw_tamper=True)


# Exact NATIVE bytes (not generated): private evidence pack extracted by the operator; set
# PANTHEON_NATIVE_RSS_PACK_DIR to the extraction dir. Skipped when absent (pack is not in the repo).
_NATIVE_PACK = os.environ.get("PANTHEON_NATIVE_RSS_PACK_DIR")
_NATIVE_RUN = "bundles/collector-news-rss/2026-11-11/run-20261111T044920Z"


@pytest.mark.skipif(not _NATIVE_PACK, reason="private native RSS pack not provided")
def test_native_recorded_rss_bundle_exact_bytes_replay_through_verified_reader(tmp_path):
    root = Path(_NATIVE_PACK)
    files = {str(p.relative_to(root)): p.read_bytes() for p in (root / _NATIVE_RUN).rglob("*") if p.is_file()}
    entry = {"source_id": "collector-news-rss", "date": "2026-11-11", "run_id": "run-20261111T044920Z",
             "finished_at": "2026-11-11T04:49:20Z"}
    native_row = next(json.loads(l) for l in files[f"{_NATIVE_RUN}/items.jsonl"].decode().splitlines()
                      if json.loads(l)["id"] == "news-cna-202611110105-aspx")
    assert native_row["published_at"] == "Wed, 11 Nov 2026 04:37:00 GMT"  # exact retained literal
    res = adapter_for(files, [entry], tmp_path, source_id="collector-news-rss", source_type="news",
                      platform=None, publisher="cna").pull()
    manifest = json.loads(files[f"{_NATIVE_RUN}/manifest.json"])
    native_sha = next(i["content_sha256"] for i in manifest["items"] if i["item_id"] == "news-cna-202611110105-aspx")
    rec = next(r for r in res.records if r.metadata["content_hash"] == "sha256:" + native_sha)
    assert rec.metadata["collector"]["bundle_sha256"] == "d31fa3480140d40c59d6f54481dce8f17f15e128a173985abfd3179022800c2e"
    assert rec.metadata["available_time"] == "2026-11-11T04:49:20Z"
    assert rec.metadata["published_at"] == "2026-11-11T04:37:00Z"
    assert len(res.records) == 20


# Steady request bound: whole-pull raw read budget ---------------------------------
class _SlowTransport(_CountingTransport):
    """Every raw read costs `cost` fake seconds on a deterministic clock (no sleeping)."""

    def __init__(self, files, clock, cost):
        super().__init__(files)
        self.clock, self.cost = clock, cost

    def read(self, relative_path, *, max_bytes):
        if "/raw/" in relative_path:
            self.clock[0] += self.cost
        return super().read(relative_path, max_bytes=max_bytes)


def _slow_setup(tmp_path, monkeypatch, *, n_rows=12, cost=5.0, budget=15.0, tamper_index=None):
    from types import SimpleNamespace

    import services.source_ingestion.connectors.collector_bundle as cb

    clock = [0.0]
    monkeypatch.setattr(cb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    source_id = "collector-tw-twse-price-history"
    files, entry = _day_bundle(source_id, 1, n_rows)
    if tamper_index is not None:
        key = sorted(k for k in files if "/raw/" in k)[tamper_index]
        files[key] = b"tampered"
    files["bundles/index.json"] = json.dumps({"bundles": [entry]}).encode()
    transport = _SlowTransport(files, clock, cost)

    def make():
        return CollectorBundleAdapter(
            connector_id="conn-x", raw_root=str(tmp_path / "store"), transport=transport, host=HOST,
            source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
            max_records=500, read_budget_seconds=budget, history_raw_read_concurrency=1,
        )

    return make, transport, clock


def test_slow_reads_stop_at_budget_and_resume_without_loss_or_duplicates(tmp_path, monkeypatch):
    make, transport, clock = _slow_setup(tmp_path, monkeypatch)
    cursor, delivered, per_pull_elapsed, completes = None, [], [], []
    for _ in range(10):
        start, transport.reads = clock[0], []
        result = make().pull(cursor=cursor)
        per_pull_elapsed.append(clock[0] - start)
        delivered.extend(r.source_id for r in result.records)
        completes.append(result.complete)
        cursor = result.next_cursor
        if result.complete:
            break
        # a budget-cut pull never claims completion and keeps a partial cursor
        assert "|items=" in cursor
    # 12 rows at 5s each under a 15s budget: bounded slices (<= budget + one read), then complete.
    assert max(per_pull_elapsed) <= 15.0 + 5.0
    assert completes[:-1] == [False] * (len(completes) - 1) and completes[-1] is True
    assert len(delivered) == 12 and len(set(delivered)) == 12


def test_budget_never_starves_a_pull_even_when_one_read_exceeds_it(tmp_path, monkeypatch):
    make, _, _ = _slow_setup(tmp_path, monkeypatch, cost=30.0, budget=1.0, n_rows=3)
    cursor, total = None, 0
    for _ in range(5):
        result = make().pull(cursor=cursor)
        assert len(result.records) >= 1
        total += len(result.records)
        cursor = result.next_cursor
        if result.complete:
            break
    assert total == 3 and result.complete


def test_budget_cut_slice_still_fails_on_tampered_raw_in_later_slice(tmp_path, monkeypatch):
    make, _, _ = _slow_setup(tmp_path, monkeypatch, tamper_index=7)
    cursor = None
    with pytest.raises(SourceEvidenceError, match="hash mismatch"):
        for _ in range(10):
            cursor = make().pull(cursor=cursor).next_cursor


def test_no_budget_keeps_single_full_window(tmp_path, monkeypatch):
    make, transport, _ = _slow_setup(tmp_path, monkeypatch)
    adapter = make()
    object.__setattr__(adapter, "read_budget_seconds", None)
    result = adapter.pull()
    assert len(result.records) == 12 and result.complete


# Reviewer counterexamples: one operation budget across bundles, priority path, read timeout ----
def _singleton_bundles(tmp_path, monkeypatch, *, count=12, cost=5.0, cadence=0):
    from types import SimpleNamespace

    import services.source_ingestion.connectors.collector_bundle as cb

    clock = [0.0]
    monkeypatch.setattr(cb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    source_id = "collector-tw-twse-price-history"
    files, entries = {}, []
    for n in range(1, count + 1):
        f, e = _day_bundle(source_id, n, 1)
        files.update(f)
        entries.append(e)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    transport = _SlowTransport(files, clock, cost)

    def make():
        return CollectorBundleAdapter(
            connector_id="conn-y", raw_root=str(tmp_path / "store"), transport=transport, host=HOST,
            source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
            max_records=500, cadence_seconds=cadence,
        )

    return make, clock


@pytest.mark.parametrize("cadence", [0, 1800])
def test_many_singleton_bundles_stay_within_budget_and_drain_without_loss(tmp_path, monkeypatch, cadence):
    make, clock = _singleton_bundles(tmp_path, monkeypatch, cadence=cadence)
    cursor, seen, elapsed = None, [], []
    for _ in range(20):
        start = clock[0]
        result = make().pull(cursor=cursor)
        elapsed.append(clock[0] - start)
        seen.extend(r.source_id for r in result.records)
        cursor = result.next_cursor
        if result.complete:
            break
        assert not result.complete
    assert max(elapsed) <= 15.0 + 5.0 and len(elapsed) > 1
    # priority-latest replays (idempotent, state saved by the persistence owner) may repeat ids
    assert result.complete and len(set(seen)) == 12 and (cadence or len(seen) == 12)


def test_http_read_timeout_is_capped_by_remaining_operation_budget(monkeypatch):
    from types import SimpleNamespace

    import services.source_ingestion.connectors.collector_bundle as cb

    clock, timeouts = [100.0], []
    monkeypatch.setattr(cb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setenv(cb.COLLECTOR_BUNDLE_TOKEN_ENV, "tok")

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(request, *, caller, timeout, **_kw):
        timeouts.append(timeout)
        return _Resp()

    monkeypatch.setattr(cb, "open_external_url", fake_open)
    monkeypatch.setattr(cb, "read_bounded_response", lambda r, max_bytes: b"{}")
    transport = cb.HttpBundleTransport(host=HOST)
    with cb.operation_deadline(15.0):
        transport.read("a", max_bytes=10)
        clock[0] += 14.0
        transport.read("b", max_bytes=10)  # 1s left: must not get the full 20s
        clock[0] += 5.0
        transport.read("c", max_bytes=10)  # budget spent: 1s floor
    transport.read("d", max_bytes=10)  # outside an operation: unchanged
    assert timeouts == [15.0, 1.0, 1.0, 20.0]


def test_body_stream_stops_at_operation_deadline_not_returned_as_data(monkeypatch):
    """Slow-drip body: four 10s chunks under a 15s budget must fail, never return data."""
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.connectors.bounded_reader import read_bounded_response

    now = [0.0]
    monkeypatch.setattr(cb.time, "monotonic", lambda: now[0])

    class _Slow:
        headers: dict = {}

        def read(self, _n):
            now[0] += 10.0
            return b"x"

    with pytest.raises(TimeoutError):
        read_bounded_response(cb._DeadlineBody(_Slow(), 15.0), max_bytes=100)
    assert now[0] <= 20.0


def test_request_scope_deadline_is_shared_across_serial_pulls(monkeypatch):
    """A request-level deadline is not reset by each pull's own read budget."""
    from services.source_ingestion.connectors import collector_bundle as cb

    now = [100.0]
    monkeypatch.setattr(cb.time, "monotonic", lambda: now[0])
    seen = []
    adapter = cb.CollectorBundleAdapter.__new__(cb.CollectorBundleAdapter)
    object.__setattr__(adapter, "read_budget_seconds", 15.0)
    monkeypatch.setattr(
        cb.CollectorBundleAdapter, "_pull_bounded",
        lambda self, **kw: (seen.append(cb._OP_DEADLINE.get()), now.__setitem__(0, now[0] + 10.0)),
    )
    with cb.operation_deadline(15.0):
        adapter.pull()
        adapter.pull()
    assert seen == [115.0, 115.0]


def _trickle_response(payload: bytes, clock: list, step: float, chunk: int = 1024):
    """Real http.client.HTTPResponse over a buffered raw stream; each receive costs `step` fake seconds."""
    import http.client
    import io

    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n".encode()

    class _Raw(io.RawIOBase):
        def __init__(self):
            self.header, self.pos, self.receives = head, 0, 0

        def readable(self):
            return True

        def readinto(self, buf):
            if self.header:
                n = min(len(buf), len(self.header))
                buf[:n] = self.header[:n]
                self.header = self.header[n:]
                return n
            n = min(len(buf), chunk, len(payload) - self.pos)
            if n <= 0:
                return 0
            buf[:n] = payload[self.pos:self.pos + n]
            self.pos += n
            self.receives += 1
            clock[0] += step
            return n

    raw = _Raw()

    class _Sock:
        def makefile(self, mode):
            return io.BufferedReader(raw)

    response = http.client.HTTPResponse(_Sock())
    response.begin()
    return response, raw


def test_real_http_body_deadline_enforced_between_socket_receives(monkeypatch):
    """40 receives of 1 fake second each (every one inside the idle timeout) must stop at the 15s budget."""
    from types import SimpleNamespace
    from services.source_ingestion.connectors import collector_bundle as cb

    clock = [0.0]
    response, raw = _trickle_response(b"x" * (40 * 1024), clock, 1.0)
    monkeypatch.setattr(cb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(cb, "open_external_url", lambda request, *, caller, timeout, **_kw: response)
    monkeypatch.setenv(cb.COLLECTOR_BUNDLE_TOKEN_ENV, "fixture-only")
    with pytest.raises(TimeoutError):
        with cb.operation_deadline(15.0):
            cb.HttpBundleTransport(host=HOST).read("raw/body", max_bytes=100000)
    assert clock[0] <= 16.0
    assert raw.receives < 40


def test_real_http_body_within_budget_returns_exact_bytes(monkeypatch):
    from types import SimpleNamespace
    from services.source_ingestion.connectors import collector_bundle as cb

    clock = [0.0]
    payload = bytes(range(256)) * 16
    response, _raw = _trickle_response(payload, clock, 1.0)
    monkeypatch.setattr(cb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(cb, "open_external_url", lambda request, *, caller, timeout, **_kw: response)
    monkeypatch.setenv(cb.COLLECTOR_BUNDLE_TOKEN_ENV, "fixture-only")
    with cb.operation_deadline(15.0):
        assert cb.HttpBundleTransport(host=HOST).read("raw/body", max_bytes=100000) == payload


# COLLECTOR-CLOSE-CONTINUATION-20261113: held symbols beyond the first bounded prefix ----
def _held_session(tmp_path, *, n_rows=600, held_pos=(531, 538), tamper=None):
    """Newest-session bundle shaped like the captured manifest (``twse-price-history-<date>-<code>``)."""
    source_id = "collector-tw-twse-price-history"
    files, entries = _day_bundle(source_id, 3, n_rows)
    base = f"bundles/{source_id}/{entries['date']}/{entries['run_id']}"
    manifest = json.loads(files[f"{base}/manifest.json"])
    rows = [json.loads(line) for line in files[f"{base}/items.jsonl"].decode().splitlines()]
    codes = {pos: code for pos, code in zip(held_pos, ("2317", "2330"))}
    for i, (m, r) in enumerate(zip(manifest["items"], rows)):
        code = codes.get(i, f"{1000 + i}")
        m["item_id"] = r["id"] = f"twse-price-history-{entries['date']}-{code}"
        r["symbol"] = code
    manifest["bundle_sha256"] = compute_bundle_sha256([m["content_sha256"] for m in manifest["items"]])
    files[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    files["bundles/index.json"] = json.dumps({"bundles": [entries]}).encode()
    if tamper:
        sha = next(m["content_sha256"] for m in manifest["items"] if m["item_id"].endswith(tamper))
        files[f"{base}/raw/{sha}.html"] = b"tampered"

    def make():
        return CollectorBundleAdapter(
            connector_id="conn-held", raw_root=str(tmp_path / "store"), transport=FakeTransport(files), host=HOST,
            source_id=source_id, source_type="market", attribution_required=True, dataset="tw_price_daily",
            max_records=55, cadence_seconds=1800,
        )
    return make


def _symbols(result):
    return [r.metadata["normalized_row"]["symbol"] for r in result.records]


def test_close_reads_overlap_under_one_deadline_and_drain_before_return(tmp_path):
    import threading
    from services.source_ingestion.connectors import collector_bundle as cb

    adapter = replace(_held_session(tmp_path, n_rows=8)(), max_records=8)
    barrier = threading.Barrier(4, timeout=2)
    lock = threading.Lock()
    active, peak, deadlines = [0], [0], []

    class OverlappingTransport(FakeTransport):
        def read(self, relative_path, *, max_bytes):
            if "/raw/" not in relative_path:
                return super().read(relative_path, max_bytes=max_bytes)
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                deadlines.append(cb._OP_DEADLINE.get())
            try:
                assert max_bytes == cb.MAX_RAW_BYTES
                assert cb._DEFER_ACK.get() is True
                barrier.wait()
                return super().read(relative_path, max_bytes=max_bytes)
            finally:
                with lock:
                    active[0] -= 1

    adapter = replace(adapter, transport=OverlappingTransport(adapter.transport.files))
    with cb.deferred_collector_acknowledgement():
        result = adapter.pull()
    assert result.priority_done and len(result.records) == 8
    assert peak[0] == 4 and active[0] == 0
    assert len(set(deadlines)) == 1 and deadlines[0] is not None
    assert not adapter._priority_key_path().exists()
    result.delivery.validate(result.records)
    result.delivery.acknowledge()
    assert adapter._load_priority_state()[1:3] == (8, True)


@pytest.mark.parametrize("bad_hash", [False, True])
def test_parallel_close_deadline_preserves_prefix_but_never_hides_bad_hash(tmp_path, monkeypatch, bad_hash):
    import threading
    import types
    from services.source_ingestion.connectors import collector_bundle as cb

    adapter = replace(_held_session(tmp_path, n_rows=8)(), max_records=8, read_budget_seconds=1)
    paths = [p for p in adapter.transport.files if "/raw/" in p]
    barrier = threading.Barrier(4, timeout=2)
    clock = [0.0]
    monkeypatch.setattr(cb, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))

    class CutTransport(FakeTransport):
        def read(self, relative_path, *, max_bytes):
            if "/raw/" in relative_path:
                barrier.wait()
                clock[0] = 2.0
                if relative_path == paths[1]:
                    raise TimeoutError("shared operation deadline")
                if bad_hash and relative_path == paths[3]:
                    return b"bad hash after the timeout gap"
            return super().read(relative_path, max_bytes=max_bytes)

    cut = replace(adapter, transport=CutTransport(adapter.transport.files))
    with cb.deferred_collector_acknowledgement():
        if bad_hash:
            with pytest.raises(SourceEvidenceError, match="hash mismatch"):
                cut.pull()
            assert not cut._priority_key_path().exists()
            return
        result = cut.pull()
    assert len(result.records) == 1 and result.priority_delivered == 1 and not result.priority_done
    assert not cut._priority_key_path().exists()
    result.delivery.validate(result.records)
    result.delivery.acknowledge()
    assert cut._load_priority_state()[1:3] == (1, False)
    # Restart from durable prefix, re-reading both the hole and any later prefetch.
    clock[0] = 0
    with cb.deferred_collector_acknowledgement():
        retry = adapter.pull(max_records=7)
    assert len(retry.records) == 7 and retry.priority_done
    assert {r.source_id for r in result.records}.isdisjoint(r.source_id for r in retry.records)
    retry.delivery.validate(retry.records)
    retry.delivery.acknowledge()
    assert adapter._load_priority_state()[1:3] == (8, True)


def test_held_symbols_beyond_first_prefix_are_delivered_in_the_first_bounded_pull(tmp_path):
    make = _held_session(tmp_path)
    # old behaviour: manifest order, 55 rows, held positions 531/538 wait ~10 pulls
    plain = make().pull()
    assert "2330" not in _symbols(plain) and "2317" not in _symbols(plain)
    first = make().pull(priority_symbols=("2330.TWSE", "2317.TWSE"))
    assert len(first.records) == 55 and not first.priority_done
    assert _symbols(first)[:2] == ["2317", "2330"]  # held first, manifest order among them
    assert first.priority_held == ("2317", "2330")
    # selected hash/size and priority provenance are intact
    close = first.records[0].metadata["collector_close"]
    assert close["provisional"] is True and close["official"] is False


def test_held_first_order_continues_across_ticks_without_gaps(tmp_path):
    make = _held_session(tmp_path)
    seen, done = [], False
    for _ in range(20):
        adapter = make()
        result = adapter.pull(cursor=adapter.load_resume_cursor(), priority_symbols=("2330", "2317"))
        seen.extend(r.source_id for r in result.records if r.metadata["trade_date"] == "2024-11-03")
        adapter.save_resume_cursor(result)
        if result.priority_done:
            done = True
            break
    assert done and len(seen) == len(set(seen)) == 600


def test_held_set_change_preserves_progress_and_prioritizes_undelivered_holdings(tmp_path):
    make = _held_session(tmp_path)
    adapter = make()
    first = adapter.pull(priority_symbols=("2330",))
    adapter.save_resume_cursor(first)
    adapter = make()
    second = adapter.pull(cursor=adapter.load_resume_cursor(), priority_symbols=("2330", "2317"))
    assert second.priority_delivered == 110 and _symbols(second)[0] == "2317"
    assert _symbols(first)[0] == "2330"
    expected = replace(_held_session(tmp_path / "reference")(), max_records=600).pull(
        priority_symbols=("2330", "2317"))
    identity = lambda r: (r.source_id, r.metadata["content_hash"])
    seen = [identity(r) for r in first.records + second.records]
    assert len(seen) == len(set(seen)) == 110
    result = second
    for _ in range(10):
        adapter.save_resume_cursor(result)
        if result.priority_done:
            break
        adapter = make()
        result = adapter.pull(cursor=adapter.load_resume_cursor(), priority_symbols=("2330", "2317"))
        seen.extend(identity(r) for r in result.records)
    assert result.priority_done and result.priority_delivered == 600
    assert len(seen) == len(set(seen)) == 600
    assert set(seen) == {identity(r) for r in expected.records}


def test_deferred_ack_does_not_persist_held_progress_before_persistence(tmp_path):
    from services.source_ingestion.connectors.collector_bundle import deferred_collector_acknowledgement

    make = _held_session(tmp_path)
    adapter = make()
    with deferred_collector_acknowledgement():
        result = adapter.pull(priority_symbols=("2330",))
    assert not adapter._priority_key_path().exists()
    result.delivery.acknowledge()
    assert json.loads(adapter._priority_key_path().read_text())["held"] == ["2330"]


def test_tampered_held_raw_fails_truthfully_and_acknowledges_nothing(tmp_path):
    make = _held_session(tmp_path, tamper="-2330")
    adapter = make()
    with pytest.raises(SourceEvidenceError):
        adapter.pull(priority_symbols=("2330",))
    assert not adapter._priority_key_path().exists()


def test_provider_handler_uses_active_paper_symbol_environment(tmp_path, monkeypatch):
    from services.source_ingestion.provider_adapters import _collector_bundle

    # Same configured-ingestion handler path; the adapter itself reads the existing env identity.
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,2317.TWSE")
    result = _collector_bundle(_held_session(tmp_path)(), {"_effective_max_records": 55}, "trace")
    assert {"2330", "2317"} <= set(_symbols(result))
    monkeypatch.delenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS")
    result = _collector_bundle(_held_session(tmp_path / "b")(), {"_effective_max_records": 55}, "trace")
    assert "2330" not in _symbols(result)


def test_provider_handler_forwards_request_priority_symbols_without_environment(tmp_path, monkeypatch):
    from services.source_ingestion.provider_adapters import _collector_bundle

    monkeypatch.delenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", raising=False)
    request = {"_effective_max_records": 55, "priority_symbols": ["2330.TWSE", "2317.TWSE"]}
    result = _collector_bundle(_held_session(tmp_path)(), request, "trace")
    assert {"2330", "2317"} <= set(_symbols(result))


def test_partial_session_and_history_continue_until_both_are_finished(tmp_path):
    make = _held_session(tmp_path)
    first = make().pull(priority_symbols=("2330.TWSE",))
    assert not first.priority_done and first.observed.get("continuation_pending") is True
    result = first
    for _ in range(60):
        if result.complete:
            break
        make().save_resume_cursor(result)
        result = make().pull(cursor=result.next_cursor, priority_symbols=("2330.TWSE",))
    assert result.complete and "continuation_pending" not in result.observed


# Real-size host intake fixtures: per-date backfill run ids, recorded row/raw JSON shape.
_INTAKE_SIZES = (("collector-tw-twse-price-history", 1375, "tw_price_daily", "TWSE", 1000, 600),
                 ("collector-tw-tpex-price-history", 6000, "tw_price_daily", "TPEX", 1000, 600),
                 ("collector-tw-twse-t86", 1349, "tw_institutional_flow", "TWSE", 500, 86400))


def _intake_bundle(source, count, dataset, exchange, trade_date, *, newest=False):
    fixture = ("twse_t86_20261110.json" if dataset == "tw_institutional_flow" else
               "tpex_daily_quotes_20261110.json" if exchange == "TPEX" else "twse_mi_index_20261110.json")
    captured = json.loads((Path(__file__).resolve().parents[3] / "deploy/collector/tests/fixtures" / fixture).read_text())
    table = captured.get("tables", [captured])[0]
    run = f"{'close' if newest else 'backfill'}-{trade_date}"
    date = "2026-11-13" if newest else "2026-11-11"
    finished = f"{date}T12:00:00Z"
    base = f"bundles/{source}/{date}/{run}"
    files, items, rows = {}, [], []
    for n in range(count):
        symbol = f"{10000+n}"
        normalized = {**_TWSE_ROW, "dataset": dataset, "exchange": exchange, "symbol": symbol, "trade_date": trade_date}
        if dataset == "tw_institutional_flow":
            normalized = {k: normalized[k] for k in ("dataset", "exchange", "symbol", "security_name", "trade_date")}
            normalized.update(foreign_net_shares=6500000, investment_trust_net_shares=900000,
                              dealer_net_shares=450000, total_institutional_net_shares=7850000)
        data = list(table["data"][0]); data[0] = symbol
        body = json.dumps({"date": trade_date.replace("-", ""), "fields": table["fields"],
                           "data": [data], "record": normalized}, ensure_ascii=False, sort_keys=True).encode()
        sha = hashlib.sha256(body).hexdigest()
        item_id = f"{source}-{trade_date}-{symbol}"
        url = ("https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes" if exchange == "TPEX" else
               "https://www.twse.com.tw/fund/T86" if dataset == "tw_institutional_flow" else
               "https://www.twse.com.tw/exchangeReport/MI_INDEX")
        rows.append({"id": item_id, "url": url, "fetched_at": finished, **normalized})
        items.append({"item_id": item_id, "url": url, "http_status": 200,
                      "content_sha256": sha, "bytes": len(body), "raw_path": f"raw/{sha}.json"})
        files[f"{base}/raw/{sha}.json"] = body
    manifest = {"schema_version": "collector_bundle.v1", "source_id": source, "run_id": run,
                "collector_version": "1.0.0", "started_at": finished, "finished_at": finished,
                "fetch_policy_hash": "fixture", "robots_decision": "allowed", "terms_ref": "https://example.test/terms",
                "attribution": exchange, "status": "complete", "items": items,
                "bundle_sha256": compute_bundle_sha256([m["content_sha256"] for m in items])}
    files[f"{base}/manifest.json"] = json.dumps(manifest).encode()
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    return files, {"source_id": source, "date": date, "run_id": run, "finished_at": finished}


def _measure_real_size_sweep(tmp_path, monkeypatch, spec):
    import threading
    import types
    import time as real_time
    from services.source_ingestion.connectors import collector_bundle as cb

    source, count, dataset, exchange, cap, cadence = spec
    files, entries = {}, []
    for day, newest in (("2024-11-12", False), ("2024-11-13", False), ("2026-11-13", True)):
        f, entry = _intake_bundle(source, count, dataset, exchange, day, newest=newest)
        files.update(f); entries.append(entry)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    files["status.json"] = json.dumps({"sources": {source: {"status": "ok", "last_run_at": entries[-1]["finished_at"],
                                                          "cadence_seconds": 86400}}}).encode()
    now, active, peak, raw_reads = [0.0], [0], [0], [0]
    lock = threading.Lock()

    class Transport(FakeTransport):
        def read(self, path, *, max_bytes):
            with lock:
                start = now[0]
                active[0] += 1; peak[0] = max(peak[0], active[0])
            try:
                real_time.sleep(0.005)  # allow all sixteen readers to enter before charging 270ms
                return super().read(path, max_bytes=max_bytes)
            finally:
                with lock:
                    now[0] = max(now[0], start + 0.27)
                    active[0] -= 1
                    raw_reads[0] += int("/raw/" in path)

    monkeypatch.setattr(cb, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    adapter = CollectorBundleAdapter(connector_id=source, source_id=source, source_type="market", dataset=dataset,
                                     max_records=cap, cadence_seconds=cadence, attribution_required=True,
                                     transport=Transport(files), raw_root=str(tmp_path / "store"))
    cursor, seen, durations, batches = None, set(), [], []
    startup_seconds, history_seconds, history_rows = 0.0, 0.0, 0
    startup_wall, history_wall = 0.0, 0.0
    wall_start = real_time.perf_counter()
    for _ in range(150):
        start, wall_pull = now[0], real_time.perf_counter()
        result = adapter.pull(cursor=cursor)
        wall_pull = real_time.perf_counter() - wall_pull
        if result.priority_key:
            startup_seconds += now[0] - start + 1
            startup_wall += wall_pull
        else:
            history_seconds += now[0] - start + 1
            history_wall += wall_pull
            history_rows += len(result.records)
        durations.append(now[0] - start); batches.append(len(result.records))
        if dataset == "tw_price_daily" and not seen:
            assert {r.metadata["trade_date"] for r in result.records} == {"2026-11-13"}
        seen.update((r.metadata["trade_date"], r.metadata["symbol"]) for r in result.records)
        cursor = result.next_cursor
        adapter.save_resume_cursor(result)
        assert active[0] == 0
        if result.complete:
            assert "continuation_pending" not in result.observed
            break
        assert result.observed["continuation_pending"] is True
    assert result.complete and len(seen) == count * 3
    assert "|items=" not in cursor and cursor.endswith("#close-2026-11-13")
    assert max(durations) < 17  # one 15-second pull, small metadata/read floor overhead
    assert 1 < peak[0] <= cb.HISTORY_RAW_READ_CONCURRENCY
    # Allow two newest sessions during 48 hours. Scale the measured ordered
    # row rate (including metadata, newest replay and mixed-bundle overhead),
    # rather than multiplying a cold newest-session startup 488 times.
    # Only the injected model clock (270ms per raw read, one 15s deadline per
    # pull, the pause between pulls) is asserted; real wall time of the host is
    # reported below for information and never compared to a bound.
    extrapolated = 2*startup_seconds + history_seconds*488*count/history_rows
    assert extrapolated < 48 * 3600
    print("INTAKE_RATE " + json.dumps({"source": source, "days": 3, "unique_rows": len(seen),
          "pulls": len(batches), "rows_per_pull": batches, "model_seconds": sum(durations),
          "max_pull_seconds": max(durations), "wall_seconds": real_time.perf_counter() - wall_start,
          "raw_reads": raw_reads[0], "peak_inflight": peak[0], "startup_model_seconds_with_pauses": startup_seconds,
          "startup_wall_seconds": startup_wall, "history_model_seconds_with_pauses": history_seconds,
          "history_wall_seconds": history_wall, "history_rows": history_rows,
          "extrapolated_488_days_seconds": extrapolated,
          "extrapolated_with_host_wall_seconds": extrapolated + 2*startup_wall + history_wall*488*count/history_rows}))
    return extrapolated


def test_real_size_two_day_sweep_continues_and_preserves_newest_priority(tmp_path, monkeypatch):
    # Steady pulls share one controller slot: sum all sources, never claim that
    # three individually sub-48h sweeps necessarily fit the shared 48h budget.
    total = sum(_measure_real_size_sweep(tmp_path / spec[0], monkeypatch, spec) for spec in _INTAKE_SIZES)
    assert total + 600 < 48*3600  # include one worst-phase source-admission delay


def test_market_partial_producer_bundle_does_not_retry_hot(tmp_path):
    source, count, dataset, exchange, cap, cadence = _INTAKE_SIZES[2]
    files, entry = _intake_bundle(source, 3, dataset, exchange, "2024-11-12")
    key = next(k for k in files if k.endswith("manifest.json"))
    doc = json.loads(files[key]); doc["status"] = "partial"; files[key] = json.dumps(doc).encode()
    result = adapter_for(files, [entry], tmp_path, source_id=source, source_type="market", dataset=dataset).pull()
    assert not result.complete and "continuation_pending" not in result.observed


def test_bee62bc29_reader_parses_new_cursor_status_and_additive_readback(tmp_path):
    """Run the actual rollback reader when the repository retains the release object."""
    import importlib.util
    import subprocess
    import sys
    result = subprocess.run(["git", "show", "bee62bc29:services/source_ingestion/connectors/collector_bundle.py"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode:
        pytest.skip("rollback release object unavailable in shallow clone; execute with full release history")
    path = tmp_path / "rollback.py"; path.write_text(result.stdout)
    name = "services.source_ingestion.connectors.rollback_reader"
    spec = importlib.util.spec_from_file_location(name, path)
    legacy = importlib.util.module_from_spec(spec); sys.modules[name] = legacy
    try:
        spec.loader.exec_module(legacy)
        source, _, dataset, exchange, _, cadence = _INTAKE_SIZES[0]
        files, entry = _intake_bundle(source, 5, dataset, exchange, "2024-11-12")
        latest_files, latest = _intake_bundle(source, 2, dataset, exchange, "2024-11-13")
        files.update(latest_files)
        files["status.json"] = json.dumps({"sources": {source: {
            "status": "ok", "last_run_at": entry["finished_at"], "cadence_seconds": 86400,
            "offered": False, "offered_reason": "no_timer", "timer_enabled": False}}}).encode()
        adapter = adapter_for(files, [entry, latest], tmp_path, source_id=source, source_type="market", dataset=dataset,
                              max_records=2, cadence_seconds=cadence)
        pull = adapter.pull(); adapter.save_resume_cursor(pull)
        # Drain priority, leaving the normal backward-compatible partial sweep cursor.
        for _ in range(4):
            if pull.next_cursor:
                break
            pull = adapter.pull(cursor=pull.next_cursor); adapter.save_resume_cursor(pull)
        assert pull.next_cursor and "|items=" in pull.next_cursor
        assert {r.metadata["trade_date"] for r in pull.records} == {"2024-11-12"}
        old = legacy.CollectorBundleAdapter(connector_id=adapter.connector_id, source_id=source,
                                           source_type="market", dataset=dataset, raw_root=str(tmp_path / "store"))
        assert old.load_resume_cursor() == pull.next_cursor
        old_observed = legacy.observed_from_collector_status(
            json.loads(files["status.json"]), source_id=source, cursor=pull.next_cursor, cadence_seconds=86400,
            now=datetime(2026, 11, 11, 13, tzinfo=timezone.utc))
        assert old_observed["health_state"] == "healthy"
        # bee62bc29 predates latest_priority.json and ignores that sidecar. The format
        # of its cursor and status readers is unchanged; new readback is additive.
        assert adapter._priority_key_path().is_file()
    finally:
        sys.modules.pop(name, None)


@pytest.mark.parametrize("spec", _INTAKE_SIZES, ids=[s[0] for s in _INTAKE_SIZES])
def test_candidate_and_current_real_size_ordered_pull_measurement(tmp_path, monkeypatch, spec):
    """AC1 ordered-sweep comparison after the separately acknowledged latest session."""
    import importlib.util
    import subprocess
    import sys
    import threading
    import time as real_time
    import types
    from services.source_ingestion.connectors import collector_bundle as cb
    source_text = subprocess.run(["git", "show", "3ed0ea555:services/source_ingestion/connectors/collector_bundle.py"],
                                 capture_output=True, text=True, timeout=10)
    if source_text.returncode:
        pytest.skip("candidate object unavailable in shallow clone; use full release history")
    path = tmp_path / "candidate.py"; path.write_text(source_text.stdout)
    name = "services.source_ingestion.connectors.candidate_measurement"
    loader = importlib.util.spec_from_file_location(name, path)
    candidate = importlib.util.module_from_spec(loader); sys.modules[name] = candidate
    loader.loader.exec_module(candidate)
    source, count, dataset, exchange, cap, cadence = spec
    files, entry = _intake_bundle(source, count, dataset, exchange, "2024-11-12")
    entries = [entry]
    if dataset == "tw_price_daily":
        latest_files, latest = _intake_bundle(source, 2, dataset, exchange, "2024-11-13")
        files.update(latest_files)
        entries.append(latest)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode()
    files["status.json"] = json.dumps({"sources": {source: {"status": "ok", "last_run_at": entry["finished_at"]}}}).encode()
    measurements = []
    try:
        for label, module in (("3ed0ea555", candidate), ("current", cb)):
            clock, reads = [0.0], [0]
            lock = threading.Lock()
            class Transport(FakeTransport):
                def read(self, path, *, max_bytes):
                    with lock:
                        start = clock[0]
                    if "/raw/" in path:
                        real_time.sleep(0.005)  # permits all sixteen reads to overlap, 270ms model cost
                    try:
                        return super().read(path, max_bytes=max_bytes)
                    finally:
                        with lock:
                            clock[0] = max(clock[0], start + 0.27)
                            reads[0] += int("/raw/" in path)
            monkeypatch.setattr(module, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
            adapter = module.CollectorBundleAdapter(connector_id=source, source_id=source, source_type="market",
                        dataset=dataset, attribution_required=True, max_records=cap, cadence_seconds=cadence,
                        raw_root=str(tmp_path / label), transport=Transport(files))
            if dataset == "tw_price_daily":
                priority = adapter._priority_key_path()
                priority.parent.mkdir(parents=True, exist_ok=True)
                priority.write_text(json.dumps({"source_id": source, "key": latest["finished_at"] + "#" + latest["run_id"],
                                                "delivered": 2, "done": True, "held": []}))
            start = real_time.perf_counter(); result = adapter.pull()
            measurements.append({"version": label, "source": source, "bundle_rows": count,
                                 "rows": len(result.records), "raw_reads": reads[0], "wall_seconds": real_time.perf_counter()-start,
                                 "model_seconds": clock[0], "cap": cap, "cadence_seconds": cadence,
                                 "continuation_pending": result.observed.get("continuation_pending", False)})
            assert len(result.records) > 0 and clock[0] < 16
            assert {r.metadata["trade_date"] for r in result.records} == {"2024-11-12"}
            assert len({(r.source_id, r.metadata["content_hash"]) for r in result.records}) == len(result.records)
        assert measurements[0]["rows"] < cap  # 15 seconds binds the candidate
        assert measurements[1]["rows"] > measurements[0]["rows"]
        assert measurements[1]["rows"] <= cap  # cap and shared deadline both remain binding
        if dataset == "tw_institutional_flow":
            assert measurements[0]["continuation_pending"] is False
            assert measurements[1]["continuation_pending"] is True
        print("INTAKE_ORDERED_PULL " + json.dumps(measurements))
    finally:
        sys.modules.pop(name, None)


def test_capped_history_maps_only_verified_window_and_retains_partial_cursor(tmp_path, monkeypatch):
    source, count, dataset, exchange, cap, cadence = _INTAKE_SIZES[1]
    files, entry = _intake_bundle(source, count, dataset, exchange, "2024-11-12")
    adapter = adapter_for(files, [entry], tmp_path, source_id=source, source_type="market", dataset=dataset,
                          max_records=cap, cadence_seconds=86400)  # ordered path
    mapped = []
    record = CollectorBundleAdapter._record
    def count_record(self, bundle, row, **kw):
        mapped.append(row["id"])
        assert bundle.manifest_items[row["id"]]["content_sha256"] in bundle.raw_bytes
        return record(self, bundle, row, **kw)
    monkeypatch.setattr(CollectorBundleAdapter, "_record", count_record)
    first = adapter.pull()
    assert len(mapped) == len(first.records) == cap
    assert first.next_cursor.endswith("|items=1000") and not first.complete
    second = adapter.pull(cursor=first.next_cursor)
    assert len(mapped) == 2*cap and second.next_cursor.endswith("|items=2000")
    assert {r.source_id for r in first.records}.isdisjoint(r.source_id for r in second.records)


# REGIME-DATA-INDEX-BREADTH-INTAKE-20261114: real collector bundles -> production pull -> governed datasets ----------
_REGIME_SOURCES = ("collector-tw-twse-index-breadth", "collector-tw-twse-taiex-history")


def regime_collector_files(tmp_path: Path) -> dict[str, bytes]:
    """Run the real collector spiders over the recorded official TWSE responses; return the bundle tree."""
    import sys

    repo = Path(__file__).resolve().parents[3]
    fixtures = repo / "deploy/collector/tests/fixtures"
    sys.path.insert(0, str(repo / "deploy/collector"))
    try:
        from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config
        from collector_stack.fetchers import FixtureTransport
        from collector_stack.privacy import AuthorHasher
        from collector_stack.runner import CollectorRunner
        from collector_stack.spiders import TwseIndexBreadthSpider, TwseTaiexHistorySpider
    finally:
        sys.path.remove(str(repo / "deploy/collector"))
    transport = FixtureTransport()
    transport.register(TwseIndexBreadthSpider.build_date_url("2026-11-10"),
                       (fixtures / "twse_mi_index_full_20261110.json").read_bytes())
    transport.register(TwseTaiexHistorySpider.build_date_url("2012-01"),
                       (fixtures / "twse_mi_5mins_hist_201201.json").read_bytes())
    tmp_path.mkdir(parents=True, exist_ok=True)
    salt = tmp_path / "salt"
    salt.write_bytes(b"regime-intake-test-salt-0123456789abcdef-0123456789")
    root = tmp_path / "collector_root"
    runner = CollectorRunner(load_collector_config(DEFAULT_POLICY_PATH, env={}), root_dir=root,
                             hasher=AuthorHasher.from_file(salt), transport=transport)
    assert runner.run_source("collector-tw-twse-index-breadth", run_id="close-2026-11-10",
                             collect_kwargs={"dates": ["2026-11-10"]}).status == "complete"
    assert runner.run_source("collector-tw-twse-taiex-history", run_id="backfill-2012-01",
                             collect_kwargs={"dates": ["2012-01"]}).status == "complete"
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def pull_regime_records(files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_id: str):
    """Production pull entry point (execute_provider_owned_adapter) over a collector bundle tree."""
    from services.source_ingestion.connector_definitions import collector_host
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    class _Transport(BundleTransport):
        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            return files[relative_path]

    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: _Transport())
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "raw_store"))
    definition = get_connector_definition(source_id)
    config = {"source_id": source_id, "source_type": "market", "dataset": definition.datasets[0],
              "attribution_required": True, "max_records": 200}
    adapter = CollectorBundleAdapter(connector_id=source_id, **config)
    return adapter, execute_provider_owned_adapter(
        connector=adapter.connector(),
        fetch={"adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN, "adapter_config": {**config, "host": collector_host()},
               "request": {}, "max_records": 200},
        trace_id="regime-intake",
    )


def test_regime_sources_are_registered_definitions_and_admitted():
    desired = json.loads((Path(__file__).resolve().parents[1] / "default_desired_state.json").read_text())
    admitted = {(r["dataset"], c) for p in desired["personas"] for r in p["required_data_sources"]
                for c in r["connector_candidates"]}
    for source_id in _REGIME_SOURCES:
        definition = get_connector_definition(source_id)
        assert definition.adapter_token == COLLECTOR_BUNDLE_ADAPTER_TOKEN
        assert definition.datasets[0] == "tw_index_daily"
        assert definition.metadata["collector"]["source_id"] == source_id
        assert ("tw_index_daily", source_id) in admitted
    # One connector can prove one persona requirement; the breadth dataset rides the index-breadth connector.
    assert "tw_market_breadth_daily" in get_connector_definition(_REGIME_SOURCES[0]).datasets
    assert not set(_REGIME_SOURCES) & set(desired["collector_ingestion_exclusions"])


def test_production_pull_of_real_collector_bundles_stores_index_and_breadth_datasets(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from services.source_ingestion.market_data_storage import MarketDataStorageWriter, measure_stored_history_depth

    files = regime_collector_files(tmp_path / "real")
    _, index_records = pull_regime_records(files, tmp_path, monkeypatch, "collector-tw-twse-index-breadth")
    _, history_records = pull_regime_records(files, tmp_path, monkeypatch, "collector-tw-twse-taiex-history")

    by_dataset: dict[str, list] = {}
    for record in (*index_records, *history_records):
        by_dataset.setdefault(record.metadata["dataset"], []).append(record)
    assert {k: len(v) for k, v in by_dataset.items()} == {"tw_index_daily": 56 + 15, "tw_market_breadth_daily": 1}

    taiex = next(r for r in index_records if r.metadata["normalized_row"]["series_id"] == "發行量加權股價指數")
    row = taiex.metadata["normalized_row"]
    assert (row["close"], row["date"], row["change_points"], row["change_percent"]) == (42711.92, "2026-11-10", 1050.22, 2.52)
    assert "open" not in row  # not in the MI_INDEX table; never filled in
    assert all(r.metadata["normalized_row"]["close"] > 0 and r.metadata["normalized_row"]["series_id"]
               for r in by_dataset["tw_index_daily"])

    # The 2012 monthly history is in the same dataset, with open/high/low, and keeps the source's own values.
    history = {r.metadata["normalized_row"]["date"]: r.metadata["normalized_row"] for r in history_records}
    assert min(history) == "2012-01-02" and len(history) == 15
    first = history["2012-01-02"]
    assert (first["open"], first["high"], first["low"], first["close"]) == (7071.35, 7073.48, 6948.67, 6952.21)
    assert first["dataset"] == "tw_index_daily" and first["source_collector_dataset"] == "tw_index_ohlc_daily"
    assert first["source_dataset"] == "MI_5MINS_HIST"

    breadth = by_dataset["tw_market_breadth_daily"][0].metadata["normalized_row"]
    for group in ("whole_market", "stocks"):
        for key, value in breadth[group].items():
            assert breadth[f"{group}_{key}"] == value  # flat catalogue field equals the source count
    assert breadth["whole_market_advancers"] >= breadth["whole_market_limit_up"]

    store = tmp_path / "store"
    for source_id, records in (("collector-tw-twse-index-breadth", index_records),
                               ("collector-tw-twse-taiex-history", history_records)):
        adapter, _ = pull_regime_records(files, tmp_path, monkeypatch, source_id)
        MarketDataStorageWriter(store).write_run(
            result=SimpleNamespace(records=list(records), run=SimpleNamespace(ingest_run_id=f"run-{source_id}")),
            connector=adapter.connector())
    assert not (store / "normalized" / "tw_price_daily").exists()
    depth = measure_stored_history_depth(store)["datasets"]
    assert depth["tw_index_daily"]["first_event_date"] == "2012-01-02"
    assert depth["tw_index_daily"]["last_event_date"] == "2026-11-10"
    assert depth["tw_index_daily"]["entity_count"] >= 56
    assert depth["tw_market_breadth_daily"]["row_count"] == 1
    assert depth["tw_price_daily"]["row_count"] == 0


def test_regime_rows_fail_closed_on_missing_key_close_or_breadth_counts():
    mapper = CollectorBundleAdapter._regime_market_row
    good = {"dataset": "tw_index_daily", "trade_date": "2026-11-10", "index_name": "X", "close": 1.0}
    assert mapper("i", good, {})["series_id"] == "X"
    for bad in ({**good, "index_name": ""}, {**good, "close": None}, {**good, "close": 0}, {**good, "trade_date": ""}):
        with pytest.raises(SourceEvidenceError):
            mapper("i", bad, {})
    breadth = {"dataset": "tw_market_breadth_daily", "trade_date": "2026-11-10",
               "whole_market": {"advancers": 1}, "stocks": {}}
    with pytest.raises(SourceEvidenceError):
        mapper("i", breadth, {})


# --- SOURCE-DAILY-BARS-READERS-COMPLETE-20261118: stored_instrument_authority through DailyBarsReader -----------
def _authority_roots(tmp_path):
    pytest.importorskip("pyarrow")
    from scripts import backfill_daily_bars as bf
    from services.source_ingestion.security_listing import ListingState

    roots = []
    for name, symbols in (("a", (("2330", "2330.TWSE"), ("2317", "2317.TWSE"), ("6488", "6488.TWO"))),
                          ("b", (("2330", "2330.TWSE"), ("1101", "1101.TWSE")))):
        root = tmp_path / name
        for day in ("2026-11-09", "2026-11-10"):
            d = root / "normalized" / "tw_price_daily" / f"date={day}"
            d.mkdir(parents=True)
            lines = []
            for code, canonical in symbols:
                body = {"symbol": code, "date": day, "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1000,
                        "market": "TWSE"}
                lines.append(json.dumps({"source_id": f"{code}-{day}", "metadata": {
                    "symbol_canonical": canonical, "normalized_row": {**body, "symbol_canonical": canonical}}}))
            (d / "a.jsonl").write_text("\n".join(lines) + "\n")
        state = ListingState(last_success_date="2026-11-17")
        for code, _ in symbols:
            state.allowlist[code] = {"venue": "TWSE", "category": "x", "cfi": "ESVUFR", "is_warrant": False,
                                     "first_seen": "2026-01-01", "last_seen": "2026-11-17"}
        bf.backfill(root, state, today="2026-11-17", apply=True)
        roots.append(root)
    return roots


def test_instrument_authority_from_daily_bars_equals_the_run_file_read(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.collector_bundle import stored_instrument_authority

    roots = _authority_roots(tmp_path)
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    old = stored_instrument_authority(*roots)
    assert old == {"2330": ("2330.TWSE",), "2317": ("2317.TWSE",), "6488": ("6488.TWO",), "1101": ("1101.TWSE",)}
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    assert stored_instrument_authority(*roots) == old  # zero mismatches
    assert stored_instrument_authority(roots[0]) == {k: v for k, v in old.items() if k != "1101"}
    assert stored_instrument_authority(tmp_path / "missing") == {}


def test_instrument_authority_from_daily_bars_survives_run_file_deletion(tmp_path, monkeypatch):
    import shutil

    from services.source_ingestion.connectors.collector_bundle import resolve_social_symbol, stored_instrument_authority

    roots = _authority_roots(tmp_path)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    for root in roots:
        shutil.rmtree(root / "normalized")
    authority = stored_instrument_authority(*roots)
    assert resolve_social_symbol("2330", authority) == "2330.TWSE"
    with pytest.raises(SourceEvidenceError):
        resolve_social_symbol("9999", authority)  # unknown stays refused, never guessed
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    assert stored_instrument_authority(*roots) == {}  # the old read has nothing left: this is what the switch protects


def test_instrument_authority_lists_symbols_through_the_reader_not_the_store(tmp_path, monkeypatch):
    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.connectors.collector_bundle import stored_instrument_authority

    roots = _authority_roots(tmp_path)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    monkeypatch.setattr(dbs.DailyBarsStore, "symbol_stats", lambda *a, **k: (_ for _ in ()).throw(AssertionError("store listing used")))
    assert "2330" in stored_instrument_authority(*roots)


# --- COLLECTOR-PRIORITY-METADATA-REVERIFY-R2-20261122: RC2 republish workset > cache cap & verification boundaries ---
def _rc2_tpex_bundle(
    run_id: str,
    entry_date: str,
    finished_at: str,
    trade_date: str,
    *,
    n_rows: int = 16,
    tag: str = "nov20-close",
    manifest_target_bytes: int = 0,
    items_target_bytes: int = 0,
) -> tuple[dict[str, bytes], dict[str, str], dict[str, str]]:
    source_id = "collector-tw-tpex-price-history"
    manifest_items = []
    rows = []
    raw_files: dict[str, bytes] = {}
    item_hashes: dict[str, str] = {}
    codes = ("2330", "2317", "2454")
    for idx in range(n_rows):
        code = codes[idx] if idx < len(codes) else f"{5000 + idx}"
        item_id = f"tpex-price-history-{trade_date}-{code}"
        raw_doc = {
            "dataset": "tw_price_daily",
            "exchange": "TPEX",
            "record": {
                "close": 100.0 + idx,
                "high": 101.0 + idx,
                "low": 99.0 + idx,
                "open": 100.0 + idx,
                "symbol": code,
                "tag": tag,
                "trade_date": trade_date,
                "volume": 1000 + idx,
            },
        }
        raw_bytes = json.dumps(raw_doc, sort_keys=True).encode("utf-8")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        raw_path = f"raw/{sha}.json"
        manifest_items.append(
            {
                "item_id": item_id,
                "url": f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={trade_date}&code={code}",
                "http_status": 200,
                "content_sha256": sha,
                "raw_path": raw_path,
                "bytes": len(raw_bytes),
            }
        )
        rows.append(
            {
                "id": item_id,
                "url": f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={trade_date}&code={code}",
                "fetched_at": finished_at,
                "dataset": "tw_price_daily",
                "exchange": "TPEX",
                "symbol": code,
                "trade_date": trade_date,
                "open": 100.0 + idx,
                "high": 101.0 + idx,
                "low": 99.0 + idx,
                "close": 100.0 + idx,
                "volume": 1000 + idx,
                "turnover": 100000.0 + idx,
                "transactions": 50 + idx,
                "change": 0.5,
            }
        )
        raw_files[raw_path] = raw_bytes
        item_hashes[item_id] = sha
    bundle_sha = compute_bundle_sha256(item_hashes.values())
    manifest = {
        "schema_version": "collector_bundle.v1",
        "source_id": source_id,
        "run_id": run_id,
        "collector_version": "1.0.0",
        "started_at": finished_at,
        "finished_at": finished_at,
        "fetch_policy_hash": "rc2-tpex-policy-hash",
        "robots_decision": "allowed",
        "terms_ref": "https://www.tpex.org.tw/terms",
        "attribution": "證券櫃買中心 (TPEx)",
        "items": manifest_items,
        "status": "complete",
        "bundle_sha256": bundle_sha,
    }
    base = f"bundles/{source_id}/{entry_date}/{run_id}"
    manifest_bytes = json.dumps(manifest).encode("utf-8")
    if manifest_target_bytes > len(manifest_bytes):
        manifest_bytes += b" " * (manifest_target_bytes - len(manifest_bytes))
    items_bytes = "\n".join(json.dumps(r) for r in rows).encode("utf-8")
    if items_target_bytes > len(items_bytes):
        items_bytes += b" " * (items_target_bytes - len(items_bytes))
    files = {
        f"{base}/manifest.json": manifest_bytes,
        f"{base}/items.jsonl": items_bytes,
    }
    for rel_raw, raw_body in raw_files.items():
        files[f"{base}/{rel_raw}"] = raw_body
    entry = {
        "source_id": source_id,
        "date": entry_date,
        "run_id": run_id,
        "finished_at": finished_at,
        "status": "complete",
        "bundle_sha256": bundle_sha,
    }
    return files, entry, item_hashes


def test_rc2_retained_receipt_and_republished_sessions_advance_historical_offset_within_budget(
    tmp_path, monkeypatch
):
    """Acceptance 1: reproduce the RC2 retained priority receipt (2026-11-21T18:16:40Z#run-20261121T181640Z),
    12 eligible upper-bound candidates with digest groups [9, 2, 1], 4 measured runs totaling 87,025,300 bytes
    (> 71,680,000-byte _METADATA_CACHE cap), and historical partial cursor
    2026-11-11T12:35:01Z#backfill-2026-10-28|items=804 (8,993,131 metadata bytes) under the 15s budget."""
    import threading
    import types
    from services.source_ingestion.connectors import collector_bundle as cb

    assert cb.COLLECTOR_REQUEST_READ_BUDGET_SECONDS == 15.0
    assert cb.VERIFIED_METADATA_CACHE_BYTES == 71_680_000
    assert cb.VERIFIED_METADATA_CACHE_ENTRIES == 16
    assert cb.PRIORITY_TRADE_DATE_MEMO_ENTRIES == 512
    assert cb.PRIORITY_DELIVERED_MEMO_ENTRIES == 64

    with cb._METADATA_CACHE_LOCK:
        cb._METADATA_CACHE.clear()

    source_id = "collector-tw-tpex-price-history"
    files: dict[str, bytes] = {}
    entries: list[dict[str, str]] = []

    # Historical bundle at partial offset 2026-11-11T12:35:01Z#backfill-2026-10-28|items=804 (8,993,131 metadata bytes).
    hist_files, hist_entry, _ = _rc2_tpex_bundle(
        "backfill-2026-10-28",
        "2026-11-11",
        "2026-11-11T12:35:01Z",
        "2026-10-28",
        n_rows=868,
        tag="oct28-backfill",
        manifest_target_bytes=2_345_000,
        items_target_bytes=8_993_131 - 2_345_000,
    )
    files.update(hist_files)
    entries.append(hist_entry)

    # 3 earlier-session runs fetched on 2026-11-20 carrying trade_date 2026-11-19 (digest groups 2 and 1).
    for run_id, finished_at, tag in (
        ("run-20261120T001802Z", "2026-11-20T00:18:02Z", "nov19-early"),
        ("close-2026-11-20-0511", "2026-11-20T05:11:13Z", "nov19-close"),
        ("run-20261120T061626Z", "2026-11-20T06:16:26Z", "nov19-close"),
    ):
        c_files, c_entry, _ = _rc2_tpex_bundle(
            run_id, "2026-11-20", finished_at, "2026-11-19", n_rows=16, tag=tag
        )
        files.update(c_files)
        entries.append(c_entry)

    # 9 equivalent republished runs carrying trade_date 2026-11-20; the 4 measured runs match RC2 byte sizes
    # (5,674,342 + 16,081,983 = 21,756,325 bytes each; 4 * 21,756,325 = 87,025,300 bytes > 71,680,000 cap).
    measured_four = {
        "run-20261121T181640Z",
        "run-20261122T001805Z",
        "run-20261122T061626Z",
        "run-20261122T121941Z",
    }
    nov20_runs = (
        ("run-20261120T122009Z", "2026-11-20", "2026-11-20T12:20:09Z"),
        ("run-20261120T181629Z", "2026-11-20", "2026-11-20T18:16:29Z"),
        ("run-20261121T001805Z", "2026-11-21", "2026-11-21T00:18:05Z"),
        ("run-20261121T061617Z", "2026-11-21", "2026-11-21T06:16:17Z"),
        ("run-20261121T121953Z", "2026-11-21", "2026-11-21T12:19:53Z"),
        ("run-20261121T181640Z", "2026-11-21", "2026-11-21T18:16:40Z"),
        ("run-20261122T001805Z", "2026-11-22", "2026-11-22T00:18:05Z"),
        ("run-20261122T061626Z", "2026-11-22", "2026-11-22T06:16:26Z"),
        ("run-20261122T121941Z", "2026-11-22", "2026-11-22T12:19:41Z"),
    )
    nov20_hashes: dict[str, str] = {}
    measured_bytes_sum = 0
    for run_id, entry_date, finished_at in nov20_runs:
        is_measured = run_id in measured_four
        m_target = 5_674_342 if is_measured else 0
        i_target = 16_081_983 if is_measured else 0
        c_files, c_entry, item_hashes = _rc2_tpex_bundle(
            run_id,
            entry_date,
            finished_at,
            "2026-11-20",
            n_rows=16,
            tag="nov20-close",
            manifest_target_bytes=m_target,
            items_target_bytes=i_target,
        )
        if is_measured:
            base = f"bundles/{source_id}/{entry_date}/{run_id}"
            measured_bytes_sum += len(c_files[f"{base}/manifest.json"]) + len(c_files[f"{base}/items.jsonl"])
        files.update(c_files)
        entries.append(c_entry)
        nov20_hashes = item_hashes

    assert measured_bytes_sum == 87_025_300
    assert measured_bytes_sum > cb.VERIFIED_METADATA_CACHE_BYTES
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    files["status.json"] = json.dumps(
        {
            "sources": {
                source_id: {
                    "status": "ok",
                    "last_run_at": "2026-11-22T12:19:41Z",
                    "cadence_seconds": 21600,
                }
            }
        }
    ).encode("utf-8")

    clock = [0.0]
    lock = threading.Lock()
    reads: list[str] = []

    class ModeledRC2Transport(FakeTransport):
        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            data = super().read(relative_path, max_bytes=max_bytes)
            with lock:
                reads.append(relative_path)
                if relative_path.endswith(("manifest.json", "items.jsonl")):
                    # Proportional to RC2 measured 1977.4 ms for 21,756,325 metadata bytes.
                    clock[0] += len(data) * (1.9774 / 21_756_325)
                elif "/raw/" in relative_path:
                    clock[0] += 0.015
            return data

    monkeypatch.setattr(cb, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    transport = ModeledRC2Transport(files)

    def make_adapter():
        return CollectorBundleAdapter(
            connector_id=source_id,
            source_id=source_id,
            source_type="market",
            dataset="tw_price_daily",
            cadence_seconds=1800,
            max_records=32,
            attribution_required=True,
            raw_root=str(tmp_path / "store"),
            transport=transport,
            host=HOST,
        )

    adapter = make_adapter()
    # Write the retained existing priority receipt at 2026-11-21T18:16:40Z#run-20261121T181640Z
    # and the partial historical cursor at 2026-11-11T12:35:01Z#backfill-2026-10-28|items=804.
    priority_path = adapter._priority_key_path()
    priority_path.parent.mkdir(parents=True, exist_ok=True)
    priority_path.write_text(
        json.dumps(
            {
                "source_id": source_id,
                "key": "2026-11-21T18:16:40Z#run-20261121T181640Z",
                "trade_date": "2026-11-20",
                "delivered": len(nov20_hashes),
                "done": True,
                "held": ["2317", "2330", "2454"],
                "items": nov20_hashes,
            }
        ),
        encoding="utf-8",
    )
    cursor_0 = "2026-11-11T12:35:01Z#backfill-2026-10-28|items=804"
    cursor_path = adapter._resume_cursor_path()
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    cursor_path.write_text(
        json.dumps({"source_id": source_id, "cursor": cursor_0}),
        encoding="utf-8",
    )

    # Pull 1 (from cold caches): verifies equivalent republished candidates without downloading their 16.08 MB
    # items.jsonl files, updates priority key to run-20261122T121941Z, and advances backfill-2026-10-28|items=804.
    t0 = clock[0]
    pull_1 = adapter.pull(cursor=adapter.load_resume_cursor(), priority_symbols=("2330.TWO", "2317.TWSE", "2454.TWSE"))
    elapsed_1 = clock[0] - t0
    adapter.save_resume_cursor(pull_1)

    assert elapsed_1 < cb.COLLECTOR_REQUEST_READ_BUDGET_SECONDS
    assert pull_1.priority_key == "2026-11-22T12:19:41Z#run-20261122T121941Z"
    assert pull_1.priority_done is True
    assert len(pull_1.records) == 32
    assert {r.metadata["trade_date"] for r in pull_1.records} == {"2026-10-28"}
    assert pull_1.next_cursor == "2026-11-11T12:35:01Z#backfill-2026-10-28|items=836"
    assert pull_1.observed["continuation_pending"] is True
    assert pull_1.observed["newest_session_pending"] is False
    assert "collector_complete_boundary_unverified" not in pull_1.observed.get("reasons", ())
    assert json.loads(priority_path.read_text())["key"] == "2026-11-22T12:19:41Z#run-20261122T121941Z"
    # None of the 9 equivalent 2026-11-20 runs read items.jsonl, and the 2nd 2026-11-19 close run also skipped items.jsonl.
    for run_id, _, _ in nov20_runs:
        assert sum(1 for r in reads if f"/{run_id}/manifest.json" in r) == 1
        assert sum(1 for r in reads if f"/{run_id}/items.jsonl" in r) == 0
    assert sum(1 for r in reads if "/close-2026-11-20-0511/items.jsonl" in r) == 0

    # Force-load all 4 measured 21.75 MB runs (87,025,300 bytes > 71,680,000-byte _METADATA_CACHE cap)
    # to confirm _HISTORY_READING protects backfill-2026-10-28 in _METADATA_CACHE while priority runs evict.
    for entry in entries:
        if entry["run_id"] in measured_four:
            adapter._verified_metadata(transport, entry)
    with cb._METADATA_CACHE_LOCK:
        cached_bytes = sum(size for _, _, size in cb._METADATA_CACHE.values())
        cached_runs = {b.run_id for _, b, _ in cb._METADATA_CACHE.values()}
    assert cached_bytes <= cb.VERIFIED_METADATA_CACHE_BYTES
    assert "backfill-2026-10-28" in cached_runs

    # Now publish a new 6-hourly equivalent run (run-20261122T181640Z); previously verified runs evicted from
    # _METADATA_CACHE by the 71.68 MB cap must not be re-read, and backfill-2026-10-28 completes to the next boundary.
    new_files, new_entry, _ = _rc2_tpex_bundle(
        "run-20261122T181640Z",
        "2026-11-22",
        "2026-11-22T18:16:40Z",
        "2026-11-20",
        n_rows=16,
        tag="nov20-close",
        manifest_target_bytes=5_674_342,
        items_target_bytes=16_081_983,
    )
    files.update(new_files)
    entries.append(new_entry)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    reads.clear()
    t1 = clock[0]
    pull_2 = make_adapter().pull(
        cursor=adapter.load_resume_cursor(), priority_symbols=("2330.TWO", "2317.TWSE", "2454.TWSE")
    )
    elapsed_2 = clock[0] - t1
    adapter.save_resume_cursor(pull_2)

    assert elapsed_2 < cb.COLLECTOR_REQUEST_READ_BUDGET_SECONDS
    assert pull_2.priority_key == "2026-11-22T18:16:40Z#run-20261122T181640Z"
    assert len(pull_2.records) == 32
    assert pull_2.next_cursor == "2026-11-11T12:35:01Z#backfill-2026-10-28"
    # Zero metadata re-reads for all 12 prior candidates and zero metadata re-reads for backfill-2026-10-28!
    assert [r for r in reads if r.endswith(("manifest.json", "items.jsonl"))] == [
        f"bundles/{source_id}/2026-11-22/run-20261122T181640Z/manifest.json"
    ]


def test_priority_republish_preserves_row_identity_and_handles_revisions_changed_manifests_and_cold_restart(
    tmp_path, monkeypatch
):
    """Acceptance 1 & 3: positive complete pending input with held-symbol priority, equivalent republish,
    swapped item_id row identity with identical bundle_sha256, tampered manifest, revised data correction,
    resume after cold restart, and unverified empty input failing closed."""
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    with cb._METADATA_CACHE_LOCK:
        cb._METADATA_CACHE.clear()

    source_id = "collector-tw-tpex-price-history"
    hist_files, hist_entry, _ = _rc2_tpex_bundle(
        "backfill-2026-10-28", "2026-11-11", "2026-11-11T12:35:01Z", "2026-10-28", n_rows=6, tag="oct28"
    )
    nov20_files, nov20_entry, nov20_hashes = _rc2_tpex_bundle(
        "run-20261121T181640Z", "2026-11-21", "2026-11-21T18:16:40Z", "2026-11-20", n_rows=4, tag="nov20"
    )
    files = {**hist_files, **nov20_files}
    entries = [hist_entry, nov20_entry]
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    files["status.json"] = json.dumps(
        {"sources": {source_id: {"status": "ok", "last_run_at": "2026-11-21T18:16:40Z", "cadence_seconds": 21600}}}
    ).encode("utf-8")
    transport = _CountingTransport(files)

    def make_adapter(max_records=6):
        return CollectorBundleAdapter(
            connector_id=source_id,
            source_id=source_id,
            source_type="market",
            dataset="tw_price_daily",
            cadence_seconds=1800,
            max_records=max_records,
            attribution_required=True,
            raw_root=str(tmp_path / "store"),
            transport=transport,
            host=HOST,
        )

    # 1. Positive complete pending input: held symbol 2454 comes first, followed by remaining newest-session rows
    # and the first 2 historical rows (partial cursor |items=2).
    a = make_adapter(max_records=6)
    first = a.pull(cursor=None, priority_symbols=("2454.TWO",))
    a.save_resume_cursor(first)
    assert first.priority_done is True
    assert [r.metadata["symbol"] for r in first.records[:4]] == ["2454", "2330", "2317", "5003"]
    assert [r.metadata["trade_date"] for r in first.records] == [
        "2026-11-20",
        "2026-11-20",
        "2026-11-20",
        "2026-11-20",
        "2026-10-28",
        "2026-10-28",
    ]
    assert first.next_cursor == "2026-11-11T12:35:01Z#backfill-2026-10-28|items=2"
    for rec in first.records:
        assert rec.metadata["content_hash"].startswith("sha256:")
        assert rec.metadata["event_time"] <= rec.metadata["available_time"]

    # 2. Changed manifest with swapped item_id -> content_sha256 mapping but IDENTICAL sorted bundle_sha256:
    # must not be skipped as equivalent because verified row identity changed.
    swapped_files, swapped_entry, _ = _rc2_tpex_bundle(
        "run-20261122T001805Z", "2026-11-22", "2026-11-22T00:18:05Z", "2026-11-20", n_rows=4, tag="nov20"
    )
    swapped_base = f"bundles/{source_id}/2026-11-22/run-20261122T001805Z"
    swapped_manifest = json.loads(swapped_files[f"{swapped_base}/manifest.json"])
    swapped_manifest["items"][0]["item_id"], swapped_manifest["items"][1]["item_id"] = (
        swapped_manifest["items"][1]["item_id"],
        swapped_manifest["items"][0]["item_id"],
    )
    assert compute_bundle_sha256([m["content_sha256"] for m in swapped_manifest["items"]]) == nov20_entry["bundle_sha256"]
    swapped_files[f"{swapped_base}/manifest.json"] = json.dumps(swapped_manifest).encode("utf-8")
    files.update(swapped_files)
    files["bundles/index.json"] = json.dumps({"bundles": [*entries, swapped_entry]}).encode("utf-8")
    transport.reads.clear()
    swapped_pull = make_adapter(max_records=6).pull(
        cursor=a.load_resume_cursor(), priority_symbols=("2454.TWO",)
    )
    # Row identity mismatch forced items.jsonl verification and re-delivery of the 2 swapped item_ids.
    assert any(r.endswith("/run-20261122T001805Z/items.jsonl") for r in transport.reads)
    assert len([r for r in swapped_pull.records if r.metadata["trade_date"] == "2026-11-20"]) == 2

    # 3. Tampered manifest claiming the trusted bundle_sha256 in index.json fails closed.
    with cb._METADATA_CACHE_LOCK:
        cb._METADATA_CACHE.clear()
    bad_manifest = dict(swapped_manifest)
    bad_manifest["attribution"] = ""
    files[f"{swapped_base}/manifest.json"] = json.dumps(bad_manifest).encode("utf-8")
    with pytest.raises(SourceEvidenceError, match="requires attribution"):
        make_adapter(max_records=6).pull(cursor=a.load_resume_cursor(), priority_symbols=("2454.TWO",))

    # Restore valid equivalent republish run-20261122T001805Z and simulate cold restart.
    equiv_files, equiv_entry, _ = _rc2_tpex_bundle(
        "run-20261122T001805Z", "2026-11-22", "2026-11-22T00:18:05Z", "2026-11-20", n_rows=4, tag="nov20"
    )
    files.update(equiv_files)
    entries.append(equiv_entry)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    with cb._METADATA_CACHE_LOCK:
        cb._METADATA_CACHE.clear()
    assert not cb._PRIORITY_TRADE_DATE_MEMO and not cb._PRIORITY_DELIVERED_MEMO

    # 4. Resume after cold restart: priority receipt skips items.jsonl for equivalent republish, updates key,
    # and resumes historical backfill from |items=2 to |items=4.
    transport.reads.clear()
    resumed = make_adapter(max_records=2).pull(cursor=a.load_resume_cursor(), priority_symbols=("2454.TWO",))
    a.save_resume_cursor(resumed)
    assert resumed.priority_key == "2026-11-22T00:18:05Z#run-20261122T001805Z"
    assert not any(r.endswith("/run-20261122T001805Z/items.jsonl") for r in transport.reads)
    assert [r.metadata["trade_date"] for r in resumed.records] == ["2026-10-28", "2026-10-28"]
    assert resumed.next_cursor == "2026-11-11T12:35:01Z#backfill-2026-10-28|items=4"

    # 5. Revised data (correction to 2330 close price in run-20261122T061626Z): verifies items.jsonl and raw file,
    # delivers only the corrected 2330 record for 2026-11-20 plus the final 2 historical rows of 2026-10-28.
    rev_files, rev_entry, _ = _rc2_tpex_bundle(
        "run-20261122T061626Z", "2026-11-22", "2026-11-22T06:16:26Z", "2026-11-20", n_rows=4, tag="nov20"
    )
    rev_base = f"bundles/{source_id}/2026-11-22/run-20261122T061626Z"
    rev_manifest = json.loads(rev_files[f"{rev_base}/manifest.json"])
    rev_rows = [json.loads(line) for line in rev_files[f"{rev_base}/items.jsonl"].decode("utf-8").splitlines()]
    old_raw_path = rev_manifest["items"][0]["raw_path"]
    raw_doc = json.loads(rev_files.pop(f"{rev_base}/{old_raw_path}").decode("utf-8"))
    raw_doc["record"]["close"] = 999.0
    new_raw_bytes = json.dumps(raw_doc, sort_keys=True).encode("utf-8")
    new_sha = hashlib.sha256(new_raw_bytes).hexdigest()
    rev_manifest["items"][0]["content_sha256"] = new_sha
    rev_manifest["items"][0]["raw_path"] = f"raw/{new_sha}.json"
    rev_manifest["items"][0]["bytes"] = len(new_raw_bytes)
    rev_manifest["bundle_sha256"] = compute_bundle_sha256([m["content_sha256"] for m in rev_manifest["items"]])
    rev_entry["bundle_sha256"] = rev_manifest["bundle_sha256"]
    rev_rows[0]["close"] = 999.0
    rev_files[f"{rev_base}/raw/{new_sha}.json"] = new_raw_bytes
    rev_files[f"{rev_base}/manifest.json"] = json.dumps(rev_manifest).encode("utf-8")
    rev_files[f"{rev_base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rev_rows).encode("utf-8")
    files.update(rev_files)
    entries.append(rev_entry)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")

    corrected = make_adapter(max_records=4).pull(cursor=a.load_resume_cursor(), priority_symbols=("2454.TWO",))
    a.save_resume_cursor(corrected)
    assert corrected.priority_key == "2026-11-22T06:16:26Z#run-20261122T061626Z"
    nov20_corrected = [r for r in corrected.records if r.metadata["trade_date"] == "2026-11-20"]
    assert len(nov20_corrected) == 1
    assert nov20_corrected[0].metadata["symbol"] == "2330"
    assert nov20_corrected[0].metadata["normalized_row"]["close"] == 999.0
    assert corrected.complete is True
    assert corrected.next_cursor == "2026-11-22T06:16:26Z#run-20261122T061626Z"

    # 6. Unverified empty input fails closed through execute_provider_owned_adapter and never advances cursor/state.
    unverified_dir = tmp_path / "unverified_store"
    partial_files, partial_entry, _ = _rc2_tpex_bundle(
        "run-partial", "2026-11-22", "2026-11-22T12:00:00Z", "2026-11-20", n_rows=0, tag="partial"
    )
    p_base = f"bundles/{source_id}/2026-11-22/run-partial"
    p_manifest = json.loads(partial_files[f"{p_base}/manifest.json"])
    p_manifest["status"] = "partial"
    partial_entry["status"] = "partial"
    partial_files[f"{p_base}/manifest.json"] = json.dumps(p_manifest).encode("utf-8")
    partial_files["bundles/index.json"] = json.dumps({"bundles": [partial_entry]}).encode("utf-8")
    partial_files["status.json"] = json.dumps(
        {"sources": {source_id: {"status": "complete", "last_run_at": "2026-11-22T12:00:00Z", "cadence_seconds": 21600}}}
    ).encode("utf-8")
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: FakeTransport(partial_files))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(unverified_dir))
    unverified_adapter = CollectorBundleAdapter(
        connector_id=source_id,
        source_id=source_id,
        source_type="market",
        dataset="tw_price_daily",
        cadence_seconds=1800,
        max_records=10,
        attribution_required=True,
        raw_root=str(unverified_dir),
        host=HOST,
    )
    with cb.deferred_collector_acknowledgement():
        unverified_result = execute_provider_owned_adapter(
            connector=unverified_adapter.connector(),
            fetch={
                "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
                "adapter_config": {
                    "source_id": source_id,
                    "source_type": "market",
                    "dataset": "tw_price_daily",
                    "cadence_seconds": 1800,
                    "attribution_required": True,
                    "raw_root": str(unverified_dir),
                    "host": HOST,
                },
                "request": {},
                "max_records": 10,
            },
            trace_id="rc2-unverified-empty",
            preserve_collector_outcome=True,
        )
    assert unverified_result.records == ()
    assert unverified_result.complete is False
    assert unverified_result.no_new_data is False
    assert "collector_complete_boundary_unverified" in unverified_result.observed["reasons"]
    assert not unverified_adapter._resume_cursor_path().exists()
    assert not unverified_adapter._priority_key_path().exists()



def _real_status_bundle(tmp_path, monkeypatch, *, day='2026-11-10', fetched='2026-11-29T01:00:00Z'):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'deploy' / 'collector'))
    from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config
    from collector_stack.fetchers import FetchResponse, FixtureTransport
    from collector_stack.runner import CollectorRunner
    from collector_stack.privacy import AuthorHasher

    source = 'collector-tw-twse-price-history'
    body = (Path(__file__).resolve().parents[3] / 'deploy/collector/tests/fixtures/twse_mi_index_20261110.json').read_bytes()
    transport = FixtureTransport()
    transport.register('https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX', lambda url: FetchResponse(
        requested_url=url, final_url=url, http_status=200, body=body, headers={}))
    salt = tmp_path / 'salt'; salt.write_bytes(b'unit-test-salt-at-least-32-bytes-long')
    runner = CollectorRunner(load_collector_config(DEFAULT_POLICY_PATH), root_dir=tmp_path / 'collector',
                             transport=transport, hasher=AuthorHasher.from_file(salt))
    outcome = runner.run_source(source, run_id=f'status-recollect-{day}', started_at=fetched, finished_at=fetched,
                                collect_kwargs={'dates': [day], 'status_only': True, 'symbols_filter': None})
    assert outcome.status == 'complete'
    root = tmp_path / 'collector'
    files = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    entries = json.loads(files['bundles/index.json'])['bundles']
    return files, entries[0]


def test_status_only_bundle_uses_normal_intake_without_price_writes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.candidate_pool_market_feed import _status_captures

    files, entry = _real_status_bundle(tmp_path, monkeypatch)
    a = adapter_for(files, [entry], tmp_path, source_id='collector-tw-twse-price-history', source_type='market',
                    dataset='tw_price_daily')
    result = a.pull(max_records=1)
    assert len(result.records) == 1
    record = result.records[0]
    assert record.metadata['dataset'] == 'tw_market_status_capture'
    assert 'close' not in record.metadata['normalized_row']
    store = tmp_path / 'market'
    manifest = MarketDataStorageWriter(store).write_run(
        result=SimpleNamespace(records=list(result.records), run=SimpleNamespace(ingest_run_id='status-intake')),
        connector=a.connector())
    assert manifest.to_dict()['summary']['normalized_row_count'] == 1
    assert not list((store / 'normalized' / 'tw_price_daily').rglob('*'))
    assert not list((store / 'normalized' / 'tw_market_status_capture').rglob('*'))
    assert not list((store / 'daily_bars' / '_manifest').glob('*.json'))
    [capture] = list(_status_captures(list((store / 'keyed' / 'tw_market_status_capture').rglob('part-*.jsonl.gz'))))
    assert capture[0] == ('2026-11-10', 'TWSE') and capture[1]['status_known']


def test_identical_suspension_bundle_redelivery_writes_zero_files_and_keeps_healthy_boundary(tmp_path, monkeypatch):
    """AC1 & AC7: re-delivering an identical suspension collector bundle writes zero new files and
    zero new bytes across raw/, normalized/, and keyed/, advances cursor cleanly, and stays healthy
    on subsequent boundary revalidation; a later bundle with a new endDate still records new coverage."""
    from types import SimpleNamespace
    from services.source_ingestion.connectors.collector_bundle import _DEFER_ACK
    from services.source_ingestion.daily_bars_store import KEYED_DATASETS, KeyedDatasetStore, valid_keyed_survivorship_summary
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    ep1 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261110&response=json"
    ep2 = "https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate=20260101&endDate=20261111&response=json"

    def _susp_bundle(run_id: str, finished: str, ep: str):
        raw_bytes = json.dumps({"title": "TWTAWU", "row": [1, "2314", "台揚", "115/11/10", "8:00", "115/11/11", "8:00"]},
                               ensure_ascii=False, sort_keys=True).encode("utf-8")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        item = {
            "id": "twse-suspension-2314-2026-11-10-2026-11-11-1",
            "url": ep,
            "fetched_at": finished,
            "published_at": "2026-11-10T05:30:00Z",
            "text": "TWSE TWTAWU 2314",
            "lang": "zh-TW",
            "dataset": "tw_trading_suspension",
            "venue": "TWSE",
            "exchange": "TWSE",
            "symbol": "2314",
            "security_name": "台揚",
            "trade_date": "2026-11-10",
            "suspended_date": "2026-11-10",
            "resumed_date": "2026-11-11",
            "api_endpoint": ep,
        }
        bsha = compute_bundle_sha256([sha])
        manifest = {
            "schema_version": "collector_bundle.v1",
            "source_id": "collector-tw-trading-suspension",
            "run_id": run_id,
            "date": "2026-11-10",
            "started_at": finished,
            "finished_at": finished,
            "status": "complete",
            "terms_ref": "terms://twse",
            "robots_decision": "allow",
            "attribution": "TWSE",
            "collector_version": "1.0.0",
            "fetch_policy_hash": "f" * 64,
            "bundle_sha256": bsha,
            "items": [{
                "item_id": item["id"], "url": ep, "content_sha256": sha,
                "http_status": 200, "raw_path": f"raw/{sha}.json", "bytes": len(raw_bytes),
            }],
        }
        prefix = f"bundles/collector-tw-trading-suspension/2026-11-10/{run_id}"
        bfiles = {
            f"{prefix}/manifest.json": json.dumps(manifest).encode("utf-8"),
            f"{prefix}/items.jsonl": (json.dumps(item) + "\n").encode("utf-8"),
            f"{prefix}/raw/{sha}.json": raw_bytes,
        }
        entry = {
            "source_id": "collector-tw-trading-suspension", "date": "2026-11-10", "run_id": run_id,
            "status": "complete", "finished_at": finished, "bundle_sha256": bsha,
            "manifest_path": f"{prefix}/manifest.json", "items_path": f"{prefix}/items.jsonl",
        }
        return bfiles, entry

    f1, e1 = _susp_bundle("run-1", "2026-11-10T07:05:00Z", ep1)
    f2, e2 = _susp_bundle("run-2", "2026-11-10T08:05:00Z", ep1)  # identical bundle!
    f3, e3 = _susp_bundle("run-3", "2026-11-11T07:05:00Z", ep2)  # new endDate!

    store_root = tmp_path / "transport" / "store"
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(store_root))

    def _run_pull(files, entries, cursor=None):
        latest_finished = entries[-1]["finished_at"]
        status_doc = {
            "schema_version": "collector_status.v1",
            "collector_version": "1.0.0",
            "sources": {
                "collector-tw-trading-suspension": {
                    "source_id": "collector-tw-trading-suspension",
                    "status": "ok",
                    "last_run_at": latest_finished,
                    "last_status": "complete",
                    "last_run_id": entries[-1]["run_id"],
                },
            },
        }
        all_files = {**files, "status.json": json.dumps(status_doc).encode("utf-8")}
        a = adapter_for(all_files, entries, tmp_path / "transport",
                        source_id="collector-tw-trading-suspension", source_type="market",
                        dataset="tw_trading_suspension", cadence_seconds=10**8)
        token = _DEFER_ACK.set(True)
        try:
            res = a.pull(cursor=cursor, max_records=100)
            if res.records:
                MarketDataStorageWriter(store_root).write_run(
                    result=SimpleNamespace(records=list(res.records), run=SimpleNamespace(ingest_run_id=f"ing-{entries[-1]['run_id']}")),
                    connector=a.connector(),
                )
            if res.delivery is not None:
                res.delivery.acknowledge()
            return res
        finally:
            _DEFER_ACK.reset(token)

    # 1. First bundle ingests into keyed store and writes raw boundary.
    res1 = _run_pull(f1, [e1])
    assert len(res1.records) == 1 and res1.complete is True
    assert not (store_root / "normalized").exists()
    snap_before = {p: (p.stat().st_size, p.stat().st_mtime_ns)
                   for p in store_root.rglob("*") if p.is_file() and p.name != ".lock"}

    # 2. Identical re-delivered bundle writes ZERO new files and ZERO new bytes!
    res2 = _run_pull({**f1, **f2}, [e1, e2], cursor=res1.next_cursor)
    assert res2.records == () and res2.no_new_data is True and res2.complete is True
    assert res2.next_cursor != res1.next_cursor
    snap_after = {p: (p.stat().st_size, p.stat().st_mtime_ns)
                  for p in store_root.rglob("*") if p.is_file() and p.name != ".lock"}
    assert snap_after == snap_before

    # 3. Subsequent boundary revalidation at cursor=res2.next_cursor stays healthy with zero writes.
    res2_check = _run_pull({**f1, **f2}, [e1, e2], cursor=res2.next_cursor)
    assert res2_check.records == () and res2_check.no_new_data is True
    assert res2_check.observed["health_state"] == "healthy"
    assert {p: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in store_root.rglob("*") if p.is_file() and p.name != ".lock"} == snap_before

    # 4. New bundle with endDate=20261111 is NOT skipped and records 2026-11-11 coverage without rewriting 2026-11-10.
    res3 = _run_pull({**f1, **f2, **f3}, [e1, e2, e3], cursor=res2.next_cursor)
    assert len(res3.records) == 1
    susp_store = KeyedDatasetStore(store_root, KEYED_DATASETS["tw_trading_suspension"])
    cov_summary = valid_keyed_survivorship_summary(susp_store.read_manifest("2026-11-11"), base_dir=susp_store.base)
    assert cov_summary is not None and cov_summary["windows"]["TWSE"] == [["2026-01-01", "2026-11-11", ep2]]


def test_newest_price_precedes_recollection_even_with_later_fetch_timestamp(tmp_path, monkeypatch):
    from services.source_ingestion.tests.test_collector_newest_session_progress import recorded_run

    backlog, old = _real_status_bundle(tmp_path, monkeypatch)
    newest, new = recorded_run(count=2, day='2026-11-27', fetched='2026-11-27T12:00:00Z')
    a = adapter_for({**backlog, **newest}, [old, new], tmp_path,
                    source_id='collector-tw-twse-price-history', source_type='market', dataset='tw_price_daily',
                    cadence_seconds=600)
    first = a.pull(max_records=1)
    assert first.records[0].metadata['normalized_row']['trade_date'] == '2026-11-27'
    assert first.priority_trade_date == '2026-11-27' and not first.priority_done
    a.save_resume_cursor(first)
    second = a.pull(cursor=first.next_cursor, max_records=1)
    assert second.records[0].metadata['normalized_row']['trade_date'] == '2026-11-27'
    a.save_resume_cursor(second)
    third = a.pull(cursor=second.next_cursor, max_records=1)
    assert third.records[0].metadata['dataset'] == 'tw_market_status_capture'


def test_configured_provider_entry_accepts_status_bundle(tmp_path, monkeypatch):
    files, _ = _real_status_bundle(tmp_path, monkeypatch)
    _, records = pull_regime_records(files, tmp_path, monkeypatch, 'collector-tw-twse-price-history')
    assert len(records) == 1 and records[0].metadata['dataset'] == 'tw_market_status_capture'


def _gdelt_bundle(published_a="2026-11-13T15:15:00Z", fetched="2026-11-13T15:11:21Z"):
    files, entry, _ = make_bundle(source_id="collector-gdelt", run_id="run-g", date="2026-11-13",
                                  finished="2026-11-13T15:20:00Z", fetched=fetched)
    base = "bundles/collector-gdelt/2026-11-13/run-g"
    rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].decode().splitlines()]
    rows[0]["published_at"] = published_a  # GDELT batch label after fetched_at
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    return files, entry


def test_nonmarket_pit_violating_item_is_rejected_alone_and_cursor_advances(tmp_path):
    files, entry = _gdelt_bundle()
    adapter = adapter_for(files, [entry], tmp_path, source_id="collector-gdelt", source_type="news",
                          platform=None, publisher="gdelt")
    result = adapter.pull()
    assert [r.source_id.split(":")[2] for r in result.records] == ["b"]
    assert result.observed["rejected_item_count"] == 1
    rej = result.observed["rejected_items"][0]
    assert rej["item_id"] == "a" and rej["run_id"] == "run-g" and "available_time" in rej["detail"]
    assert result.next_cursor.endswith("#run-g")
    # repeated pulls from the advanced cursor neither fail nor redeliver
    assert len(adapter.pull(cursor=result.next_cursor).records) == 0


def test_nonmarket_bundle_with_all_items_rejected_is_acknowledged(tmp_path):
    files, entry = _gdelt_bundle()
    base = "bundles/collector-gdelt/2026-11-13/run-g"
    rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].decode().splitlines()]
    for r in rows:
        r["published_at"] = "2026-11-13T15:15:00Z"
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    adapter = adapter_for(files, [entry], tmp_path, source_id="collector-gdelt", source_type="news",
                          platform=None, publisher="gdelt")
    result = adapter.pull()
    assert result.records == () and result.observed["rejected_item_count"] == 2
    assert result.next_cursor.endswith("#run-g")


def _all_rejected(files):
    base = "bundles/collector-gdelt/2026-11-13/run-g"
    rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].splitlines()]
    for r in rows:
        r["published_at"] = "2026-11-13T15:15:00Z"
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    return files


def _gdelt_scheduled(tmp_path, monkeypatch, *, all_rejected=False, max_records=100):
    # Real provider adapter -> ConfiguredConnectorFetcher -> scheduler, as deployed.
    import services.source_ingestion.connectors.collector_bundle as module
    from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter
    files, entry = _gdelt_bundle()
    if all_rejected:
        _all_rejected(files)
    files["status.json"] = json.dumps({"sources": {"collector-gdelt": {
        "status": "ok", "last_run_at": entry["finished_at"], "last_run_id": entry["run_id"]}}}).encode()
    adapter = replace(adapter_for(files, [entry], tmp_path, source_id="collector-gdelt", source_type="news",
                                  platform=None, publisher="gdelt"), connector_id="conn-truth")
    real = module.observed_from_collector_status
    monkeypatch.setattr(module, "observed_from_collector_status", lambda *a, **kw: real(
        *a, **{**kw, "now": datetime(2026, 11, 13, 15, 21, tzinfo=timezone.utc)}))
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: adapter.transport)
    store = JsonlConfiguredConnectorStore(tmp_path / "configured.jsonl")
    store.upsert_config(adapter.connector(), {
        "mode": "provider_owned_adapter", "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
        "adapter_config": {"source_id": "collector-gdelt", "source_type": "news", "publisher": "gdelt",
                           "host": adapter.host, "raw_root": adapter.raw_root}, "max_records": max_records})
    return adapter, store


@pytest.mark.parametrize("all_rejected", [False, True])
def test_nonmarket_rejection_scheduler_ticks_never_dead_letter(tmp_path, monkeypatch, all_rejected):
    from services.source_ingestion.tests.test_collector_outcome_truth import run_scheduler
    _, store = _gdelt_scheduled(tmp_path, monkeypatch, all_rejected=all_rejected)
    for tick in range(3):
        result = run_scheduler(tmp_path, store)
        assert result.run.status.value == "completed" and not result.dlq_entries, tick
        assert result.watermark.value.endswith("#run-g")
        outcome = JsonlConfiguredConnectorStore(store.path).get_fetch_state("conn-truth")["collector_outcome"]
        if tick == 0:
            assert [r["item_id"] for r in outcome["observed"]["rejected_items"]] == (
                ["a", "b"] if all_rejected else ["a"])
            assert outcome["no_new_data"] is all_rejected
        else:
            assert outcome["no_new_data"] is True and outcome["observed"]["health_state"] == "healthy"


@pytest.mark.parametrize("all_rejected", [False, True])
def test_nonmarket_rejection_prefix_cut_by_output_cap_progresses_across_ticks(tmp_path, monkeypatch, all_rejected):
    # Review P1: max_records=1 cuts the complete bundle after rejected "a" (no deadline, no
    # rejection bound). The rejected prefix is acknowledged; each rejection is recorded once.
    from services.source_ingestion.tests.test_collector_outcome_truth import run_scheduler
    _, store = _gdelt_scheduled(tmp_path, monkeypatch, all_rejected=all_rejected, max_records=1)
    seen, delivered = [], []
    for _ in range(3):
        run = run_scheduler(tmp_path, store)
        assert run.run.status.value == "completed" and not run.dlq_entries
        outcome = JsonlConfiguredConnectorStore(store.path).get_fetch_state("conn-truth")["collector_outcome"]
        seen.extend(r["item_id"] for r in outcome["observed"].get("rejected_items", ()))
        delivered.extend(r.source_id.split(":")[2] for r in run.records)
    assert seen == (["a", "b"] if all_rejected else ["a"])
    assert delivered == ([] if all_rejected else ["b"])
    assert run.watermark.value.endswith("#run-g")
    assert outcome["no_new_data"] is True


def test_nonmarket_rejected_item_raw_is_still_hash_verified_and_never_stored(tmp_path):
    files, entry = _gdelt_bundle()
    raw_a = next(k for k, v in files.items() if v == b"<html>post a</html>")
    good = adapter_for(dict(files), [entry], tmp_path / "ok", source_id="collector-gdelt", source_type="news",
                       platform=None, publisher="gdelt")
    good.pull()
    stored = {p.read_bytes() for p in Path(good.raw_root).rglob("*.html")}
    assert stored == {b"<html>post b</html>"}  # rejected raw is never stored
    files[raw_a] = b"tampered"
    bad = adapter_for(files, [entry], tmp_path / "bad", source_id="collector-gdelt", source_type="news",
                      platform=None, publisher="gdelt")
    with pytest.raises(SourceEvidenceError, match="hash mismatch"):
        bad.pull()


def test_nonmarket_rejection_overflow_records_every_rejection_across_pulls(tmp_path):
    files, entries = {}, []
    for n in range(26):
        part, entry = _gdelt_bundle()
        run = f"run-g-{n:02d}"
        entries.append({**entry, "run_id": run})
        for name, data in _all_rejected(part).items():
            if name.endswith("/manifest.json"):
                data = json.dumps({**json.loads(data), "run_id": run}).encode()
            files[name.replace("/run-g/", f"/{run}/")] = data
    adapter = adapter_for(files, entries, tmp_path, source_id="collector-gdelt", source_type="news",
                          platform=None, publisher="gdelt")
    first = adapter.pull()
    assert first.observed["rejected_item_count"] == len(first.observed["rejected_items"]) == 50
    assert first.next_cursor.endswith("#run-g-24") and first.no_new_data and not first.complete
    second = adapter.pull(cursor=first.next_cursor)
    assert [(r["run_id"], r["item_id"]) for r in second.observed["rejected_items"]] == [
        ("run-g-25", "a"), ("run-g-25", "b")]
    assert second.next_cursor.endswith("#run-g-25") and second.complete


def _read_pressure(monkeypatch, adapter, after):
    # Advance the monotonic clock past the read budget right after a chosen raw read.
    import types
    import time as real_time
    import services.source_ingestion.connectors.collector_bundle as module
    clock = [real_time.monotonic()]
    monkeypatch.setattr(module, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    real_read = adapter.transport.read

    def read(path, **kwargs):
        data = real_read(path, **kwargs)
        if "/raw/" in path and after(path):
            clock[0] += 10_000.0
        return data

    monkeypatch.setattr(adapter.transport, "read", read)


@pytest.mark.parametrize("cut", ["between_bundles", "inside_next_bundle"])
def test_nonmarket_rejection_only_prefix_survives_deadline_across_scheduler_ticks(tmp_path, monkeypatch, cut):
    # All-rejected run-g, then a later complete run-g2 (also all rejected when the cut is inside it:
    # the deadline stops its ordered raw check after the first row).
    from services.source_ingestion.tests.test_collector_outcome_truth import run_scheduler
    adapter, store = _gdelt_scheduled(tmp_path, monkeypatch, all_rejected=True)
    files, entry2, _ = make_bundle(source_id="collector-gdelt", run_id="run-g2", date="2026-11-13",
                                   finished="2026-11-13T15:40:00Z", fetched="2026-11-13T15:35:00Z")
    base = "bundles/collector-gdelt/2026-11-13/run-g2"
    if cut == "inside_next_bundle":
        rows = [json.loads(x) for x in files[f"{base}/items.jsonl"].decode().splitlines()]
        for r in rows:
            r["published_at"] = "2026-11-13T15:45:00Z"
        files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r) for r in rows).encode()
    index = json.loads(adapter.transport.files["bundles/index.json"])
    adapter.transport.files.update(files)
    adapter.transport.files["bundles/index.json"] = json.dumps({"bundles": [*index["bundles"], entry2]}).encode()
    adapter.transport.files["status.json"] = json.dumps({"sources": {"collector-gdelt": {
        "status": "ok", "last_run_at": entry2["finished_at"], "last_run_id": entry2["run_id"]}}}).encode()
    reads: list[str] = []

    def after(path):
        reads.append(path)
        if cut == "between_bundles":  # deadline spent right after run-g's last rejected raw verified
            return "/run-g/" in path and sum("/run-g/" in p for p in reads) == 2
        return "/run-g2/" in path and sum("/run-g2/" in p for p in reads) == 1

    _read_pressure(monkeypatch, adapter, after)
    first = run_scheduler(tmp_path, store)
    assert first.run.status.value == "completed" and not first.dlq_entries and first.records == ()
    outcome = JsonlConfiguredConnectorStore(store.path).get_fetch_state("conn-truth")["collector_outcome"]
    assert outcome["no_new_data"] is True and outcome["complete"] is False
    assert outcome["observed"]["continuation_pending"] is True
    assert "collector_rejection_deadline_continuation" in outcome["observed"]["reasons"]
    if cut == "between_bundles":
        assert first.watermark.value.endswith("#run-g")
        assert [(r["run_id"], r["item_id"]) for r in outcome["observed"]["rejected_items"]] == [
            ("run-g", "a"), ("run-g", "b")]
    else:  # verified per-item progress inside the second bundle is kept
        assert first.watermark.value.endswith("#run-g2|items=1")
        assert [(r["run_id"], r["item_id"]) for r in outcome["observed"]["rejected_items"]] == [
            ("run-g", "a"), ("run-g", "b"), ("run-g2", "a")]
    later = run_scheduler(tmp_path, store)  # continues from the acknowledged prefix
    assert later.run.status.value == "completed" and not later.dlq_entries
    assert later.watermark.value.endswith("#run-g2")
    outcome = JsonlConfiguredConnectorStore(store.path).get_fetch_state("conn-truth")["collector_outcome"]
    if cut == "inside_next_bundle":
        assert later.records == ()
        assert [(r["run_id"], r["item_id"]) for r in outcome["observed"]["rejected_items"]] == [("run-g2", "b")]
    else:
        assert sorted(r.source_id.split(":")[2] for r in later.records) == ["a", "b"]
    steady = run_scheduler(tmp_path, store)
    assert steady.run.status.value == "completed" and not steady.dlq_entries and steady.records == ()
    assert JsonlConfiguredConnectorStore(store.path).get_fetch_state("conn-truth")["collector_outcome"]["no_new_data"]


def test_first_rejected_bundle_progresses_per_item_under_read_budget(tmp_path, monkeypatch):
    # Review P1: the first pending bundle holds two rejected items and every raw read spends
    # the whole budget. Each scheduler tick keeps its hash-verified rejection progress.
    from services.source_ingestion.tests.test_collector_outcome_truth import run_scheduler
    adapter, store = _gdelt_scheduled(tmp_path, monkeypatch, all_rejected=True)
    _read_pressure(monkeypatch, adapter, lambda path: True)
    seen = []
    for _ in range(3):
        run = run_scheduler(tmp_path, store)
        assert run.run.status.value == "completed" and not run.dlq_entries and run.records == ()
        outcome = JsonlConfiguredConnectorStore(store.path).get_fetch_state("conn-truth")["collector_outcome"]
        seen.extend(r["item_id"] for r in outcome["observed"].get("rejected_items", ()))
        assert outcome["no_new_data"] is True
    assert seen == ["a", "b"]  # each rejection recorded exactly once
    assert run.watermark.value.endswith("#run-g")


def test_first_bundle_mixed_rows_keep_manifest_order_under_read_budget(tmp_path, monkeypatch):
    # Rejected "a" before kept "b": the cut after "a" acknowledges only "a"; "b" lands next tick.
    from services.source_ingestion.tests.test_collector_outcome_truth import run_scheduler
    adapter, store = _gdelt_scheduled(tmp_path, monkeypatch)
    _read_pressure(monkeypatch, adapter, lambda path: True)
    first = run_scheduler(tmp_path, store)
    assert first.run.status.value == "completed" and not first.dlq_entries and first.records == ()
    assert first.watermark.value.endswith("#run-g|items=1")
    second = run_scheduler(tmp_path, store)
    assert not second.dlq_entries and [r.source_id.split(":")[2] for r in second.records] == ["b"]
    assert second.watermark.value.endswith("#run-g")
    stored = {p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.read_bytes().startswith(b"<html>")}
    assert stored == {b"<html>post b</html>"}  # rejected raw is never stored


def test_nonmarket_connector_fault_still_fails_the_pull(tmp_path, monkeypatch):
    # Owner B1: a connector allowed-use fault is not a per-item rejection. It fails the pull
    # with no cursor advance and nothing acknowledged, even on a bundle with a PIT-late item.
    from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter
    files, entry = _gdelt_bundle()
    adapter = adapter_for(files, [entry], tmp_path, source_id="collector-gdelt", source_type="news",
                          platform=None, publisher="gdelt")
    real = CollectorBundleAdapter.connector

    def unsafe(self):
        c = real(self)
        return replace(c, license_policy=replace(c.license_policy, allowed_use=("research", "broker_execution")))

    monkeypatch.setattr(CollectorBundleAdapter, "connector", unsafe)
    with pytest.raises(SourceEvidenceError, match="allowed_use"):
        adapter.pull()
    assert not list(Path(adapter.raw_root).rglob("*.html"))
    assert not list(Path(adapter.raw_root).rglob("resume_cursor*"))


# ---------------------------------------------------------------------------
# DISCOVERY-W2-COMMUNITY-THEME-HANDOFF-20261204 (SD §8.2 / §8.5)
# ---------------------------------------------------------------------------


def _make_social_theme_bundle(
    posts: list[dict],
    *,
    source_id: str = "collector-tw-ptt-stock",
    run_id: str = "run-w47",
    date: str = "2026-11-18",
    finished: str = "2026-11-18T09:05:00Z",
    status: str = "complete",
    terms_ref: str = "https://www.ptt.cc/robots.txt (read 2026-11-10)",
    robots_decision: str = "allowed",
    attribution: str | None = None,
):
    manifest_items, rows, files = [], [], {}
    base = f"bundles/{source_id}/{date}/{run_id}"
    for p in posts:
        item_id = p["id"]
        raw_bytes = json.dumps({"id": item_id, "text": p["text"]}, ensure_ascii=False).encode("utf-8")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        manifest_items.append({
            "item_id": item_id,
            "url": p.get("url") or f"https://www.ptt.cc/bbs/Stock/{item_id}.html",
            "http_status": 200,
            "content_sha256": sha,
            "raw_path": f"raw/{sha}.json",
            "bytes": len(raw_bytes),
        })
        rows.append({
            "id": item_id,
            "url": p.get("url") or f"https://www.ptt.cc/bbs/Stock/{item_id}.html",
            "fetched_at": p.get("fetched_at") or f"{date}T09:00:00Z",
            "published_at": p.get("published_at") or f"{date}T08:00:00Z",
            "text": p["text"],
            "title": p.get("title") or p["text"][:80],
            "lang": "zh-TW",
            "hashed_author": p.get("hashed_author") or hashlib.sha256(f"author-{item_id}".encode()).hexdigest(),
            "metrics": p.get("metrics") or {"push_count": 20, "sentiment": "bullish"},
            **({"symbols": p["symbols"]} if "symbols" in p else {}),
        })
        files[f"{base}/raw/{sha}.json"] = raw_bytes
    manifest = {
        "schema_version": "collector_bundle.v1",
        "source_id": source_id,
        "run_id": run_id,
        "collector_version": "1.0.0",
        "started_at": f"{date}T09:00:00Z",
        "finished_at": finished,
        "fetch_policy_hash": "fph-theme",
        "robots_decision": robots_decision,
        "terms_ref": terms_ref,
        "items": manifest_items,
        "status": status,
        "bundle_sha256": compute_bundle_sha256([m["content_sha256"] for m in manifest_items]),
    }
    if attribution:
        manifest["attribution"] = attribution
    files[f"{base}/manifest.json"] = json.dumps(manifest).encode("utf-8")
    files[f"{base}/items.jsonl"] = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows).encode("utf-8")
    entry = {
        "source_id": source_id,
        "date": date,
        "run_id": run_id,
        "finished_at": finished,
        "status": status,
        "bundle_sha256": manifest["bundle_sha256"],
    }
    return files, entry, manifest


def test_weekly_community_theme_closed_week_availability_and_daily_features_preserved(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb

    monkeypatch.setattr(cb, "stored_instrument_authority", lambda *a: pytest.fail("unexpected price scan"))
    posts = [
        {
            "id": "ptt-1",
            "title": "台積電月營收創高 外資調升目標價",
            "text": "台積電月營收創高，先進製程產能滿載，外資連續買超帶動半導體族群上攻。",
            "symbols": ["2330.TW"],
            "metrics": {"push_count": 85, "sentiment": "bullish"},
        },
        {
            "id": "ptt-2",
            "title": "AI伺服器供應鏈法說會焦點整理",
            "text": "鴻海與台積電受惠AI伺服器出貨成長，法人關注毛利率與營收年增率變化。",
            "symbols": ["2330.TW", "2317.TW"],
            "metrics": {"push_count": 42, "sentiment": "bullish"},
        },
    ]
    files, entry, _ = _make_social_theme_bundle(posts, date="2026-11-18", finished="2026-11-18T09:05:00Z")
    files["status.json"] = json.dumps({
        "sources": {
            "collector-tw-ptt-stock": {
                "status": "ok",
                "last_run_at": "2026-11-18T09:05:00Z",
                "last_run_id": "run-w47",
            }
        }
    }).encode("utf-8")

    # 2026-11-19T03:00:00Z: day 2026-11-18 closed, but ISO week 2026-W47 does NOT close until 2026-11-22T16:00:00Z.
    def make_adapter(now_dt: datetime) -> CollectorBundleAdapter:
        return adapter_for(
            files,
            [entry],
            tmp_path,
            source_id="collector-tw-ptt-stock",
            source_type="social",
            platform="ptt",
            dataset="collector_social_posts",
            max_records=50,
            clock=lambda: now_dt,
        )

    open_week = make_adapter(datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc))
    with cb.deferred_collector_acknowledgement():
        first = open_week.pull()
    daily_features = [r for r in first.records if r.metadata.get("dataset") == "tw_community_daily"]
    themes = [r for r in first.records if r.metadata.get("record_kind") == "community_theme"]
    raw_posts = [r for r in first.records if r.source_type.value == "social" and not r.metadata.get("record_kind")]
    assert len(raw_posts) == 2
    assert {r.metadata["symbol"] for r in daily_features} == {"2330.TWSE", "2317.TWSE"}
    assert themes == []  # week 2026-W47 is still open: zero lookahead
    first.delivery.validate(first.records)
    first.delivery.acknowledge()

    # Still 1 second before week close (2026-11-22T15:59:59Z): must NOT emit yet.
    pre_close = make_adapter(datetime(2026, 11, 22, 15, 59, 59, tzinfo=timezone.utc))
    with cb.deferred_collector_acknowledgement():
        before_close = pre_close.pull(cursor=first.next_cursor)
    assert before_close.records == ()

    # At exact week close (2026-11-22T16:00:00Z = Monday 00:00 Asia/Taipei): closed-week theme flushes!
    after_close = make_adapter(datetime(2026, 11, 22, 16, 0, 0, tzinfo=timezone.utc))
    with cb.deferred_collector_acknowledgement():
        flushed = after_close.pull(cursor=first.next_cursor)
    assert len(flushed.records) == 1
    theme = flushed.records[0]
    md = theme.metadata
    assert theme.source_type.value == "social"
    assert md["record_kind"] == "community_theme"
    assert md["kind"] == "theme_digest"
    assert md["origin"] == "community_theme"
    assert md["dataset"] == "collector_social_posts"
    assert md["platform"] == "ptt"
    assert md["available_time"] == "2026-11-22T16:00:00Z"
    assert md["event_time"] <= md["available_time"]
    assert md["pit"]["validated"] is True
    assert md["redistribution_allowed"] is False
    assert md["direct_execution_allowed"] is False
    assert md["license_scope"] == "collector_public_web"
    assert md["platform_policy_ref"] == "https://www.ptt.cc/robots.txt (read 2026-11-10)"
    assert md["author_id_hash"].startswith("aggregate:")
    assert md["community_theme"]["iso_week"] == "2026-W47"
    assert md["community_theme"]["week_close_utc"] == "2026-11-22T16:00:00Z"
    assert md["community_theme"]["selected_post_count"] == 2
    assert len(md["source_records"]) == 2
    assert {sr["post_id"] for sr in md["source_records"]} == {"ptt-1", "ptt-2"}
    assert all(sr["source_id"].startswith("collector:collector-tw-ptt-stock:") for sr in md["source_records"])
    assert all(sr["content_hash"].startswith("sha256:") and sr["raw_uri"].startswith("raw/") for sr in md["source_records"])
    assert "台積電月營收創高，先進製程產能滿載" in md["body"]
    flushed.delivery.validate(flushed.records)
    flushed.delivery.acknowledge()

    # Replay & retry after acknowledgement: zero duplicate theme digests.
    with cb.deferred_collector_acknowledgement():
        replay_empty = after_close.pull(cursor=first.next_cursor)
        replay_full = after_close.pull(cursor=None)
    assert replay_empty.records == ()
    assert [r for r in replay_full.records if r.metadata.get("record_kind") == "community_theme"] == []


def test_weekly_community_theme_unacknowledged_and_partial_source_negative_controls(tmp_path):
    from services.source_ingestion.connectors import collector_bundle as cb

    posts = [
        {
            "id": "ptt-u1",
            "title": "台積電法說會外資觀點",
            "text": "台積電法說會釋出資本支出上修訊號，半導體族群量能放大。",
            "metrics": {"push_count": 50, "sentiment": "bullish"},
        }
    ]
    files, entry, _ = _make_social_theme_bundle(posts, date="2026-11-18", finished="2026-11-18T09:05:00Z")
    closed_now = datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)
    adapter = adapter_for(
        files, [entry], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", clock=lambda: closed_now,
    )

    # 1. Deferred pull WITHOUT acknowledge() writes nothing to community_ledger or community_emitted.
    with cb.deferred_collector_acknowledgement():
        unacked = adapter.pull()
    assert len([r for r in unacked.records if r.metadata.get("record_kind") == "community_theme"]) == 1
    assert not adapter._community_ledger_path().exists()
    assert not adapter._community_ledger_path().with_name("community_emitted.jsonl").exists()

    # 2. Unacknowledged (persisted=False) ledger line is ignored by configured ingestion.
    unacked_entry = cb.community_theme_ledger_entries(
        [r for r in unacked.records if not r.metadata.get("record_kind")],
        seen_at="2026-11-24T01:00:00Z", now=closed_now, default_platform="ptt",
    )[0]
    ledger_path = adapter._community_ledger_path()
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps({**unacked_entry, "persisted": False}) + "\n", encoding="utf-8")
    with cb.deferred_collector_acknowledgement():
        empty_from_unacked = adapter.pull(cursor=unacked.next_cursor)
    assert [r for r in empty_from_unacked.records if r.metadata.get("record_kind") == "community_theme"] == []

    # 3. Retry with proper acknowledge() succeeds once, then next retry emits 0 duplicates.
    with cb.deferred_collector_acknowledgement():
        retry_ok = adapter.pull()
    assert len([r for r in retry_ok.records if r.metadata.get("record_kind") == "community_theme"]) == 1
    retry_ok.delivery.validate(retry_ok.records)
    retry_ok.delivery.acknowledge()
    with cb.deferred_collector_acknowledgement():
        second_retry = adapter.pull()
    assert [r for r in second_retry.records if r.metadata.get("record_kind") == "community_theme"] == []

    # 4. Partial and paused bundles never produce weekly community themes.
    for bad_status in ("partial", "paused"):
        bad_files, bad_entry, _ = _make_social_theme_bundle(
            posts, date="2026-11-18", finished="2026-11-18T09:05:00Z", status=bad_status, run_id=f"run-{bad_status}",
        )
        bad_adapter = adapter_for(
            bad_files, [bad_entry], tmp_path / bad_status,
            source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
            dataset="collector_social_posts", clock=lambda: closed_now,
        )
        with cb.deferred_collector_acknowledgement():
            bad_res = bad_adapter.pull()
        assert [r for r in bad_res.records if r.metadata.get("record_kind") == "community_theme"] == []
        bad_res.delivery.validate(bad_res.records)
        bad_res.delivery.acknowledge()
        assert not bad_adapter._community_ledger_path().exists()


def test_weekly_community_theme_bounded_selection_and_author_dominance_control(tmp_path):
    from services.source_ingestion.connectors import collector_bundle as cb

    dominant_author = hashlib.sha256(b"spammer-author").hexdigest()
    posts = []
    # 7 posts from one dominant author (> 50% of 12 total posts) with engagement=20
    for i in range(7):
        posts.append({
            "id": f"dom-{i}",
            "title": f"台股半導體籌碼觀察 #{i}",
            "text": f"台股半導體族群第{i}篇重複觀察，台積電成交量放大但須留意追高風險。",
            "hashed_author": dominant_author,
            "metrics": {"push_count": 20, "sentiment": "bullish"},
        })
    # 5 posts from distinct authors with engagement=15..19
    for i in range(5):
        posts.append({
            "id": f"ind-{i}",
            "title": f"台積電營收與外資動向獨立分析 #{i}",
            "text": f"獨立作者{i}指出台積電月營收年增率與外資買超呈正向動能，值得驗證。" + (" 補充分析細節" * 40),
            "hashed_author": hashlib.sha256(f"ind-author-{i}".encode()).hexdigest(),
            "metrics": {"push_count": 15 + i, "sentiment": "bullish"},
        })
    files, entry, _ = _make_social_theme_bundle(posts, date="2026-11-18", finished="2026-11-18T09:05:00Z")
    adapter = adapter_for(
        files, [entry], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", clock=lambda: datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc),
    )
    res = adapter.pull()
    themes = [r for r in res.records if r.metadata.get("record_kind") == "community_theme"]
    assert len(themes) == 1
    theme = themes[0]
    ct = theme.metadata["community_theme"]
    selected_sources = theme.metadata["source_records"]
    assert ct["author_dominance_downweighted"] is True
    assert ct["candidate_post_count"] == 12
    assert ct["selected_post_count"] <= cb.COMMUNITY_THEME_MAX_POSTS
    assert len(selected_sources) == ct["selected_post_count"]
    # Non-dominant authors rank ahead of the down-weighted dominant author.
    assert all(sr["post_id"].startswith("ind-") for sr in selected_sources[:5])
    # Per-author cap holds strictly (at most 2 posts from dominant author).
    dominant_selected = [sr for sr in selected_sources if sr["author_id_hash"] == dominant_author]
    assert len(dominant_selected) <= cb.COMMUNITY_THEME_MAX_POSTS_PER_AUTHOR
    assert all(sr["weight"] < 1.0 for sr in dominant_selected)
    # Body stays strictly bounded.
    assert len(theme.metadata["body"]) <= cb.COMMUNITY_THEME_MAX_BODY_CHARS


def test_weekly_community_theme_tenant_and_platform_isolation(tmp_path):
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.connectors.base import SourceRecord

    now = datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)
    common_meta = {
        "license_scope": "collector_public_web",
        "access_scope": ["research"],
        "entitlement_tags": ["social-research"],
        "event_time": "2026-11-18T08:00:00Z",
        "available_time": "2026-11-18T09:00:00Z",
        "platform_policy_ref": "https://example.test/terms",
        "robots_decision": "allowed",
        "trust_score": 0.3,
        "content_hash": "sha256:" + "a" * 64,
        "raw_uri": "raw/sample.json",
    }
    records = [
        SourceRecord(
            source_id="src-ta-ptt", connector_id="c1", source_type="social",
            title="台積電營收動能 PTT TenantA", content_ref="https://ptt.cc/ta",
            metadata={**common_meta, "tenant_id": "tenant-alpha", "platform": "ptt", "post_id": "p1",
                      "author_id_hash": hashlib.sha256(b"a1").hexdigest(),
                      "body": "TENANT_ALPHA_PTT_MARKER 台積電月營收成長帶動半導體動能。"},
        ),
        SourceRecord(
            source_id="src-tb-ptt", connector_id="c2", source_type="social",
            title="聯發科外資買超 PTT TenantB", content_ref="https://ptt.cc/tb",
            metadata={**common_meta, "tenant_id": "tenant-beta", "platform": "ptt", "post_id": "p2",
                      "author_id_hash": hashlib.sha256(b"b1").hexdigest(),
                      "body": "TENANT_BETA_PTT_MARKER 聯發科外資連買與營收年增率同步轉強。"},
        ),
        SourceRecord(
            source_id="src-ta-threads", connector_id="c3", source_type="social",
            title="鴻海AI伺服器 Threads TenantA", content_ref="https://threads.com/ta",
            metadata={**common_meta, "tenant_id": "tenant-alpha", "platform": "threads", "post_id": "t1",
                      "author_id_hash": hashlib.sha256(b"c1").hexdigest(),
                      "body": "TENANT_ALPHA_THREADS_MARKER 鴻海AI伺服器出貨推升毛利率展望。"},
        ),
    ]
    entries = cb.community_theme_ledger_entries(records, seen_at="2026-11-18T09:05:00Z", now=now)
    ledger = {e["key"]: e for e in entries}
    rows = cb.community_theme_rows_from_ledger(ledger, now=now)
    theme_records = cb.community_theme_rows_to_records(
        rows, connector_id="conn-iso", collector_source_id="collector-iso",
    )
    assert len(theme_records) == 3
    by_scope = {(r.metadata["tenant_id"], r.metadata["platform"]): r for r in theme_records}
    assert set(by_scope) == {("tenant-alpha", "ptt"), ("tenant-beta", "ptt"), ("tenant-alpha", "threads")}
    assert "TENANT_ALPHA_PTT_MARKER" in by_scope[("tenant-alpha", "ptt")].metadata["body"]
    assert "TENANT_BETA_PTT_MARKER" not in by_scope[("tenant-alpha", "ptt")].metadata["body"]
    assert "TENANT_ALPHA_THREADS_MARKER" not in by_scope[("tenant-alpha", "ptt")].metadata["body"]
    assert "TENANT_BETA_PTT_MARKER" in by_scope[("tenant-beta", "ptt")].metadata["body"]
    assert "TENANT_ALPHA_PTT_MARKER" not in by_scope[("tenant-beta", "ptt")].metadata["body"]
    assert "TENANT_ALPHA_THREADS_MARKER" in by_scope[("tenant-alpha", "threads")].metadata["body"]
    assert len({r.source_id for r in theme_records}) == 3


def test_weekly_community_theme_masking_90_day_retention_and_license_boundaries(tmp_path):
    from services.source_ingestion.connectors import collector_bundle as cb

    raw_handle = "raw_author_handle_secret"
    posts = [
        {
            "id": "pii-email",
            "title": "台積電研究分享",
            "text": "台積電營收成長，聯絡我 trader@example.com 領取報告。",
            "hashed_author": hashlib.sha256(b"u-email").hexdigest(),
        },
        {
            "id": "cred-leak",
            "title": "外資籌碼分析",
            "text": "外資買超台股，我的 API key 是 sk-1234567890abcdef1234567890。",
            "hashed_author": hashlib.sha256(b"u-cred").hexdigest(),
        },
        {
            "id": "clean-post",
            "title": "台積電先進封裝產能觀察",
            "text": "台積電先進封裝產能利用率提升，月營收與法人買超趨勢值得持續追蹤。",
            "hashed_author": raw_handle,
            "symbols": ["2330.TW"],
        },
    ]
    files, entry, _ = _make_social_theme_bundle(
        posts, date="2026-11-18", finished="2026-11-18T09:05:00Z", attribution="來源：公開社群研究歸納",
    )
    t1 = datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)
    adapter_t1 = adapter_for(
        files, [entry], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", attribution_required=True, clock=lambda: t1,
    )
    res1 = adapter_t1.pull()
    themes = [r for r in res1.records if r.metadata.get("record_kind") == "community_theme"]
    assert len(themes) == 1
    body = themes[0].metadata["body"]
    assert "trader@example.com" not in body
    assert "sk-1234567890abcdef1234567890" not in body
    assert raw_handle not in body
    assert raw_handle not in adapter_t1._community_ledger_path().read_text(encoding="utf-8")
    assert [sr["post_id"] for sr in themes[0].metadata["source_records"]] == ["clean-post"]
    assert themes[0].metadata["redistribution_allowed"] is False
    assert themes[0].metadata["attribution_text"] == "來源：公開社群研究歸納"
    assert themes[0].metadata["license_policy"]["attribution_required"] is True
    assert themes[0].metadata["license_policy"]["redistribution_allowed"] is False

    # 91 days later (2027-02-22): §6.4 90-day raw text retention prunes expired theme_post lines
    # from community_ledger.jsonl while keeping daily feature entries intact.
    later_posts = [{
        "id": "fresh-2027",
        "title": "台股半導體營收更新",
        "text": "台積電2027年首季營收動能持續領先大盤。",
        "published_at": "2027-02-11T08:00:00Z",
        "fetched_at": "2027-02-11T09:00:00Z",
    }]
    files2, entry2, _ = _make_social_theme_bundle(
        later_posts, run_id="run-2027", date="2027-02-11", finished="2027-02-11T09:05:00Z",
        attribution="來源：公開社群研究歸納",
    )
    t2 = datetime(2027, 2, 22, 1, 0, tzinfo=timezone.utc)
    adapter_t2 = adapter_for(
        {**files, **files2}, [entry, entry2], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", attribution_required=True, clock=lambda: t2,
    )
    res2 = adapter_t2.pull(cursor=res1.next_cursor)
    assert len([r for r in res2.records if r.metadata.get("record_kind") == "community_theme"]) == 1
    ledger_lines = [json.loads(line) for line in adapter_t2._community_ledger_path().read_text(encoding="utf-8").splitlines() if line.strip()]
    theme_lines = [d for d in ledger_lines if d.get("kind") == cb.COMMUNITY_THEME_LEDGER_KIND]
    daily_lines = [d for d in ledger_lines if d.get("kind") != cb.COMMUNITY_THEME_LEDGER_KIND]
    assert [d["post_id"] for d in theme_lines] == ["fresh-2027"]  # 2026-11-18 (>90d) pruned
    assert len(daily_lines) == 1  # daily feature entry preserved


def test_weekly_community_theme_real_captured_fixture_and_pipeline_handoff(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.connectors.base import SourceConnector
    from services.source_ingestion.runtime import create_runtime

    capture = Path(__file__).with_name("fixtures") / "collector_intake_20261128.json"
    doc = json.loads(capture.read_text(encoding="utf-8"))
    collector_root = tmp_path / "collector"
    for rel, content in doc["files"].items():
        target = collector_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
    source = "collector-tw-instagram-popular"
    entries = [e for e in doc["entries"] if e["source_id"] == source]
    (collector_root / "bundles/index.json").write_text(json.dumps({"bundles": entries}), encoding="utf-8")
    (collector_root / "status.json").write_text(json.dumps({
        "sources": {source: {"status": "ok", "last_run_at": entries[-1]["finished_at"], "last_run_id": entries[-1]["run_id"]}}
    }), encoding="utf-8")

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: cb.LocalDirectoryBundleTransport(collector_root))
    monkeypatch.setattr(CollectorBundleAdapter, "_instrument_authority", lambda self: {"0050": ("0050.TWSE",)})
    real_observed = cb.observed_from_collector_status
    # 2026-11-29T17:00:00Z is 1h after ISO week 2026-W48 close (16:00Z) and < 48h (2x cadence) from 2026-11-28T00:15:42Z.
    closed_now = datetime(2026, 11, 29, 17, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(cb, "observed_from_collector_status", lambda *a, **kw: real_observed(*a, **{**kw, "now": closed_now}))

    runtime = create_runtime(data_dir=tmp_path / "data")
    adapter = CollectorBundleAdapter(
        connector_id="conn-ig-theme", source_id=source, source_type="social", platform="instagram",
        dataset="collector_social_posts", raw_root=str(tmp_path / "data" / "market_data_store"),
        max_records=50, host=HOST,
    )
    connector_dict = adapter.connector().to_dict()
    connector_dict["metadata"]["tenant_id"] = "tenant-dev"
    connector = SourceConnector.from_dict(connector_dict)
    runtime.manager.register_connector(connector)
    runtime.connector_store.upsert_config(connector, {
        "mode": "provider_owned_adapter",
        "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN,
        "adapter_config": {
            "source_id": source, "source_type": "social", "platform": "instagram",
            "dataset": "collector_social_posts", "host": HOST,
            "raw_root": str(tmp_path / "data" / "market_data_store"), "max_records": 50,
        },
        "max_records": 50,
    })
    result, refs, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-ig-theme",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-ig-theme"),
    )
    assert result.run.status.value == "completed", [e.message for e in result.run.events]
    themes = [r for r in result.records if r.metadata.get("record_kind") == "community_theme"]
    daily = [r for r in result.records if r.metadata.get("dataset") == "tw_community_daily"]
    assert len(themes) == 1
    assert len(daily) == 1 and daily[0].metadata["symbol"] == "0050.TWSE"
    theme = themes[0]
    assert theme.metadata["tenant_id"] == "tenant-dev"
    assert theme.metadata["platform"] == "instagram"
    assert theme.metadata["community_theme"]["iso_week"] == "2026-W48"
    assert theme.metadata["community_theme"]["selected_post_count"] <= cb.COMMUNITY_THEME_MAX_POSTS
    assert theme.source_id in refs["distillation_admissions"]
    assert refs["distillation_admissions"][theme.source_id]["status"] == "admitted"
    stored = runtime.evidence_repository.get_source_record(theme.source_id, tenant_id="tenant-dev")
    assert stored is not None and stored.metadata["record_kind"] == "community_theme"

    # Second scheduled pull on the consumed boundary emits 0 duplicates.
    second, _, _ = runtime.pipeline.run_job(
        connector=connector,
        trace_id="trace-ig-theme-2",
        trigger_type="scheduled",
        fetch_batch=runtime.pipeline.configured_fetch(connector.connector_id, trace_id="trace-ig-theme-2"),
    )
    assert second.run.status.value == "completed"
    assert second.records == ()


def test_weekly_community_theme_writer_caps_and_volume_posture_preserved(tmp_path, monkeypatch):
    from services.source_ingestion.connector_definitions import COLLECTOR_COMMUNITY_TEST_VOLUME
    from services.source_ingestion.connectors import collector_bundle as cb

    # Original O-6 community test volume and social connector definitions stay intact.
    assert COLLECTOR_COMMUNITY_TEST_VOLUME == 50
    for did in (
        "collector-tw-threads",
        "collector-tw-instagram-popular",
        "collector-tw-cmoney-forum",
        "collector-tw-ptt-stock",
        "collector-youtube-finance",
    ):
        defn = get_connector_definition(did)
        assert defn.default_limits["max_records"] == COLLECTOR_COMMUNITY_TEST_VOLUME
        assert defn.metadata["collector"]["redistribution_allowed"] is False

    # Bound and cleanup enforcement on both existing writers (community_ledger.jsonl & community_emitted.jsonl).
    monkeypatch.setattr(cb, "COMMUNITY_THEME_MAX_LEDGER_POSTS", 3)
    monkeypatch.setattr(cb, "COMMUNITY_THEME_MAX_EMITTED_MARKERS", 2)
    ledger_path = tmp_path / "community_ledger.jsonl"
    emitted_path = tmp_path / "community_emitted.jsonl"
    daily_entry = {"key": "p0|2330.TWSE", "symbol": "2330.TWSE", "day": "2026-11-10", "persisted": True}
    theme_entries = [
        {"kind": cb.COMMUNITY_THEME_LEDGER_KIND, "key": f"theme_post||ptt|p{i}", "day": f"2026-11-{15 + i:02d}",
         "event_time": f"2026-11-{15 + i:02d}T08:00:00Z", "persisted": True}
        for i in range(5)
    ]
    ledger_path.write_text("\n".join(json.dumps(x) for x in [daily_entry, *theme_entries]) + "\n", encoding="utf-8")
    cb._compact_community_theme_ledger(ledger_path, now=datetime(2026, 11, 25, tzinfo=timezone.utc))
    kept_ledger = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [d for d in kept_ledger if d.get("kind") != cb.COMMUNITY_THEME_LEDGER_KIND] == [daily_entry]
    kept_theme_posts = [d for d in kept_ledger if d.get("kind") == cb.COMMUNITY_THEME_LEDGER_KIND]
    assert len(kept_theme_posts) == 3
    assert [d["day"] for d in kept_theme_posts] == ["2026-11-17", "2026-11-18", "2026-11-19"]

    daily_marker = {"symbol": "2330.TWSE", "day": "2026-11-10", "step": "2026-11-10T16:00:00Z", "persisted": True}
    theme_markers = [
        {"kind": cb.COMMUNITY_THEME_KIND, "symbol": "__theme__:ptt", "day": f"2026-W{44 + i:02d}",
         "step": f"2026-11-{1 + i:02d}T16:00:00Z", "content_hash": f"sha256:{i}", "persisted": True}
        for i in range(4)
    ]
    emitted_path.write_text("\n".join(json.dumps(x) for x in [daily_marker, *theme_markers]) + "\n", encoding="utf-8")
    cb._compact_community_theme_emitted(emitted_path)
    kept_emitted = [json.loads(line) for line in emitted_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [d for d in kept_emitted if d.get("kind") != cb.COMMUNITY_THEME_KIND] == [daily_marker]
    kept_theme_markers = [d for d in kept_emitted if d.get("kind") == cb.COMMUNITY_THEME_KIND]
    assert len(kept_theme_markers) == 2
    assert [d["day"] for d in kept_theme_markers] == ["2026-W46", "2026-W47"]


def test_weekly_community_theme_deferred_empty_input_ack_prunes_expired_preserves_daily(tmp_path):
    from services.source_ingestion.connectors import collector_bundle as cb

    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    adapter = adapter_for(
        {}, [], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", max_records=50, clock=lambda: now,
    )
    ledger = adapter._community_ledger_path()
    emitted = ledger.with_name("community_emitted.jsonl")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    daily = {
        "key": "daily|2330.TWSE",
        "symbol": "2330.TWSE",
        "day": "2026-07-01",
        "available": "2026-07-01T08:00:00Z",
        "first_seen": "2026-07-01T08:00:00Z",
        "stance": "bull",
        "persisted": True,
    }
    expired_theme = {
        "kind": cb.COMMUNITY_THEME_LEDGER_KIND,
        "key": "theme_post||ptt|expired-jul01",
        "day": "2026-07-01",
        "event_time": "2026-07-01T08:00:00Z",
        "available_time": "2026-07-01T09:00:00Z",
        "platform": "ptt",
        "week": "2026-W27",
        "title": "synthetic expired finance title",
        "excerpt": "synthetic expired finance excerpt that must not outlive 90 days",
        "persisted": True,
    }
    in_window_theme = {
        "kind": cb.COMMUNITY_THEME_LEDGER_KIND,
        "key": "theme_post||ptt|fresh-sep20",
        "tenant_id": "",
        "platform": "ptt",
        "post_id": "fresh-sep20",
        "source_id": "collector:collector-tw-ptt-stock:fresh-sep20",
        "day": "2026-09-20",
        "week": "2026-W38",
        "event_time": "2026-09-20T08:00:00Z",
        "available": "2026-09-20T09:00:00Z",
        "first_seen": "2026-09-20T09:05:00Z",
        "author": hashlib.sha256(b"fresh-sep20-author").hexdigest(),
        "engagement": 12.0,
        "stance": "bull",
        "symbols": ["2330.TW"],
        "matched_terms": ["台積電", "營收"],
        "title": "台積電法說觀察",
        "excerpt": "台積電月營收與外資籌碼追蹤",
        "content_hash": "sha256:" + "b" * 64,
        "raw_uri": "raw/fresh-sep20.json",
        "url": "https://www.ptt.cc/bbs/Stock/M.fresh-sep20.html",
        "terms_ref": "https://www.ptt.cc/robots.txt (read 2026-11-10)",
        "robots_decision": "allowed",
        "license_scope": "collector_public_web",
        "attribution_text": "",
        "persisted": True,
    }
    daily_line = json.dumps(daily, sort_keys=True)
    initial_text = "\n".join([
        daily_line,
        json.dumps(expired_theme, sort_keys=True),
        json.dumps(in_window_theme, sort_keys=True),
    ]) + "\n"
    ledger.write_text(initial_text, encoding="utf-8")
    emitted_lines = [
        {"symbol": "2330.TWSE", "day": "2026-07-01", "step": "2026-07-01T16:00:00Z", "persisted": True},
        {
            "kind": cb.COMMUNITY_THEME_KIND,
            "symbol": "__theme__:ptt",
            "day": "2026-W38",
            "step": "2026-09-20T16:00:00Z",
            "content_hash": "sha256:w38-already-emitted",
            "persisted": True,
        },
    ]
    emitted.write_text("\n".join(json.dumps(x, sort_keys=True) for x in emitted_lines) + "\n", encoding="utf-8")

    # Normal deferred empty-input pull with zero output: must NOT mutate ledger before acknowledge().
    with cb.deferred_collector_acknowledgement():
        result = adapter.pull()
    assert result.records == ()
    assert result.delivery is not None
    assert ledger.read_text(encoding="utf-8") == initial_text

    # Delivery validate + acknowledge reuses the single owner ack/cleanup path: prunes >90-day
    # theme_post physically while preserving the daily row verbatim and keeping in-window posts.
    result.delivery.validate(result.records)
    result.delivery.acknowledge()
    raw_after_ack = ledger.read_text(encoding="utf-8")
    assert "synthetic expired finance excerpt" not in raw_after_ack
    after_lines = [line for line in raw_after_ack.splitlines() if line.strip()]
    assert after_lines[0] == daily_line
    after_docs = [json.loads(line) for line in after_lines]
    assert after_docs == [daily, in_window_theme]
    assert [json.loads(line) for line in emitted.read_text(encoding="utf-8").splitlines() if line.strip()] == emitted_lines

    # Subsequent empty-input ack with nothing expired/duplicated/over-cap is a no-rewrite no-op.
    stat_before = ledger.stat()
    with cb.deferred_collector_acknowledgement():
        noop = adapter.pull()
    assert noop.records == ()
    noop.delivery.validate(noop.records)
    noop.delivery.acknowledge()
    stat_after = ledger.stat()
    assert stat_after.st_ino == stat_before.st_ino
    assert stat_after.st_mtime_ns == stat_before.st_mtime_ns

    # Control: when only the acknowledged daily row and expired theme_post exist, only the daily row survives.
    adapter_only_expired = adapter_for(
        {}, [], tmp_path / "only_expired",
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", max_records=50, clock=lambda: now,
    )
    ledger2 = adapter_only_expired._community_ledger_path()
    ledger2.parent.mkdir(parents=True, exist_ok=True)
    ledger2.write_text("\n".join([daily_line, json.dumps(expired_theme, sort_keys=True)]) + "\n", encoding="utf-8")
    ledger2.with_name("community_emitted.jsonl").write_text(json.dumps(emitted_lines[0]) + "\n", encoding="utf-8")
    with cb.deferred_collector_acknowledgement():
        empty2 = adapter_only_expired.pull()
    assert empty2.records == ()
    empty2.delivery.validate(empty2.records)
    empty2.delivery.acknowledge()
    assert [json.loads(line) for line in ledger2.read_text(encoding="utf-8").splitlines() if line.strip()] == [daily]


def test_weekly_community_theme_late_arrival_once_per_week_preserves_daily_pit_and_ack(tmp_path, monkeypatch):
    from services.source_ingestion.connectors import collector_bundle as cb

    monkeypatch.setattr(cb, "stored_instrument_authority", lambda *a: pytest.fail("unexpected price scan"))
    w47_post1 = [
        {
            "id": "ptt-w47-nov18",
            "title": "台積電月營收動能觀察",
            "text": "台積電月營收創高，外資連續買超帶動半導體族群走強。",
            "published_at": "2026-11-18T08:00:00Z",
            "fetched_at": "2026-11-18T09:00:00Z",
            "symbols": ["2330.TW"],
            "metrics": {"push_count": 60, "sentiment": "bullish"},
        }
    ]
    files1, entry1, _ = _make_social_theme_bundle(
        w47_post1, run_id="run-w47-1", date="2026-11-18", finished="2026-11-18T09:05:00Z",
    )
    t1 = datetime(2026, 11, 24, 1, 0, tzinfo=timezone.utc)
    adapter1 = adapter_for(
        files1, [entry1], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", max_records=50, clock=lambda: t1,
    )
    with cb.deferred_collector_acknowledgement():
        first = adapter1.pull()
    first_themes = [r for r in first.records if r.metadata.get("record_kind") == "community_theme"]
    assert len(first_themes) == 1
    assert first_themes[0].source_id == "collector-theme:collector-tw-ptt-stock:ptt:2026-W47"
    first.delivery.validate(first.records)
    first.delivery.acknowledge()

    ledger_path = adapter1._community_ledger_path()
    emitted_path = ledger_path.with_name("community_emitted.jsonl")
    markers_after_first = [
        json.loads(line) for line in emitted_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    theme_markers_1 = [m for m in markers_after_first if m.get("kind") == cb.COMMUNITY_THEME_KIND]
    assert len(theme_markers_1) == 1
    assert theme_markers_1[0]["symbol"] == "__theme__:ptt"
    assert theme_markers_1[0]["day"] == "2026-W47"
    assert theme_markers_1[0]["persisted"] is True
    ledger_before_late = ledger_path.read_text(encoding="utf-8")
    emitted_before_late = emitted_path.read_text(encoding="utf-8")

    # Late arrival fetched on Nov 25 with a post published Nov 19 (still ISO week 2026-W47):
    # must NOT re-emit 2026-W47 or add a second community_theme marker, while preserving
    # raw social intake, PIT daily features, and sole deferred acknowledgement authority.
    late_w47_post = [
        {
            "id": "ptt-w47-nov19-late",
            "title": "鴻海與台積電AI伺服器法說追蹤",
            "text": "鴻海與台積電受惠AI伺服器出貨，外資回補帶動營收年增率上修。",
            "published_at": "2026-11-19T08:00:00Z",
            "fetched_at": "2026-11-25T09:00:00Z",
            "symbols": ["2330.TW", "2317.TW"],
            "metrics": {"push_count": 95, "sentiment": "bullish"},
        }
    ]
    files2, entry2, _ = _make_social_theme_bundle(
        late_w47_post, run_id="run-w47-late", date="2026-11-25", finished="2026-11-25T09:05:00Z",
    )
    t2 = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    adapter2 = adapter_for(
        {**files1, **files2}, [entry1, entry2], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", max_records=50, clock=lambda: t2,
    )
    with cb.deferred_collector_acknowledgement():
        second = adapter2.pull(cursor=first.next_cursor)
    # Sole ack authority: nothing written before acknowledge().
    assert ledger_path.read_text(encoding="utf-8") == ledger_before_late
    assert emitted_path.read_text(encoding="utf-8") == emitted_before_late

    second_themes = [r for r in second.records if r.metadata.get("record_kind") == "community_theme"]
    second_daily = [r for r in second.records if r.metadata.get("dataset") == "tw_community_daily"]
    second_raw = [r for r in second.records if r.source_type.value == "social" and not r.metadata.get("record_kind")]
    assert second_themes == []
    assert len(second_raw) == 1
    assert {r.metadata["symbol"] for r in second_daily} == {"2330.TWSE", "2317.TWSE"}
    assert all(r.metadata["event_time"] == "2026-11-19" for r in second_daily)
    assert all(r.metadata["available_time"] == "2026-11-25T10:00:00Z" for r in second_daily)

    second.delivery.validate(second.records)
    second.delivery.acknowledge()

    markers_after_second = [
        json.loads(line) for line in emitted_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    theme_markers_2 = [m for m in markers_after_second if m.get("kind") == cb.COMMUNITY_THEME_KIND]
    daily_markers_2 = [m for m in markers_after_second if m.get("kind") != cb.COMMUNITY_THEME_KIND]
    assert theme_markers_2 == theme_markers_1  # strictly 1 persisted marker for 2026-W47
    assert {(m["symbol"], m["day"], m["step"]) for m in daily_markers_2} >= {
        ("2330.TWSE", "2026-11-18", "2026-11-24T01:00:00Z"),
        ("2330.TWSE", "2026-11-19", "2026-11-25T10:00:00Z"),
        ("2317.TWSE", "2026-11-19", "2026-11-25T10:00:00Z"),
    }
    ledger_docs_2 = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    theme_posts_2 = [d for d in ledger_docs_2 if d.get("kind") == cb.COMMUNITY_THEME_LEDGER_KIND]
    assert [d["post_id"] for d in theme_posts_2] == ["ptt-w47-nov18"]  # dead text not retained for already-emitted week

    # Next closed ISO week (2026-W48) still emits normally once after week close.
    w48_post = [
        {
            "id": "ptt-w48-nov26",
            "title": "半導體設備廠資本支出觀察",
            "text": "台積電供應鏈營收與毛利率展望正向，法人維持加碼看法。",
            "published_at": "2026-11-26T08:00:00Z",
            "fetched_at": "2026-11-26T09:00:00Z",
            "symbols": ["2330.TW"],
            "metrics": {"push_count": 40, "sentiment": "bullish"},
        }
    ]
    files3, entry3, _ = _make_social_theme_bundle(
        w48_post, run_id="run-w48-1", date="2026-11-26", finished="2026-11-26T09:05:00Z",
    )
    t3 = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)
    adapter3 = adapter_for(
        {**files1, **files2, **files3}, [entry1, entry2, entry3], tmp_path,
        source_id="collector-tw-ptt-stock", source_type="social", platform="ptt",
        dataset="collector_social_posts", max_records=50, clock=lambda: t3,
    )
    with cb.deferred_collector_acknowledgement():
        third = adapter3.pull(cursor=second.next_cursor)
    third_themes = [r for r in third.records if r.metadata.get("record_kind") == "community_theme"]
    assert [r.source_id for r in third_themes] == ["collector-theme:collector-tw-ptt-stock:ptt:2026-W48"]
    third.delivery.validate(third.records)
    third.delivery.acknowledge()
    markers_after_third = [
        json.loads(line) for line in emitted_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    theme_markers_3 = [m for m in markers_after_third if m.get("kind") == cb.COMMUNITY_THEME_KIND]
    assert [(m["symbol"], m["day"], m["persisted"]) for m in theme_markers_3] == [
        ("__theme__:ptt", "2026-W47", True),
        ("__theme__:ptt", "2026-W48", True),
    ]

    # Compaction also collapses legacy/duplicate (symbol, day) markers (preferring persisted=True)
    # without touching daily markers.
    dup_emitted = tmp_path / "dup_emitted.jsonl"
    daily_m = {"symbol": "2330.TWSE", "day": "2026-11-18", "step": "2026-11-18T16:00:00Z", "persisted": True}
    dup_rows = [
        daily_m,
        {"kind": cb.COMMUNITY_THEME_KIND, "symbol": "__theme__:ptt", "day": "2026-W47", "step": "2026-11-22T16:00:00Z", "content_hash": "sha256:a", "persisted": False},
        {"kind": cb.COMMUNITY_THEME_KIND, "symbol": "__theme__:ptt", "day": "2026-W47", "step": "2026-11-22T16:00:00Z", "content_hash": "sha256:a", "persisted": True},
        {"kind": cb.COMMUNITY_THEME_KIND, "symbol": "__theme__:ptt", "day": "2026-W47", "step": "2026-11-25T09:00:00Z", "content_hash": "sha256:b", "persisted": True},
    ]
    dup_emitted.write_text("\n".join(json.dumps(x, sort_keys=True) for x in dup_rows) + "\n", encoding="utf-8")
    cb._compact_community_theme_emitted(dup_emitted)
    compacted = [json.loads(line) for line in dup_emitted.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert compacted[0] == daily_m
    assert compacted[1:] == [
        {"kind": cb.COMMUNITY_THEME_KIND, "symbol": "__theme__:ptt", "day": "2026-W47", "step": "2026-11-22T16:00:00Z", "content_hash": "sha256:a", "persisted": True},
    ]


# Nonmarket empty-failure recovery contract (all pollers, independent of source id).
def _nonmarket_polls(tmp_path, *, source='collector-macro-dbnomics', source_type='macro',
                     days=10, first_status='partial', reason='parse_failed', first_rows=0):
    files, entries = {}, []
    def add(finished, run_id, count, status='complete', failure=None):
        date = finished[:10]
        base = f'bundles/{source}/{date}/{run_id}'
        rows, items = [], []
        for i in range(count):
            row = {'id': f'{run_id}-{i}', 'url': f'https://example.test/series/{i}',
                   'fetched_at': finished, 'published_at': finished,
                   'text': f'DBnomics observation {i}', 'title': f'Series {i}',
                   'series_id': f'DBNOMICS:TEST/{i}', 'value': float(i), 'lang': 'en'}
            raw = json.dumps(row, sort_keys=True).encode()
            sha = hashlib.sha256(raw).hexdigest()
            items.append({'item_id': row['id'], 'url': row['url'], 'http_status': 200,
                          'content_sha256': sha, 'bytes': len(raw), 'raw_path': f'raw/{sha}.json'})
            files[f'{base}/raw/{sha}.json'] = raw
            rows.append(row)
        manifest = {'schema_version': 'collector_bundle.v1', 'source_id': source, 'run_id': run_id,
                    'collector_version': '1.0', 'started_at': finished, 'finished_at': finished,
                    'fetch_policy_hash': 'fixture', 'robots_decision': 'allowed',
                    'terms_ref': 'https://example.test/terms', 'attribution': 'DBnomics',
                    'status': status, 'items': items,
                    'bundle_sha256': compute_bundle_sha256([i['content_sha256'] for i in items])}
        if failure:
            manifest['reason'] = failure
        files[f'{base}/manifest.json'] = json.dumps(manifest).encode()
        files[f'{base}/items.jsonl'] = '\n'.join(json.dumps(r) for r in rows).encode()
        entries.append({'source_id': source, 'date': date, 'run_id': run_id,
                        'finished_at': finished, 'status': status})
    add('2026-11-24T18:20:42Z', 'run-20261124T182042Z', first_rows, first_status, reason)
    for day in range(days):
        date = datetime(2026, 11, 25, tzinfo=timezone.utc) + timedelta(days=day)
        for hour in (0, 6, 12, 18):
            poll = date.replace(hour=hour, minute=20)
            if day == 1 and hour == 6:
                add('2026-11-26T06:19:40Z', 'run-20261126T061940Z', 0, 'partial', 'parse_failed')
            add(poll.isoformat().replace('+00:00', 'Z'), poll.strftime('run-%Y%m%dT%H%M%SZ'), 60)
    files['status.json'] = json.dumps({'sources': {source: {
        'status': 'complete', 'last_run_at': entries[-1]['finished_at'], 'cadence_seconds': 86400}}}).encode()
    adapter = adapter_for(files, entries, tmp_path, source_id=source, source_type=source_type,
                          platform=None, publisher='fixture', max_records=500,
                          cadence_seconds=86400, read_budget_seconds=None,
                          clock=lambda: datetime(2026, 12, 5, tzinfo=timezone.utc))
    return adapter, entries


def test_dbnomics_ten_day_backlog_crosses_both_empty_failures_in_five_pulls(tmp_path):
    adapter, entries = _nonmarket_polls(tmp_path)
    cursor, seen, resolved = None, [], []
    for n in range(5):
        result = adapter.pull(cursor=cursor)
        assert len(result.records) <= 500
        seen.extend(r.source_id for r in result.records if r.source_type.value == 'macro')
        resolved.extend(r['run_id'] for r in result.observed.get('resolved_partial_bundles', []))
        if n < 4:
            assert result.observed.get('continuation_pending') is True
        cursor = result.next_cursor
    assert len(seen) == len(set(seen)) == 2400
    assert result.complete
    assert cursor == entries[-1]['finished_at'] + '#' + entries[-1]['run_id']
    assert resolved == ['run-20261124T182042Z', 'run-20261126T061940Z']


@pytest.mark.parametrize('source_type', ['macro', 'paper', 'news', 'filing'])
def test_nonmarket_recovery_uses_type_and_producer_failure_contract(tmp_path, source_type):
    adapter, _ = _nonmarket_polls(tmp_path, source='collector-new-poller', source_type=source_type, days=1)
    result = adapter.pull()
    assert result.complete and len(result.records) == 240
    assert result.observed['resolved_partial_bundles']


@pytest.mark.parametrize('variant', ['nonempty', 'paused', 'unknown', 'current_boundary', 'empty_successor'])
def test_nonmarket_barriers_are_never_acknowledged(tmp_path, variant):
    adapter, entries = _nonmarket_polls(
        tmp_path, days=0 if variant == 'current_boundary' else 1,
        first_status='paused' if variant == 'paused' else 'partial',
        reason=None if variant == 'paused' else 'operator_hold' if variant == 'unknown' else 'parse_failed',
        first_rows=1 if variant == 'nonempty' else 0)
    if variant == 'empty_successor':
        for entry in entries[1:]:
            base = f"bundles/{adapter.source_id}/{entry['date']}/{entry['run_id']}"
            m = json.loads(adapter.transport.files[f'{base}/manifest.json'])
            m['items'] = []
            m['bundle_sha256'] = compute_bundle_sha256([])
            adapter.transport.files[f'{base}/manifest.json'] = json.dumps(m).encode()
            adapter.transport.files[f'{base}/items.jsonl'] = b''
    result = adapter.pull()
    assert not result.complete and not result.no_new_data
    assert 'resolved_partial_bundles' not in result.observed
    assert result.next_cursor != entries[-1]['finished_at'] + '#' + entries[-1]['run_id']
    assert not result.observed.get('continuation_pending')


def test_nonmarket_capped_prefix_is_selected_by_existing_controller_before_daily_due(tmp_path):
    from services.source_ingestion.controller_worker import select_collector_pull_connectors, next_tick_sleep_seconds
    adapter, _ = _nonmarket_polls(tmp_path)
    result = adapter.pull()
    definition = get_connector_definition('collector-macro-dbnomics')
    assert definition.default_limits['max_records'] == 500
    actual = {'connectors': [{
        'connector_id': adapter.connector_id, 'configured': True,
        'connector': {'status': 'enabled', 'metadata': {'definition_id': definition.definition_id}},
        'schedule': {'enabled': True, 'interval_seconds': 86400},
        'fetch_binding': {'mode': 'provider_owned_adapter', 'adapter': COLLECTOR_BUNDLE_ADAPTER_TOKEN},
        'fetch_state': {'collector_outcome': {'observed': result.observed}},
        'freshness': {'is_due': False, 'status': 'fresh', 'latest_run': {'status': 'completed'}},
    }]}
    reconcile = {'results': [{'actions': [{'connector_id': adapter.connector_id, 'status': 'unchanged'}]}]}
    assert select_collector_pull_connectors(actual, reconcile) == [adapter.connector_id]
    assert next_tick_sleep_seconds(tick=1, startup_missed_ticks=0, interval_seconds=60, continuation_pending=True) == 1


@pytest.mark.parametrize('variant', ['manifest', 'raw'])
def test_nonmarket_corrupt_successor_never_acknowledges_empty_failure(tmp_path, variant):
    from services.source_ingestion.connectors.collector_bundle import deferred_collector_acknowledgement
    adapter, entries = _nonmarket_polls(tmp_path, days=1)
    successor = entries[1]
    base = f"bundles/{adapter.source_id}/{successor['date']}/{successor['run_id']}"
    manifest = json.loads(adapter.transport.files[f'{base}/manifest.json'])
    if variant == 'manifest':
        manifest['bundle_sha256'] = '0' * 64
        adapter.transport.files[f'{base}/manifest.json'] = json.dumps(manifest).encode()
    else:
        adapter.transport.files[f"{base}/{manifest['items'][0]['raw_path']}"] = b'corrupt'
    with deferred_collector_acknowledgement():
        with pytest.raises(SourceEvidenceError):
            adapter.pull()
    assert not list((tmp_path / 'store').rglob('resume_cursor.json'))


@pytest.mark.parametrize('status', ['partial', 'paused'])
def test_nonmarket_complete_prefix_stops_continuation_at_unresolved_bundle(tmp_path, status):
    adapter, entries = _nonmarket_polls(tmp_path, first_status='complete', first_rows=60, reason=None, days=1)
    barrier = entries[1]
    base = f"bundles/{adapter.source_id}/{barrier['date']}/{barrier['run_id']}"
    manifest = json.loads(adapter.transport.files[f'{base}/manifest.json'])
    manifest.update(status=status, reason='operator_hold', items=[], bundle_sha256=compute_bundle_sha256([]))
    adapter.transport.files[f'{base}/manifest.json'] = json.dumps(manifest).encode()
    adapter.transport.files[f'{base}/items.jsonl'] = b''
    barrier['status'] = status
    # adapter_for copies the index; keep that hint consistent with the actual manifest.
    adapter.transport.files['bundles/index.json'] = json.dumps({'bundles': entries}).encode()
    result = adapter.pull()
    assert len(result.records) == 60 and not result.complete
    assert not result.observed.get('continuation_pending')
    assert result.next_cursor <= barrier['finished_at'] + '#' + barrier['run_id'] + '|items=0'


# SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210: only official daily prices change their availability.
@pytest.mark.parametrize("source_id", ["collector-tw-twse-price-history", "collector-tw-tpex-price-history"])
@pytest.mark.parametrize("fetched,published,available", [
    ("2026-11-11T08:49:58Z", "2025-01-02T06:30:00Z", "2025-01-02T06:30:00Z"),  # backfilled history
    ("2026-11-11T08:49:58Z", None, "2025-01-02T06:30:00Z"),  # no stated publish time: 14:30 Taipei of its date
    ("2025-01-02T05:45:00Z", "2025-01-02T06:30:00Z", "2025-01-02T05:45:00Z"),  # fetched before the label: the fetch
])
def test_daily_price_is_available_from_publication_never_before_close_or_after_fetch(
        tmp_path, source_id, fetched, published, available):
    row = {**_TWSE_ROW, "trade_date": "2025-01-02", "fetched_at": fetched}
    if published:
        row["published_at"] = published
    files, entry = _market_files(source_id, [row, {**row, "symbol": "2317"}])
    records = adapter_for(files, [entry], tmp_path, source_id=source_id, source_type="market", platform=None,
                          attribution_required=True, dataset="tw_price_daily").pull().records
    assert records
    for record in records:
        md = record.metadata
        assert md["available_time"] == md["event_time"] == available
        assert md["collector_capture_time"] == fetched
        assert "2025-01-02T05:30:00Z" <= md["available_time"] <= fetched


def test_status_capture_keeps_capture_time_as_availability_and_observed_after_day(tmp_path, monkeypatch):
    from services.source_ingestion.candidate_pool_market_feed import _status_captures
    from services.source_ingestion.daily_bars_store import KeyedDatasetStore, _status_capture_observation
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from types import SimpleNamespace

    fetched = "2026-11-29T01:00:00Z"
    files, entry = _real_status_bundle(tmp_path, monkeypatch, fetched=fetched)
    a = adapter_for(files, [entry], tmp_path, source_id="collector-tw-twse-price-history", source_type="market",
                    dataset="tw_price_daily")
    [record] = a.pull(max_records=1).records
    assert record.metadata["available_time"] == fetched
    assert "collector_capture_time" not in record.metadata
    store = tmp_path / "market"
    MarketDataStorageWriter(store).write_run(
        result=SimpleNamespace(records=[record], run=SimpleNamespace(ingest_run_id="status")), connector=a.connector())
    [(_, capture)] = list(_status_captures(list((store / "keyed" / "tw_market_status_capture").rglob("part-*.jsonl.gz"))))
    assert capture["fetched_at"] == fetched
    stored = {"metadata": dict(record.metadata)}
    assert _status_capture_observation(stored)["fetched_at"] == fetched
    # An empty page counts differently when it was fetched after its day than on the day itself.
    empty = {**record.metadata, "normalized_row": {**record.metadata["normalized_row"], "no_data": True}}
    same_day = {**empty, "available_time": "2026-11-10T08:00:00Z"}
    assert KeyedDatasetStore.content_hash({"metadata": empty}) != KeyedDatasetStore.content_hash({"metadata": same_day})


def test_corporate_action_availability_stays_the_capture_time_for_revision_order(tmp_path):
    from dataclasses import replace

    from services.source_ingestion.corporate_action_reader import read_corporate_actions
    from services.source_ingestion.tests import test_tw_corporate_action_intake as ca

    fetched = "2026-12-02T12:00:00Z"
    items = [replace(i, published_at="2026-12-01T12:00:00Z") for i in ca.official_items(fetched)]
    root, result = ca.write_and_pull(tmp_path, items)
    assert result.records
    for record in result.records:
        assert record.metadata["available_time"] == fetched == record.metadata["normalized_row"]["available_time"]
        assert "collector_capture_time" not in record.metadata
    window = (["0050"], "2025-06-11", "2025-06-18")
    assert read_corporate_actions(root, *window, as_of="2026-12-02T11:00:00Z")["actions"] == []
    assert read_corporate_actions(root, *window, as_of="2026-12-02T13:00:00Z")["actions"]


def test_news_item_availability_stays_the_capture_time(tmp_path):
    files, entry, _ = make_bundle(source_id="collector-x")
    records = adapter_for(files, [entry], tmp_path, source_id="collector-x", source_type="news",
                          platform=None, publisher="cna").pull().records
    assert records
    assert all(r.metadata["available_time"] == FETCHED != r.metadata["event_time"] for r in records)
    assert all("collector_capture_time" not in r.metadata for r in records)


# SOURCE-INDEX-T86-AVAILABLE-TIME-VERSION-20261222: index closes and TWSE T86 are available from publication.
@pytest.mark.parametrize("source_id,dataset,event,capture,available", [
    ("collector-tw-twse-index-breadth", "tw_index_daily", "06:30", "2026-11-15T01:00", "2025-01-02T06:30"),
    ("collector-tw-twse-taiex-history", "tw_index_daily", "05:45", "2026-11-15T01:00", "2025-01-02T06:30"),
    ("collector-tw-twse-taiex-history", "tw_index_daily", "05:45", "2025-01-02T05:45", "2025-01-02T05:45"),
    ("collector-tw-twse-t86", "tw_institutional_flow", "08:30", "2026-11-11T09:00", "2025-01-02T12:00"),
    ("collector-tw-twse-t86", "tw_institutional_flow", "08:30", "2025-01-02T09:00", "2025-01-02T09:00"),
    ("collector-tw-twse-t86", "tw_institutional_flow", "05:00", "2026-11-11T09:00", None),  # before the close
    ("collector-tw-twse-t86", "tw_institutional_flow", "08:30", "2025-01-02T08:00", None),  # after the capture
    ("collector-tw-twse-t86", "tw_index_daily", "08:30", "2026-11-11T09:00", None),  # not this source's dataset
    ("collector-tw-tpex-institutional-flow", "tw_institutional_flow", "08:30", "2026-12-23T03:00", "2025-01-02T12:15"),
    ("collector-tw-tpex-institutional-flow", "tw_institutional_flow", "08:30", "2025-01-02T09:00", "2025-01-02T09:00"),
    ("collector-tw-tpex-institutional-flow", "tw_institutional_flow", "05:00", "2026-12-23T03:00", None),
    ("collector-tw-twse-index-breadth", "tw_market_breadth_daily", "06:30", "2026-11-15T01:00", None),
])
def test_publication_available_time_is_never_before_the_official_time_nor_after_the_fetch(
        source_id, dataset, event, capture, available):
    from services.source_ingestion.connectors.collector_bundle import publication_available_time

    def utc(text):
        return datetime.fromisoformat(text + ":00+00:00")

    got = publication_available_time(source_id, dataset, "2025-01-02", utc(f"2025-01-02T{event}"), utc(capture))
    assert got == (utc(available) if available else None)


def test_index_rows_take_publication_time_and_breadth_rows_keep_the_capture_time(tmp_path, monkeypatch):
    files = regime_collector_files(tmp_path / "real")
    records = [r for s in _REGIME_SOURCES for r in pull_regime_records(files, tmp_path, monkeypatch, s)[1]]
    index = [r.metadata for r in records if r.metadata["dataset"] == "tw_index_daily"]
    breadth = [r.metadata for r in records if r.metadata["dataset"] == "tw_market_breadth_daily"]
    assert len(index) == 71 and len(breadth) == 1
    for md in index:
        assert md["available_time"] == md["event_time"] == f"{md['trade_date']}T06:30:00Z"
        assert md["available_time"] < md["collector_capture_time"]
    assert "collector_capture_time" not in breadth[0] and breadth[0]["available_time"] > breadth[0]["event_time"]


# TPEX-INSTITUTIONAL-FLOW-HISTORY-20261222: bundles of the real backfill entry -> intake -> normalized rows.
from services.source_ingestion.tests.test_scheduled_connector import client as ingest_client  # noqa: E402,F401

_TPEX_FLOW = "collector-tw-tpex-institutional-flow"
_FLOW_DAYS = ("2024-11-11", "2024-11-12", "2026-11-13")
_FLOW_ROWS = 882  # rows of the official page of 2026-12-18


def _tpex_flow_history(tmp_path, monkeypatch, *, days=_FLOW_DAYS, fetched="2026-12-23T03:00:00+00:00", root="collector"):
    """The bundle tree ``run_backfill`` writes, as {path: bytes}. The official sample rows are repeated under made-up
    codes, with foreign-dealer trades added to every row; those values are not official data."""
    deploy = Path(__file__).resolve().parents[3] / "deploy/collector"
    monkeypatch.syspath_prepend(str(deploy))
    monkeypatch.syspath_prepend(str(deploy / "tests"))
    import test_tpex_institutional_history as page
    from collector_stack.backfill import run_backfill
    from collector_stack.privacy import AuthorHasher

    salt = tmp_path / "salt"
    salt.write_bytes(b"unit-test-salt-at-least-32-bytes-long")
    pages = {d: page._dated_page(d, page.many_rows(_FLOW_ROWS)) for d in days}
    out = tmp_path / root
    result = run_backfill(page._runner(out, AuthorHasher.from_file(salt), page._transport(pages)), _TPEX_FLOW, list(days),
                          sleep_fn=lambda _s: None, now_fn=lambda: datetime.fromisoformat(fetched))
    assert result.complete and len(result.fetched) == len(days)
    return {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*") if p.is_file()}


def _flow_adapter(files, tmp_path):
    return CollectorBundleAdapter(
        connector_id=_TPEX_FLOW, source_id=_TPEX_FLOW, source_type="market", dataset="tw_institutional_flow",
        attribution_required=True, host=HOST, raw_root=str(tmp_path / "store"), transport=FakeTransport(files),
        read_budget_seconds=None)


def _flow_partitions(store):
    return {d.name.removeprefix("date="): [json.loads(line) for f in sorted(d.glob("*.jsonl")) for line in f.open()]
            for d in sorted((store / "normalized/tw_institutional_flow").glob("date=*"))}


def test_tpex_flow_history_stores_each_day_whole_with_publication_and_capture_time(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from services.source_ingestion.feature_catalogue import observations_from_row
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    files = _tpex_flow_history(tmp_path, monkeypatch)
    manifests = [p for p in files if p.endswith("/manifest.json")]
    assert len(manifests) == 3 and {p.split("/")[2] for p in manifests} == {"2026-12-23"}  # one collection date
    adapter, store, cursor = _flow_adapter(files, tmp_path), tmp_path / "market", None
    writer = MarketDataStorageWriter(store)
    for n in range(10):
        result = adapter.pull(cursor=cursor)  # the default cap of 500 rows a pull
        assert 0 < len(result.records) <= 500
        writer.write_run(result=SimpleNamespace(records=list(result.records), run=SimpleNamespace(ingest_run_id=f"r{n}")),
                         connector=adapter.connector())
        cursor = result.next_cursor
        if result.complete:
            break
    assert result.complete
    partitions = _flow_partitions(store)
    assert tuple(partitions) == _FLOW_DAYS
    for day, lines in partitions.items():
        rows = [line["metadata"]["normalized_row"] for line in lines]
        assert len(rows) == len({r["symbol"] for r in rows}) == _FLOW_ROWS
        for line, row in zip(lines, rows):
            meta = line["metadata"]
            assert meta["trade_date"] == row["trade_date"] == day
            assert (row["market"], row["venue"], row["exchange"]) == ("TPEX", "TPEx", "TPEX")
            assert row["symbol_canonical"] == f"{row['symbol']}.TPEX"
            assert meta["available_time"] == f"{day}T12:15:00Z"
            assert meta["collector_capture_time"] == "2026-12-23T03:00:00Z"
            assert row["foreign_dealer_net_shares"] != 0
            assert (row["foreign_net_shares"] + row["investment_trust_net_shares"] + row["dealer_net_shares"]
                    == row["total_institutional_net_shares"])
        stored = {**rows[0], "available_time": lines[0]["metadata"]["available_time"]}
        for dataset in ("tw_institutional_flows", "tpex_institutional_flows"):
            observed = observations_from_row(dataset, stored, ingest_time="2026-12-23T03:00:00Z")
            assert {(o["entity"], o["event_time"], o["available_time"]) for o in observed} == {
                (rows[0]["symbol_canonical"], day, f"{day}T12:15:00Z")}
    assert writer.keyed_errors == {}


def test_tpex_flow_intake_refuses_a_row_of_another_exchange(tmp_path, monkeypatch):
    files = _tpex_flow_history(tmp_path, monkeypatch, days=_FLOW_DAYS[:1])
    [path] = [p for p in files if p.endswith("/items.jsonl")]
    files[path] = files[path].replace(b'"exchange": "TPEX"', b'"exchange": "TWSE"', 1)
    assert b'"exchange": "TWSE"' in files[path]
    with pytest.raises(SourceEvidenceError, match="not a TPEx institutional-flow row"):
        _flow_adapter(files, tmp_path).pull()


def test_readme_intake_script_stores_the_history_and_a_resent_bundle_once(ingest_client, tmp_path, monkeypatch, capsys):  # noqa: F811
    """Runs the script of deploy/collector/README.md against the real API. No schedule and no desired state."""
    import io
    import urllib.request
    from contextlib import nullcontext

    http, _, module = ingest_client
    readme = (Path(__file__).resolve().parents[3] / "deploy/collector/README.md").read_text(encoding="utf-8")
    [script] = [part.split("\nPY\n", 1)[0] for part in readme.split("python3 - <<'PY'\n")[1:]
                if _TPEX_FLOW in part.split("\nPY\n", 1)[0]]

    def urlopen(request, timeout):
        assert request.get_header("Authorization") == "Bearer token"
        response = http.request(request.get_method(), request.full_url.removeprefix("http://127.0.0.1:8097"),
                                content=request.data, headers={"Content-Type": "application/json"})
        assert response.status_code < 400, response.text
        return nullcontext(io.BytesIO(response.content))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setenv("TOKEN", "token")
    monkeypatch.delenv("API", raising=False)
    transport = FakeTransport(_tpex_flow_history(tmp_path, monkeypatch, days=_FLOW_DAYS[:2]))
    monkeypatch.setattr(CollectorBundleAdapter, "_transport", lambda self: transport)
    # The script takes the tenant from the daily T86 connector.
    assert http.post("/api/source-ingest/connectors", json={
        "connector": {"connector_id": "collector-tw-twse-t86", "source_type": "market", "provider": "x",
                      "license_scope": "x", "metadata": {"tenant_id": "tenant-a"}},
        "fetch": {"mode": "static_records", "records": []}}).status_code == 201
    store = module.runtime.market_data_storage_writer.root

    exec(compile(script, "README.md", "exec"), {})
    first = _flow_partitions(store)
    assert {day: len({r["source_id"] for r in rows}) for day, rows in first.items()} == dict.fromkeys(_FLOW_DAYS[:2], 882)
    assert all(len(rows) == 882 for rows in first.values())
    config = http.get(f"/api/source-ingest/connectors/{_TPEX_FLOW}").json()
    assert http.get(f"/api/source-ingest/connectors/{_TPEX_FLOW}/schedule").status_code == 404

    # The same bundles read again from the start.
    connector = {k: v for k, v in config["connector"].items() if k in (
        "connector_id", "source_type", "provider", "license_scope", "auth_type", "supported_modes", "auth_policy",
        "rate_limit_policy", "license_policy", "source_metadata", "metadata")}
    fetch = {k: config["fetch"][k] for k in ("mode", "adapter", "adapter_config", "max_records")}
    assert http.post("/api/source-ingest/connectors", json={
        "connector": connector, "fetch": {**fetch, "request": {"cursor": "2000-01-01T00:00:00Z#"}}}).status_code == 201
    job = http.post("/api/source-ingest/jobs", json={"connector_id": _TPEX_FLOW, "trace_id": "again"})
    assert job.status_code == 201 and job.json()["run"]["status"] == "completed", job.text
    outcome = http.get(f"/api/source-ingest/connectors/{_TPEX_FLOW}").json()["state"]["collector_outcome"]
    assert outcome["next_cursor"].endswith("backfill-2024-11-12|items=118")  # 1,000 rows were read again
    assert _flow_partitions(store) == first

    # The same pages collected again two days later.
    transport.files = _tpex_flow_history(
        tmp_path, monkeypatch, days=_FLOW_DAYS[:2], fetched="2026-12-25T03:00:00+00:00", root="again")
    capsys.readouterr()
    exec(compile(script, "README.md", "exec"), {})
    assert "completed 2026-12-25T03:00:00Z#backfill-2024-11-12" in capsys.readouterr().out
    assert _flow_partitions(store) == first


# Offline MI_INDEX replay. Generate one bundle at a time from the recorded tables,
# so a 3,660-day measurement does not include an in-memory archive of 208,620 rows.
_BREADTH = "tw_market_breadth_daily"
_MI = _REGIME_SOURCES[0]
_REPORT_DAY = "2026-11-10"


def _mi_template(*, correction=False):
    fixture = Path(__file__).resolve().parents[3] / "deploy/collector/tests/fixtures/twse_mi_index_full_20261110.json"
    tables = json.loads(fixture.read_bytes())["tables"]
    index = next(t for t in tables if t["title"].endswith("價格指數(臺灣證券交易所)"))
    breadth = next(t for t in tables if t["title"] == "漲跌證券數合計")
    if correction:
        # Recompute raw, item and bundle digests for a changed report.
        value = breadth["data"][0][1]
        breadth["data"][0][1] = "10,251(" + value.split("(", 1)[1]
    rows, items, raw = [], [], {}
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261110&type=ALLBUT0999&response=json"

    def add(item_id, dataset, table, data, **values):
        source = {"fields": table["fields"], "data": data, "title": table["title"]}
        body = json.dumps(source, ensure_ascii=False).encode()
        sha = hashlib.sha256(body).hexdigest()
        path = f"raw/{sha}.json"
        raw[path] = body
        items.append(dict(item_id=item_id, url=url, http_status=200, content_sha256=sha, raw_path=path, bytes=len(body)))
        rows.append(dict(id=item_id, url=url, dataset=dataset, exchange="TWSE", source_dataset="MI_INDEX",
                         trade_date=_REPORT_DAY, published_at=_REPORT_DAY + "T06:30:00Z", fetched_at="CAPTURE",
                         text=f"TWSE MI_INDEX {values.get('index_name', 'market breadth')} {_REPORT_DAY}",
                         lang="zh-TW", hashed_author=None, metrics={}, raw_values=source, **values))

    for line in index["data"]:
        name, close, sign, points, percent, _ = line
        add(f"twse-index-{_REPORT_DAY}-{name}", "tw_index_daily", index, [line], index_name=name,
            close=float(close.replace(",", "")), change_points=float(points.replace(",", "")) * (-1 if ">-" in sign else 1),
            change_percent=float(percent))
    groups = {}
    for i, group in enumerate(("whole_market", "stocks"), 1):
        up, down, flat, idle, other = [r[i].replace(",", "") for r in breadth["data"]]
        adv, limit_up = map(int, up[:-1].split("("))
        dec, limit_down = map(int, down[:-1].split("("))
        groups[group] = dict(advancers=adv, limit_up=limit_up, decliners=dec, limit_down=limit_down,
                             unchanged=int(flat), untraded=int(idle), no_comparison=int(other))
    add(f"twse-breadth-{_REPORT_DAY}", _BREADTH, breadth, breadth["data"], **groups)
    assert len(rows) == 57
    return rows, items, raw


class _MiReplay(BundleTransport):
    def __init__(self, days, *, daily=(), defect=None, correction=False,
                 start=datetime(2026, 12, 30, 7, tzinfo=timezone.utc)):
        rows, items, self.raw = _mi_template(correction=correction)
        if defect == "missing":
            rows.pop()
            items.pop()
        elif defect == "missing-index":
            rows, items = rows[-1:], items[-1:]
        elif defect == "partial":
            rows.clear()
            items.clear()
        elif defect:
            rows[-1]["whole_market"]["advancers"] = defect
        status = "partial" if defect == "partial" else "complete"
        manifest = dict(schema_version="collector_bundle.v1", source_id=_MI, run_id="RUN_ID",
                        collector_version="1.0.0", started_at="CAPTURE", finished_at="CAPTURE",
                        fetch_policy_hash="a" * 64, robots_decision="allowed", terms_ref="https://www.twse.com.tw/",
                        attribution="TWSE", items=items, status=status,
                        bundle_sha256=compute_bundle_sha256([i["content_sha256"] for i in items]))
        if status == "partial":
            manifest["reason"] = "parse_failed: MI_INDEX: invalid integer count '--'"
        self.template = {"manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
                         "items.jsonl": b"".join((json.dumps(r, ensure_ascii=False) + "\n").encode() for r in rows)}
        self.overrides = {}
        self.entries = {}
        for i, day in enumerate(days):
            stamp = start + timedelta(seconds=i * 5)
            run = ("close-" if day in daily else "backfill-") + day
            self.entries[run] = dict(source_id=_MI, run_id=run, date=stamp.date().isoformat(), status=status,
                                     finished_at=stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     bundle_sha256=manifest["bundle_sha256"])

    def mark_partial(self, run, *, reason=None, nonempty=False):
        template = self.template if nonempty else _MiReplay([], defect="partial").template
        manifest = json.loads(template["manifest.json"])
        manifest["status"] = "partial"
        if reason:
            manifest["reason"] = reason
        self.entries[run].update(status="partial", bundle_sha256=manifest["bundle_sha256"])
        self.overrides[run] = {**template, "manifest.json": json.dumps(manifest, ensure_ascii=False).encode()}

    def read(self, relative_path, *, max_bytes):
        if relative_path == "bundles/index.json":
            data = json.dumps({"bundles": list(self.entries.values())}).encode()
        elif relative_path == "status.json":
            last = next(reversed(self.entries.values()))
            data = json.dumps({"sources": {_MI: dict(status=last["status"], last_run_id=last["run_id"],
                                                       last_run_at=last["finished_at"], cadence_seconds=86400)}}).encode()
        else:
            _, source, folder, run, name = relative_path.split("/", 4)
            assert source == _MI and folder == self.entries[run]["date"]
            day = run[-10:]
            if name in self.raw:
                data = self.raw[name]
            else:
                data = (self.overrides.get(run, self.template)[name].replace(_REPORT_DAY.encode(), day.encode())
                        .replace(b"date=20261110", b"date=" + day.replace("-", "").encode())
                        .replace(b"RUN_ID", run.encode()).replace(b"CAPTURE", self.entries[run]["finished_at"].encode()))
        assert len(data) <= max_bytes
        return data


def _mi_adapter(root, transport):
    return CollectorBundleAdapter(connector_id=_MI, source_id=_MI, source_type="market", dataset="tw_index_daily",
                                  transport=transport, raw_root=str(root), attribution_required=True)


def _mi_intake(adapter, writer, cursor=None, run="intake"):
    from types import SimpleNamespace
    from services.source_ingestion.connectors.collector_bundle import deferred_collector_acknowledgement

    with deferred_collector_acknowledgement():
        pull = adapter.pull(cursor=cursor, trace_id="mi-replay")
    assert pull.delivery is not None
    pull.delivery.validate(pull.records)
    receipt = writer.write_run(result=SimpleNamespace(records=pull.records, run=SimpleNamespace(ingest_run_id=run)),
                               connector=adapter.connector()).to_dict()
    pull.delivery.acknowledge()
    return pull, receipt


def test_mi_daily_index_bytes_match_995c15d752(tmp_path, monkeypatch):
    from services.source_ingestion import connectors
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 31, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(connectors.collector_bundle, "datetime", Frozen)
    adapter = _mi_adapter(tmp_path, _MiReplay([_REPORT_DAY], daily=[_REPORT_DAY]))
    pull, _ = _mi_intake(adapter, MarketDataStorageWriter(tmp_path))
    assert len(pull.records) == 57
    index = (tmp_path / "normalized/tw_index_daily/date=2026-11-10/intake.jsonl").read_bytes()
    assert len(index.splitlines()) == 56
    assert hashlib.sha256(index).hexdigest() == "d7c09f2dc98edd723c42365bba4ea32c25ed2b2f92dd5d96bf486464edc90033"
    assert (tmp_path / "normalized" / _BREADTH / "date=2026-11-10/intake.jsonl").is_file()


def _run_real_mi_bundle(
    tmp_path: Path,
    replacements: list[list[str]] = (),
    *,
    aliases: dict[str, str] | None = None,
    fixed_manifest: bool = False,
):
    import sys

    repo = Path(__file__).resolve().parents[3]
    fixture_bytes = (repo / "deploy/collector/tests/fixtures/twse_mi_index_full_20261110.json").read_bytes()
    if replacements:
        payload = json.loads(fixture_bytes)
        alias_map = aliases or {}
        by_slot = {alias_map.get(row[0], row[0]): list(row) for row in replacements}
        found = set()
        for idx, row in enumerate(payload["tables"][0]["data"]):
            if row[0] in by_slot:
                payload["tables"][0]["data"][idx] = by_slot[row[0]]
                found.add(row[0])
        assert found == set(by_slot), f"missing rows in fixture: {set(by_slot) - found}"
        fixture_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    sys.path.insert(0, str(repo / "deploy/collector"))
    try:
        from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config
        from collector_stack.fetchers import FixtureTransport
        from collector_stack.privacy import AuthorHasher
        from collector_stack.runner import CollectorRunner
        from collector_stack.spiders import TwseIndexBreadthSpider
    finally:
        sys.path.remove(str(repo / "deploy/collector"))

    transport = FixtureTransport({TwseIndexBreadthSpider.build_date_url(_REPORT_DAY): fixture_bytes})
    tmp_path.mkdir(parents=True, exist_ok=True)
    salt = tmp_path / "salt"
    salt.write_bytes(b"baseline-digest-salt-0123456789abcdef-0123456789")
    root = tmp_path / "collector_root"
    runner = CollectorRunner(
        load_collector_config(DEFAULT_POLICY_PATH, env={}),
        root_dir=root,
        hasher=AuthorHasher.from_file(salt),
        transport=transport,
    )
    outcome = runner.run_source(
        _MI,
        run_id="close-2026-11-10",
        started_at="2026-12-30T07:00:00Z",
        finished_at="2026-12-30T07:00:00Z",
        collect_kwargs={"dates": [_REPORT_DAY]},
    )
    assert outcome.status == "complete"
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    if fixed_manifest:
        mkey = next(k for k in files if k.endswith("/manifest.json"))
        manifest = json.loads(files[mkey])
        manifest["fetch_policy_hash"] = "a" * 64
        manifest["attribution"] = "TWSE"
        manifest["terms_ref"] = "https://www.twse.com.tw/"
        files[mkey] = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        files["bundles/index.json"] = json.dumps(json.loads(files["bundles/index.json"])).encode("utf-8")
    return outcome, files


def test_mi_index_dash_change_bundle_ingests_stores_and_yields_catalogue_observations(tmp_path, monkeypatch):
    from services.source_ingestion import feature_catalogue as fc
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    class _MemTransport(BundleTransport):
        def __init__(self, files):
            self.files = files

        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            data = self.files[relative_path]
            assert len(data) <= max_bytes
            return data

    real_rows = [
        ["運動休閒類指數", "99.44", "", "--", "--", ""],
        ["通信網路類指數", "125.53", " ", "--", "--", ""],
        ["臺灣50指數", "6,393.45", "<p style ='color:red'>+</p>", "0.28", "--", ""],
        ["航運類指數", "208.87", "<p style ='color:green'>-</p>", "0.01", "--", ""],
    ]

    triple_dash_rows = [
        ["未含金融電子股指數", "10,554.55", "<p style ='color:green'>-</p>", "0.07", "---", ""],
        ["臺灣高股息指數", "6,288.84", "<p style ='color:green'>-</p>", "0.15", "---", ""],
        ["運動休閒類指數", "99.44", "", "---", "---", ""],
    ]

    for case, extra_rows, aliases in (
        ("real_four", real_rows, None),
        ("real_triple_dash", triple_dash_rows, {"未含金融電子股指數": "未含金融電子指數"}),
        ("taiex_unchanged", [["發行量加權股價指數", "21,000.00", "", "--", "--", ""]], None),
        ("taiex_tiny_negative", [["發行量加權股價指數", "21,000.01", "<p style ='color:green'>-</p>", "0.01", "--", ""]], None),
    ):
        case_dir = tmp_path / case
        _, files = _run_real_mi_bundle(case_dir / "collector", extra_rows, aliases=aliases)
        store = case_dir / "store"
        adapter = _mi_adapter(store, _MemTransport(files))
        pull, _ = _mi_intake(adapter, MarketDataStorageWriter(store))
        assert len(pull.records) == 57

        norm_path = store / "normalized/tw_index_daily/date=2026-11-10/intake.jsonl"
        assert norm_path.is_file()
        assert (store / "normalized" / _BREADTH / "date=2026-11-10/intake.jsonl").is_file()
        stored_lines = [json.loads(line) for line in norm_path.read_text(encoding="utf-8").splitlines()]
        assert len(stored_lines) == 56
        by_name = {rec["metadata"]["normalized_row"]["index_name"]: rec for rec in stored_lines}

        obs: list[dict] = []
        for rec in stored_lines:
            row_with_times = {
                **rec["metadata"]["normalized_row"],
                "available_time": rec["metadata"]["available_time"],
                "ingest_time": rec["metadata"]["ingest_time"],
            }
            obs.extend(fc.observations_from_row("tw_index_daily", row_with_times))

        decision = "2026-12-31T23:59:59Z"

        def obs_map(entity: str) -> dict[str, float]:
            return {
                field: fc.read_feature_series(obs, "tw_index_daily", field, decision_time=decision, entity=entity)[0]["value"]
                for field in ("close", "change_points", "change_percent")
                if fc.read_feature_series(obs, "tw_index_daily", field, decision_time=decision, entity=entity)
            }

        if case == "real_four":
            for name, close_val in (("運動休閒類指數", 99.44), ("通信網路類指數", 125.53)):
                rec = by_name[name]
                norm = rec["metadata"]["normalized_row"]
                assert norm["close"] == close_val
                assert "change_points" not in norm and "change_percent" not in norm
                assert "change_points" not in rec["metadata"] and "change_percent" not in rec["metadata"]
                assert obs_map(name) == {"close": close_val}
            for name, close_val, pts_val in (("臺灣50指數", 6393.45, 0.28), ("航運類指數", 208.87, -0.01)):
                rec = by_name[name]
                norm = rec["metadata"]["normalized_row"]
                assert norm["close"] == close_val and norm["change_points"] == pts_val
                assert "change_percent" not in norm and "change_percent" not in rec["metadata"]
                assert obs_map(name) == {"close": close_val, "change_points": pts_val}
            assert obs_map("食品類指數") == {"close": 1863.4, "change_points": -20.37, "change_percent": -1.08}
        elif case == "real_triple_dash":
            for name, close_val, pts_val in (
                ("未含金融電子股指數", 10554.55, -0.07),
                ("臺灣高股息指數", 6288.84, -0.15),
            ):
                rec = by_name[name]
                norm = rec["metadata"]["normalized_row"]
                assert norm["close"] == close_val and norm["change_points"] == pts_val
                assert "change_percent" not in norm and "change_percent" not in rec["metadata"]
                assert obs_map(name) == {"close": close_val, "change_points": pts_val}
            rec = by_name["運動休閒類指數"]
            norm = rec["metadata"]["normalized_row"]
            assert norm["close"] == 99.44
            assert "change_points" not in norm and "change_percent" not in norm
            assert "change_points" not in rec["metadata"] and "change_percent" not in rec["metadata"]
            assert obs_map("運動休閒類指數") == {"close": 99.44}
        elif case == "taiex_unchanged":
            norm = by_name["發行量加權股價指數"]["metadata"]["normalized_row"]
            assert norm["close"] == 21000.0
            assert "change_points" not in norm and "change_percent" not in norm
            assert obs_map("發行量加權股價指數") == {"close": 21000.0}
        else:
            norm = by_name["發行量加權股價指數"]["metadata"]["normalized_row"]
            assert norm["close"] == 21000.01 and norm["change_points"] == -0.01
            assert "change_percent" not in norm
            assert obs_map("發行量加權股價指數") == {"close": 21000.01, "change_points": -0.01}


def test_mi_scheduled_bundle_without_dash_matches_d7c31611fd_bytes(tmp_path, monkeypatch):
    from services.source_ingestion import connectors
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    class _MemTransport(BundleTransport):
        def __init__(self, files):
            self.files = files

        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            data = self.files[relative_path]
            assert len(data) <= max_bytes
            return data

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 31, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(connectors.collector_bundle, "datetime", Frozen)

    # Fixed manifest fields matching _MiReplay at d7c31611fd
    outcome_fixed, files_fixed = _run_real_mi_bundle(tmp_path / "fixed", fixed_manifest=True)
    index_lines = [l for l in outcome_fixed.bundle.items_path.read_bytes().splitlines(keepends=True)
                   if json.loads(l)["dataset"] == "tw_index_daily"]
    assert hashlib.sha256(b"".join(index_lines)).hexdigest() == (
        "107316404becf936211638ed75987bd330bfd907e6ca4e3740114295a84eaf4a"
    )
    store_fixed = tmp_path / "store_fixed"
    _mi_intake(_mi_adapter(store_fixed, _MemTransport(files_fixed)), MarketDataStorageWriter(store_fixed))
    norm_fixed = (store_fixed / "normalized/tw_index_daily/date=2026-11-10/intake.jsonl").read_bytes()
    assert len(norm_fixed.splitlines()) == 56
    assert hashlib.sha256(norm_fixed).hexdigest() == (
        "d7c09f2dc98edd723c42365bba4ea32c25ed2b2f92dd5d96bf486464edc90033"
    )


@pytest.mark.parametrize("mode", ["dual", "run_files", "keyed_only"])
def test_mi_backfill_provenance_no_raw_or_run_files_and_no_rewrite(tmp_path, monkeypatch, mode):
    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    day = "2012-01-02"
    transport = _MiReplay([day])
    adapter = _mi_adapter(tmp_path, transport)
    writer = MarketDataStorageWriter(tmp_path)
    pull, receipt = _mi_intake(adapter, writer)
    assert pull.complete and len(pull.records) == 1
    assert receipt["summary"]["skipped_index_rows"] == 56
    assert receipt["raw_refs"] == receipt["normalized_refs"] == receipt["feature_refs"] == []
    assert receipt["keyed_receipts"][0]["status"] == "written"
    store = keyed_dataset_store(tmp_path, _BREADTH)
    assert store.verify_partition(day)["verified"]
    meta = store.records(day)[0]["metadata"]
    assert meta["normalized_row"]["whole_market_advancers"] == 10250
    assert meta["available_time"] == meta["pit"]["available_time"] == day + "T06:30:00Z"
    assert meta["collector_capture_time"] == "2026-12-30T07:00:00Z"
    assert "raw_uri" not in meta and "MI_INDEX?date=20120102" in meta["source_uri"]
    assert meta["collector"]["run_id"] == "backfill-" + day
    assert meta["collector"]["bundle_sha256"] == transport.entries["backfill-" + day]["bundle_sha256"]
    assert meta["content_hash"] == "sha256:" + _mi_template()[1][-1]["content_sha256"]

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    assert len(before) == 3 and all(store.base in p.parents for p in before)
    _, repeat = _mi_intake(adapter, writer, run="repeat")
    assert repeat["keyed_receipts"][0]["status"] == "unchanged"
    assert snapshot() == before


@pytest.mark.parametrize("defect,reason", [("missing", "breadth table"), ("missing-index", "index table"),
                                           ("--", "whole_market.advancers"),
                                           (-1, "whole_market.advancers"), ("partial", "parse_failed")])
def test_mi_refuses_bad_date_without_filling(tmp_path, defect, reason):
    pull = _mi_adapter(tmp_path, _MiReplay(["2012-01-02"], defect=defect)).pull()
    assert not pull.records and not list(tmp_path.rglob("*"))
    rejection, = pull.observed["rejected_items"]
    assert rejection["trade_date"] == "2012-01-02" and reason in rejection["reason"]
    assert pull.complete and pull.next_cursor == rejection["cursor"]
    assert not pull.no_new_data


def test_mi_partial_backfill_does_not_strand_history_daily_or_retry(tmp_path):
    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    days = ["2012-01-02", "2012-01-03", "2012-01-04", "2012-01-05", "2026-12-30"]
    first, bad, third, fourth, daily = days
    transport = _MiReplay(days, daily=[daily])
    transport.mark_partial("backfill-" + bad)
    writer = MarketDataStorageWriter(tmp_path)
    store = keyed_dataset_store(tmp_path, _BREADTH)
    pull, receipt = _mi_intake(_mi_adapter(tmp_path, transport), writer)
    assert store.partitions() == [first, third, fourth, daily]
    assert pull.complete and pull.next_cursor.endswith("#close-" + daily)
    assert receipt["summary"]["skipped_index_rows"] == 3 * 56
    index = tmp_path / "normalized/tw_index_daily" / f"date={daily}/intake.jsonl"
    assert len(index.read_bytes().splitlines()) == 56
    rejection, = pull.observed["rejected_items"]
    assert rejection["trade_date"] == bad and "parse_failed" in rejection["reason"] and "--" in rejection["reason"]

    retry = _MiReplay([bad], start=datetime(2026, 12, 31, 7, tzinfo=timezone.utc))
    repaired, _ = _mi_intake(_mi_adapter(tmp_path, retry), writer, pull.next_cursor, "retry")
    assert repaired.complete and len(repaired.records) == 1
    assert store.partitions() == days and store.verify_partition(bad)["verified"]


@pytest.mark.parametrize("prefix,reason,nonempty", [
    ("close-", "parse_failed", False), ("backfill-", "fetch_failed", False),
    ("backfill-", "parse_failed", True), ("backfill-", "parse_zero", False),
])
def test_mi_other_partials_still_block(tmp_path, prefix, reason, nonempty):
    day = "2026-12-29"
    transport = _MiReplay([day, "2026-12-30"], daily=[day] if prefix == "close-" else [])
    transport.mark_partial(prefix + day, reason=reason, nonempty=nonempty)
    pull = _mi_adapter(tmp_path, transport).pull()
    assert not pull.records and not pull.complete
    assert pull.next_cursor.endswith(f"#{prefix}{day}|items=0")


def measure_mi_history(root):
    """Offline Linux benchmark in a fresh process. Use a new empty scratch directory."""
    import resource
    import time
    from services.source_ingestion.controller_worker import next_tick_sleep_seconds
    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    start = datetime(2012, 1, 2)
    weekdays = [(start + timedelta(days=i)).date().isoformat() for i in range((datetime(2026, 12, 30) - start).days)
                if (start + timedelta(days=i)).weekday() < 5]
    days = [weekdays[i * len(weekdays) // 3660] for i in range(3660)]
    daily = "2026-12-30"
    transport = _MiReplay([*days[:1830], daily, *days[1830:]], daily=[daily])
    # Publish the second half and the daily panel while the first half is still queued.
    full = transport.entries
    transport.entries = dict(list(full.items())[:1830])
    adapter = _mi_adapter(root, transport)
    writer = MarketDataStorageWriter(root)
    store = keyed_dataset_store(root, _BREADTH)
    cursor = daily_run = None
    started = time.monotonic()
    sizes, skipped, pause, latency = [], 0, 0, None
    for run in range(1, 100):
        if run == 2:
            arrival = time.monotonic()
            transport.entries = full
        pull, receipt = _mi_intake(adapter, writer, cursor, f"pull-{run}")
        assert not pull.observed.get("rejected_items") and pull.next_cursor != cursor
        cursor = pull.next_cursor
        skipped += receipt["summary"].get("skipped_index_rows", 0)
        sizes.append(len(pull.records))
        if latency is None and store.read_manifest(daily):
            assert list((root / "normalized/tw_index_daily" / f"date={daily}").glob("*.jsonl"))
            latency = time.monotonic() - arrival + pause
            daily_run = run
        if pull.complete:
            break
        assert pull.observed["continuation_pending"]
        pause += next_tick_sleep_seconds(tick=run, startup_missed_ticks=0, interval_seconds=86400,
                                         continuation_pending=True)
    elapsed = time.monotonic() - started
    # Check queue progress deterministically. Compare the measured latency
    # against the daily schedule in the evidence run outside the test suite.
    assert pull.complete and skipped == 3660 * 56
    assert daily_run == 4 and daily_run < run
    assert store.partitions() == sorted([*days, daily])
    assert not list((root / "raw").rglob("*backfill*"))
    for tree in ("normalized/tw_index_daily", "normalized/tw_market_breadth_daily"):
        assert [p.name for p in (root / tree).iterdir()] == [f"date={daily}"]
    files = [p for p in store.base.rglob("*") if p.is_file() and f"date={daily}" not in p.parts
             and p.name != f"date={daily}.json"]
    assert len(files) == 7321
    print(json.dumps(dict(history_files=len(files), history_bytes=sum(p.stat().st_size for p in files),
                          intake_runs=run, records_per_run=sizes, skipped_index_rows=skipped, wall_seconds=elapsed,
                          peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                          daily_run=daily_run, daily_latency_with_controller_pauses_seconds=latency)))


def test_unchanged_trade_day_runs_keep_the_hosted_no_new_data_boundary(tmp_path, monkeypatch):
    """COLLECTOR-UNCHANGED-DAY-NO-DUPLICATE-BUNDLE: real runner output, unchanged hosted adapter."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'deploy' / 'collector'))
    from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config
    from collector_stack.fetchers import FetchResponse, FixtureTransport
    from collector_stack.privacy import AuthorHasher
    from collector_stack.runner import CollectorRunner

    source = 'collector-tw-twse-price-history'
    body = (Path(__file__).resolve().parents[3] / 'deploy/collector/tests/fixtures/twse_mi_index_20261110.json').read_bytes()
    transport = FixtureTransport()
    transport.register('https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX', lambda url: FetchResponse(
        requested_url=url, final_url=url, http_status=200, body=body, headers={}))
    salt = tmp_path / 'salt'
    salt.write_bytes(b'unit-test-salt-at-least-32-bytes-long')
    root = tmp_path / 'collector'
    runner = CollectorRunner(load_collector_config(DEFAULT_POLICY_PATH), root_dir=root,
                             transport=transport, hasher=AuthorHasher.from_file(salt))
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def run(run_id, hours_ago):
        stamp = now - timedelta(hours=hours_ago)
        assert runner.run_source(source, run_id=run_id, started_at=stamp, finished_at=stamp,
                                 collect_kwargs={'dates': ['2026-11-10']}).status == 'complete'

    cursors = [None]  # the scheduler hands the committed watermark back to the next pull

    def pull():
        files = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
        adapter = adapter_for(files, json.loads(files['bundles/index.json'])['bundles'], tmp_path,
                              source_id=source, source_type='market', dataset='tw_price_daily', max_records=1000)
        result = adapter.pull(cursor=cursors[-1])
        adapter.save_resume_cursor(result)
        cursors.append(result.next_cursor)
        return result, files

    run('first', 21)
    first, before = pull()
    assert first.records and first.observed['health_state'] == 'healthy'
    run('again-1', 20)
    run('again-2', 19)
    second, after = pull()
    assert second.records == () and second.no_new_data is True and second.complete is True
    assert second.observed['health_state'] == 'healthy', second.observed
    assert second.next_cursor == first.next_cursor
    assert [n for n in after if n.startswith('bundles/' + source)] == \
        [n for n in before if n.startswith('bundles/' + source)]
    status = json.loads(after['status.json'])
    assert status['sources'][source]['last_run_id'] == 'first'
    assert datetime.fromisoformat(status['updated_at'].replace('Z', '+00:00')) == now - timedelta(hours=19)

    # 21h after 'first' (past 3/4 of the daily cadence) the same content is published again as hard links.
    run('aged', 0)
    third, republished = pull()
    assert third.observed['health_state'] == 'healthy', third.observed
    assert third.complete is True
    # A published bundle is consumed again, as every scheduled run was before; the record ids do not change.
    assert sorted(r.source_id for r in third.records) == sorted(r.source_id for r in first.records)
    assert json.loads(republished['status.json'])['sources'][source]['last_run_id'] == 'aged'
    raw = [p for p in (root / 'bundles' / source).rglob('raw/*')]
    assert len({p.stat().st_ino for p in raw}) * 2 == len(raw)
