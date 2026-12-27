"""Manual collector-host run of the four TWSE volume-component reports
(INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-4).

Use the committed policy with offline report rows from test_intraday_volume_components.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from collector_stack import cli, runner as runner_module, spiders
from collector_stack.config import DEFAULT_POLICY_PATH, CollectorConfigError, load_collector_config
from collector_stack.fetchers import FetchAccessBlockedError, FixtureTransport
from collector_stack.runner import CollectorRunner, SourceDisabledError, SourcePausedError
from services.source_ingestion.connectors.collector_bundle import (
    CollectorBundleAdapter,
    LocalDirectoryBundleTransport,
)
from services.source_ingestion.market_data_storage import MarketDataStorageWriter

from test_intraday_volume_components import CATEGORIES, DAY, SOURCE, component_url, report_payload

NOW = "2026-12-22T10:00:00Z"  # 18:00 Asia/Taipei
RUN_ID = "volume-components-20261222T100000Z"
SYMBOLS = ["2330", "0050"]


def transport_with(payloads: dict | None = None) -> FixtureTransport:
    transport = FixtureTransport()
    for category, payload in (payloads or {c: report_payload(c) for c in CATEGORIES}).items():
        transport.register(component_url(category), json.dumps(payload, ensure_ascii=False))
    return transport


def make_runner(host: Path, transport, hasher) -> CollectorRunner:
    return CollectorRunner(load_collector_config(DEFAULT_POLICY_PATH, env={}), root_dir=host,
                           transport=transport, hasher=hasher)


def run(runner: CollectorRunner, symbols=SYMBOLS, *, run_id: str = RUN_ID):
    return runner.run_volume_components(
        run_id=run_id, dates=[DAY], symbols_filter=symbols, started_at=NOW, finished_at=NOW)


def bundle_dirs(host: Path) -> list[Path]:
    return sorted(p.parent for p in (host / "bundles").rglob("manifest.json"))


def test_committed_policy_fetches_all_four_paths_without_updating_price_status(tmp_path, test_hasher):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    outcome = run(runner)
    assert [call["url"] for call in transport.calls] == [component_url(c) for c in CATEGORIES]
    assert bundle_dirs(tmp_path / "host") == [outcome.bundle.bundle_dir]
    assert not (tmp_path / "host" / "status.json").exists()


@pytest.mark.parametrize("symbols", [None, [], ["", "  "]])
def test_missing_symbol_list_is_refused_before_any_request(tmp_path, test_hasher, symbols):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    with pytest.raises(CollectorConfigError, match="explicit symbol list"):
        run(runner, symbols)
    assert transport.calls == []
    assert bundle_dirs(tmp_path / "host") == []


def test_runner_bundle_is_imported_by_the_existing_connector(tmp_path, test_hasher, monkeypatch):
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,0050.TWSE")
    host, root = tmp_path / "host", tmp_path / "root"
    runner = make_runner(host, transport_with(), test_hasher)
    # The connector reads status.json, which the host's price runs have already written.
    runner.bundle_writer.update_host_status(
        source_id=SOURCE, status="complete", last_run_at="2026-12-22T06:40:00Z",
        last_run_id="close-2026-12-22-1440")
    outcome = run(runner)

    assert outcome.status == "complete" and outcome.run_id == RUN_ID
    assert bundle_dirs(host) == [outcome.bundle.bundle_dir]
    assert len(outcome.bundle.manifest["items"]) == 8
    adapter = CollectorBundleAdapter(
        connector_id=SOURCE, source_id=SOURCE, source_type="market", dataset="tw_price_daily",
        raw_root=str(root), transport=LocalDirectoryBundleTransport(host), attribution_required=True,
        read_budget_seconds=None)
    result = adapter.pull(cursor=None)
    assert result.complete and len(result.records) == 8
    MarketDataStorageWriter(root).write_run(
        result=SimpleNamespace(records=result.records, run=SimpleNamespace(ingest_run_id="components-1")),
        connector=adapter.connector())
    stored = [line for path in (root / "normalized" / spiders.VOLUME_COMPONENT_DATASET).rglob("*.jsonl")
              for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(stored) == 8


@pytest.mark.parametrize("category", CATEGORIES)
def test_one_bad_report_writes_no_bundle(tmp_path, test_hasher, category):
    payloads = {c: report_payload(c) for c in CATEGORIES}
    payloads[category]["date"] = "20261221"
    runner = make_runner(tmp_path / "host", transport_with(payloads), test_hasher)
    with pytest.raises(spiders.TwseVolumeComponentParseError):
        run(runner)
    assert bundle_dirs(tmp_path / "host") == []
    assert not (tmp_path / "host" / "bundles" / "index.json").exists()


def test_no_matching_symbol_is_not_a_success(tmp_path, test_hasher):
    runner = make_runner(tmp_path / "host", transport_with(), test_hasher)
    with pytest.raises(runner_module.VolumeComponentsEmptyError):
        run(runner, ["9999"])
    assert bundle_dirs(tmp_path / "host") == []


def test_price_source_status_and_run_state_are_untouched(tmp_path, test_hasher):
    host = tmp_path / "host"
    runner = make_runner(host, transport_with(), test_hasher)
    runner.state_store.record_run_outcome(
        source_id=SOURCE, run_id="close-2026-12-22-1440", finished_at="2026-12-22T06:40:00Z",
        policy_hash=runner.config.get_source(SOURCE).policy_hash, block_reason=None)
    runner.bundle_writer.update_host_status(
        source_id=SOURCE, status="complete", last_run_at="2026-12-22T06:40:00Z",
        last_run_id="close-2026-12-22-1440")
    watched = [host / "status.json", host / "bundles" / "status.json"]
    before = [p.read_bytes() for p in watched]
    price = runner.state_store.get_source_state(SOURCE).to_dict()

    run(runner)

    assert [p.read_bytes() for p in watched] == before
    assert runner.state_store.get_source_state(SOURCE).to_dict() == price
    index = json.loads((host / "bundles" / "index.json").read_text())
    assert [e["run_id"] for e in index["bundles"]] == [RUN_ID]


def test_access_block_writes_nothing_and_keeps_price_source_state(tmp_path, test_hasher):
    transport = transport_with()
    transport.register(component_url("intraday_odd"), "denied", http_status=403)
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    with pytest.raises(FetchAccessBlockedError):
        run(runner)
    assert bundle_dirs(tmp_path / "host") == []
    assert set(json.loads(runner.state_store.state_file.read_text())["sources"]) == {
        runner_module.VOLUME_COMPONENTS_STATE_KEY}


@pytest.mark.parametrize("gate, error", [("disabled", SourceDisabledError), ("paused", SourcePausedError)])
def test_disabled_or_paused_source_makes_no_request(tmp_path, test_hasher, monkeypatch, gate, error):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    policy = runner.config.get_source(SOURCE)
    if gate == "disabled":
        monkeypatch.setitem(runner.config.sources, SOURCE, replace(policy, enabled=False))
    else:
        for number in (1, 2):
            state = runner.state_store.record_run_outcome(
                source_id=SOURCE, run_id=f"run-{number}", finished_at=NOW,
                policy_hash=policy.policy_hash, block_reason="http_403:x")
            assert state.paused is (number == 2)
    with pytest.raises(error):
        run(runner)
    assert transport.calls == []


def test_run_id_without_the_components_prefix_and_other_sources_are_refused(tmp_path, test_hasher):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    with pytest.raises(CollectorConfigError, match="volume-components-"):
        run(runner, run_id="run-20261222")
    assert transport.calls == []


def cli_args(tmp_path: Path, *extra: str) -> list[str]:
    salt = tmp_path / "salt"
    salt.write_bytes(b"host-local-test-salt-9f8e7d6c5b4a3210-never-committed")
    return ["--policy-file", str(DEFAULT_POLICY_PATH), "--root-dir", str(tmp_path / "host"), "--salt-file", str(salt),
            "run", "--source", SOURCE, "--volume-components", *extra]


DATE_ARGS = ("--start-date", DAY, "--end-date", DAY)


def test_cli_manual_run_writes_a_components_bundle(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner_module, "LiveScraplingTransport", transport_with)
    assert cli.main(cli_args(tmp_path, "--symbols", "2330.TWSE,9999", *DATE_ARGS)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["run_id"].startswith("volume-components-")
    assert (report["status"], report["items"], report["missing_symbols"]) == ("complete", 4, ["9999"])
    assert [str(p) for p in bundle_dirs(tmp_path / "host")] == [report["bundle_dir"]]


@pytest.mark.parametrize("extra", [
    DATE_ARGS,  # no symbol list
    ("--symbols", " , ", *DATE_ARGS),
    ("--symbols", "2330"),  # no date
])
def test_cli_refuses_incomplete_arguments_without_fetching(tmp_path, monkeypatch, capsys, extra):
    transport = transport_with()
    monkeypatch.setattr(runner_module, "LiveScraplingTransport", lambda: transport)
    with pytest.raises(SystemExit) as refused:
        cli.main(cli_args(tmp_path, *extra))
    assert refused.value.code == 2
    assert transport.calls == [] and bundle_dirs(tmp_path / "host") == []


def test_cli_access_block_fails_without_output(tmp_path, monkeypatch, capsys):
    transport = transport_with()
    transport.register(component_url("intraday_odd"), "denied", http_status=403)
    monkeypatch.setattr(runner_module, "LiveScraplingTransport", lambda: transport)
    with pytest.raises(FetchAccessBlockedError):
        cli.main(cli_args(tmp_path, "--symbols", "2330", *DATE_ARGS))
    assert capsys.readouterr().out == ""
    assert [c["url"] for c in transport.calls] == [component_url("intraday_odd")]
    assert bundle_dirs(tmp_path / "host") == []


@pytest.mark.parametrize("symbols, pattern", [
    (["2330.TPEX"], "explicit symbol list"),
    (["6488.TWO", "2330.TPEX"], "explicit symbol list"),
    (["2330."], "invalid volume component symbol list"),
    (["2330.TWSE", "2330."], "invalid volume component symbol list"),
])
def test_non_twse_or_empty_suffix_manual_run_makes_zero_requests(tmp_path, test_hasher, symbols, pattern):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    with pytest.raises(CollectorConfigError, match=pattern):
        run(runner, symbols)
    assert transport.calls == [] and bundle_dirs(tmp_path / "host") == []


def test_mixed_manual_run_fetches_twse_only(tmp_path, test_hasher):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    outcome = run(runner, ["6488.TPEX", "2330.TWSE", "2330.TPEX"])
    rows = [json.loads(line) for line in outcome.bundle.items_path.read_text(encoding="utf-8").splitlines()]
    assert len(transport.calls) == 4
    assert {r["symbol"] for r in rows} == {"2330"}


@pytest.mark.parametrize("symbols", ["2330.TPEX", "2330."])
def test_cli_refuses_non_twse_only_or_empty_suffix_without_fetching(tmp_path, monkeypatch, symbols):
    transport = transport_with()
    monkeypatch.setattr(runner_module, "LiveScraplingTransport", lambda: transport)
    with pytest.raises(SystemExit) as refused:
        cli.main(cli_args(tmp_path, "--symbols", symbols, *DATE_ARGS))
    assert refused.value.code == 2
    assert transport.calls == [] and bundle_dirs(tmp_path / "host") == []


@pytest.mark.parametrize("bad_run_id", [
    "volume-components-manual|items=bad",
    "volume-components-manual test",
    f"volume-components-{'x' * 160}",
    "volume-components-a..b",
])
def test_invalid_component_run_id_rejected_before_any_request(tmp_path, test_hasher, monkeypatch, bad_run_id):
    transport = transport_with()
    runner = make_runner(tmp_path / "host", transport, test_hasher)
    with pytest.raises(CollectorConfigError):
        run(runner, run_id=bad_run_id)
    assert transport.calls == [] and bundle_dirs(tmp_path / "host") == []

    monkeypatch.setattr(runner_module, "LiveScraplingTransport", lambda: transport)
    with pytest.raises(SystemExit) as refused:
        cli.main(cli_args(tmp_path, "--symbols", "2330", "--run-id", bad_run_id, *DATE_ARGS))
    assert refused.value.code == 2
    assert transport.calls == [] and bundle_dirs(tmp_path / "host") == []
