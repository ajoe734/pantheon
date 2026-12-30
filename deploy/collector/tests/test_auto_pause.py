"""Tests for automatic source pause on two consecutive HTTP 429, 403, or login redirects (AC5, SD §6.3)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from collector_stack.bundle import verify_bundle_directory
from collector_stack.config import (
    DEFAULT_POLICY_PATH,
    load_collector_config,
    validate_collector_config,
)
from collector_stack.fetchers import FetchResponse, FixtureTransport
from collector_stack.privacy import AuthorHasher
from collector_stack.runner import CollectorRunner, SourcePausedError


@pytest.mark.parametrize(
    ("first_resp", "second_resp", "expected_reason_substr"),
    [
        (
            FetchResponse(
                requested_url="https://www.threads.com/search?q=台股&serp_type=default",
                final_url="https://www.threads.com/search?q=台股&serp_type=default",
                http_status=429,
                body=b"Too Many Requests",
            ),
            FetchResponse(
                requested_url="https://www.threads.com/search?q=台股&serp_type=default",
                final_url="https://www.threads.com/search?q=台股&serp_type=default",
                http_status=429,
                body=b"Too Many Requests",
            ),
            "http_429",
        ),
        (
            FetchResponse(
                requested_url="https://www.threads.com/search?q=台股&serp_type=default",
                final_url="https://www.threads.com/search?q=台股&serp_type=default",
                http_status=403,
                body=b"Forbidden",
            ),
            FetchResponse(
                requested_url="https://www.threads.com/search?q=台股&serp_type=default",
                final_url="https://www.threads.com/search?q=台股&serp_type=default",
                http_status=403,
                body=b"Forbidden",
            ),
            "http_403",
        ),
        (
            FetchResponse(
                requested_url="https://www.threads.com/search?q=台股&serp_type=default",
                final_url="https://www.threads.com/accounts/login/?next=/search",
                http_status=200,
                body=b"<html>Login</html>",
            ),
            FetchResponse(
                requested_url="https://www.threads.com/search?q=台股&serp_type=default",
                final_url="https://www.threads.com/login",
                http_status=302,
                body=b"",
                headers={"location": "https://www.threads.com/login"},
            ),
            "login_redirect",
        ),
    ],
)
def test_rate_limit_pauses_immediately_and_repeated_authorization_blocks_pause(
    tmp_path: Path,
    test_hasher: AuthorHasher,
    first_resp: FetchResponse,
    second_resp: FetchResponse,
    expected_reason_substr: str,
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    responses = [first_resp, second_resp]
    transport = FixtureTransport(
        {
            "https://www.threads.com/search": lambda _url: responses.pop(0),
        }
    )
    runner = CollectorRunner(
        config,
        root_dir=tmp_path,
        hasher=test_hasher,
        transport=transport,
    )

    rate_limited = expected_reason_substr == "http_429"
    outcome_1 = runner.run_source(
        "collector-tw-threads",
        run_id="run-block-1",
        started_at="2026-11-10T01:00:00Z",
        finished_at="2026-11-10T01:00:05Z",
    )
    assert outcome_1.status == ("paused" if rate_limited else "partial")
    assert outcome_1.state.paused is rate_limited
    assert outcome_1.state.consecutive_blocks == 1

    # 2nd consecutive block -> auto-paused, manifest has status="paused"
    outcome_2 = runner.run_source(
        "collector-tw-threads",
        run_id="run-block-2",
        started_at="2026-11-11T07:00:00Z",
        finished_at="2026-11-11T07:00:05Z",
    )
    assert outcome_2.status == "paused"
    assert outcome_2.state.paused is True
    assert outcome_2.state.consecutive_blocks == (1 if rate_limited else 2)

    manifest = verify_bundle_directory(outcome_2.bundle.bundle_dir)
    assert manifest["status"] == "paused"
    assert expected_reason_substr in manifest["paused_reason"]
    assert manifest["items"] == []

    status_doc = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status_doc["sources"]["collector-tw-threads"]["status"] == "paused"
    assert expected_reason_substr in status_doc["sources"]["collector-tw-threads"]["paused_reason"]

    # 3rd run is refused while paused without making any request
    calls_before = len(transport.calls)
    with pytest.raises(SourcePausedError, match="auto-paused"):
        runner.run_source("collector-tw-threads", run_id="run-block-3", started_at="2026-11-11T08:00:00Z")
    assert len(transport.calls) == calls_before


def test_single_block_followed_by_success_resets_counter_and_config_change_resumes_paused_source(
    tmp_path: Path,
    fixtures_dir: Path,
    test_hasher: AuthorHasher,
) -> None:
    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    config = validate_collector_config(raw, env={})
    good_html = (fixtures_dir / "threads_search.html").read_bytes()

    url = "https://www.threads.com/search?q=台股&serp_type=default"
    seq = [
        FetchResponse(requested_url=url, final_url=url, http_status=403, body=b"forbidden"),
        FetchResponse(requested_url=url, final_url=url, http_status=200, body=good_html),
        FetchResponse(requested_url=url, final_url=url, http_status=403, body=b"forbidden 1"),
        FetchResponse(requested_url=url, final_url=url, http_status=429, body=b"rate limited 2"),
        FetchResponse(requested_url=url, final_url=url, http_status=200, body=good_html),
    ]
    transport = FixtureTransport({"https://www.threads.com/search": lambda _u: seq.pop(0)})
    runner = CollectorRunner(config, root_dir=tmp_path, hasher=test_hasher, transport=transport)

    # 1 block then 1 success -> resets consecutive_blocks to 0
    r1 = runner.run_source(
        "collector-tw-threads",
        run_id="r1",
        started_at="2026-11-10T01:00:00Z",
        finished_at="2026-11-10T01:00:05Z",
    )
    assert r1.state.consecutive_blocks == 1
    r2 = runner.run_source(
        "collector-tw-threads",
        run_id="r2",
        started_at="2026-11-10T02:00:00Z",
        finished_at="2026-11-10T02:00:05Z",
    )
    assert r2.status == "complete"
    assert r2.state.consecutive_blocks == 0

    # Now 2 consecutive blocks (403 then 429) -> pauses with both auth and retry_at requirements
    runner.run_source(
        "collector-tw-threads",
        run_id="r3",
        started_at="2026-11-10T03:00:00Z",
        finished_at="2026-11-10T03:00:05Z",
    )
    r4 = runner.run_source(
        "collector-tw-threads",
        run_id="r4",
        started_at="2026-11-10T04:00:00Z",
        finished_at="2026-11-10T04:00:05Z",
    )
    assert r4.status == "paused"
    assert r4.state.paused is True
    assert r4.state.retry_at == "2026-11-11T04:00:05Z"

    # Operator updates fetch policy (e.g., increases min_interval_seconds)
    updated_raw = copy.deepcopy(raw)
    updated_raw["sources"]["collector-tw-threads"]["min_interval_seconds"] = 30.0
    updated_config = validate_collector_config(updated_raw, env={})
    resumed_runner = CollectorRunner(
        updated_config, root_dir=tmp_path, hasher=test_hasher, transport=transport
    )
    calls_before_retry = len(transport.calls)

    # 1) Policy change before 429 retry_at must remain paused with no HTTP request
    with pytest.raises(SourcePausedError, match="auto-paused"):
        resumed_runner.run_source(
            "collector-tw-threads",
            run_id="r5-early-policy",
            started_at="2026-11-10T05:00:00Z",
            finished_at="2026-11-10T05:00:05Z",
        )
    assert len(transport.calls) == calls_before_retry

    # 2) Past 429 retry_at without policy change must remain paused with no HTTP request
    with pytest.raises(SourcePausedError, match="auto-paused"):
        runner.run_source(
            "collector-tw-threads",
            run_id="r5-no-policy",
            started_at="2026-11-11T05:00:00Z",
            finished_at="2026-11-11T05:00:05Z",
        )
    assert len(transport.calls) == calls_before_retry

    # 3) Both policy change AND retry_at satisfied -> resumes source
    r5 = resumed_runner.run_source(
        "collector-tw-threads",
        run_id="r5",
        started_at="2026-11-11T05:00:00Z",
        finished_at="2026-11-11T05:00:05Z",
    )
    assert r5.status == "complete"
    assert r5.state.paused is False
    assert r5.state.retry_at is None


def test_authorization_only_pause_resumes_immediately_on_policy_change(
    tmp_path: Path,
    fixtures_dir: Path,
    test_hasher: AuthorHasher,
) -> None:
    raw = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    config = validate_collector_config(raw, env={})
    good_html = (fixtures_dir / "threads_search.html").read_bytes()

    url = "https://www.threads.com/search?q=台股&serp_type=default"
    seq = [
        FetchResponse(requested_url=url, final_url=url, http_status=403, body=b"forbidden 1"),
        FetchResponse(requested_url=url, final_url=url, http_status=403, body=b"forbidden 2"),
        FetchResponse(requested_url=url, final_url=url, http_status=200, body=good_html),
    ]
    transport = FixtureTransport({"https://www.threads.com/search": lambda _u: seq.pop(0)})
    runner = CollectorRunner(config, root_dir=tmp_path, hasher=test_hasher, transport=transport)

    runner.run_source(
        "collector-tw-threads",
        run_id="auth-1",
        started_at="2026-11-10T01:00:00Z",
        finished_at="2026-11-10T01:00:05Z",
    )
    r2 = runner.run_source(
        "collector-tw-threads",
        run_id="auth-2",
        started_at="2026-11-10T02:00:00Z",
        finished_at="2026-11-10T02:00:05Z",
    )
    assert r2.status == "paused"
    assert r2.state.paused is True
    assert r2.state.retry_at is None

    updated_raw = copy.deepcopy(raw)
    updated_raw["sources"]["collector-tw-threads"]["min_interval_seconds"] = 30.0
    updated_config = validate_collector_config(updated_raw, env={})
    resumed_runner = CollectorRunner(
        updated_config, root_dir=tmp_path, hasher=test_hasher, transport=transport
    )
    r3 = resumed_runner.run_source(
        "collector-tw-threads",
        run_id="auth-3",
        started_at="2026-11-10T02:10:00Z",
        finished_at="2026-11-10T02:10:05Z",
    )
    assert r3.status == "complete"
    assert r3.state.paused is False
    assert r3.state.retry_at is None


def test_news_rss_one_route_error_does_not_abort_block_or_auto_pause_other_routes(
    tmp_path: Path,
    fixtures_dir: Path,
    test_hasher: AuthorHasher,
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    cna_xml = (fixtures_dir / "rsshub_cna.xml").read_bytes()
    udn_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>UDN 財經</title>'
        "<item><title>台積電2330法說會展望</title>"
        "<description>台積電（2330）公布最新營收。</description>"
        "<link>https://udn.com/news/story/7240/8381234</link>"
        "<guid>https://udn.com/news/story/7240/8381234</guid>"
        "<pubDate>Wed, 25 Nov 2026 06:40:00 GMT</pubDate></item>"
        "</channel></rss>"
    ).encode("utf-8")

    # Even when one route returns 403/503 on three consecutive runs, the other routes are fetched
    # and the source is never blocked or auto-paused.
    transport = FixtureTransport(
        {
            "http://rsshub:1200/cna/aie": cna_xml,
            "http://rsshub:1200/cna/asc": FetchResponse(
                requested_url="http://rsshub:1200/cna/asc",
                final_url="http://rsshub:1200/cna/asc",
                http_status=403,
                body=b"upstream route blocked",
            ),
            "http://rsshub:1200/udn/news/breakingnews/6": udn_xml,
            "http://rsshub:1200/udn/news/breakingnews/11": FetchResponse(
                requested_url="http://rsshub:1200/udn/news/breakingnews/11",
                final_url="http://rsshub:1200/udn/news/breakingnews/11",
                http_status=503,
                body=b"upstream route 503",
            ),
        }
    )
    runner = CollectorRunner(config, root_dir=tmp_path, hasher=test_hasher, transport=transport)
    for idx in range(1, 4):
        outcome = runner.run_source("collector-news-rss", run_id=f"news-run-{idx}")
        assert outcome.status == "complete"
        assert outcome.state.paused is False
        assert outcome.state.consecutive_blocks == 0
        manifest = verify_bundle_directory(outcome.bundle.bundle_dir)
        assert [m["item_id"] for m in manifest["items"]] == [
            "news-cna-202611250147-aspx",
            "news-udn-8381234",
        ]
        assert manifest["route_errors"] == {
            "/cna/asc": "http_403:http://rsshub:1200/cna/asc",
            "/udn/news/breakingnews/11": "http_503",
        }
