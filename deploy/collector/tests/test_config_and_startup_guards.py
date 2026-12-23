"""Tests for start-up configuration validation and safety guards (AC1, AC6, AC7)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from collector_stack.cli import main as cli_main
from collector_stack.config import (
    ARCHIVABLE_SOURCE_IDS,
    DEFAULT_POLICY_PATH,
    EXCHANGE_WEBSITE_SOURCE_IDS,
    CollectorConfigError,
    load_collector_config,
    validate_collector_config,
)
from collector_stack.fetchers import FixtureTransport
from collector_stack.privacy import AuthorHasher
from collector_stack.runner import CollectorRunner, SourceDisabledError
from collector_stack.spiders import InstagramPopularTagSpider


def _raw_policy() -> dict:
    return json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))


def test_default_policy_loads_and_cli_validates(capsys: pytest.CaptureFixture[str]) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    assert config.schema_version == "collector_fetch_policy.v1"
    assert config.purpose == "aggregate market attention and sentiment research"
    assert config.auto_pause_consecutive_blocks == 2
    assert config.raw_retention_days == 90

    rc = cli_main(["--policy-file", str(DEFAULT_POLICY_PATH), "validate-config"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "valid"
    assert "collector-tw-cmoney-forum" not in out["disabled_sources"]
    assert "collector-tw-ptt-mirrors" in out["disabled_sources"]
    for sid in EXCHANGE_WEBSITE_SOURCE_IDS:
        src = config.get_source(sid)
        # The institutional-flow source only loads history, so it has no daily schedule.
        assert src.enabled is (sid != "collector-tw-tpex-institutional-flow")
        assert src.max_connections == 1
        assert src.min_interval_seconds >= 5.0
        assert src.raw_config["backfill_page_granularity"] == "per_date_all_stocks"
        assert src.raw_config["two_year_backfill_requests"] == 488


@pytest.mark.parametrize(
    ("mutator", "expected_match"),
    [
        (lambda d: d.update(stealth_fetching=True), "stealth_fetching=true"),
        (lambda d: d.update(cloudflare_turnstile_bypass=True), "cloudflare_turnstile_bypass=true"),
        (lambda d: d.update(proxy_rotation=True), "proxy_rotation=true"),
        (lambda d: d.update(proxies=["http://10.0.0.1:8080"]), "proxies"),
        (lambda d: d.update(captcha_solving=True), "captcha_solving=true"),
        (lambda d: d.update(captcha_solver="2captcha"), "captcha_solver"),
        (lambda d: d.update(logged_in_sessions=True), "logged_in_sessions=true"),
        (lambda d: d.update(cookie_reuse=True), "cookie_reuse=true"),
        (lambda d: d.update(browser_user_agent_mode="spoof_safari"), "browser_user_agent_mode"),
        (
            lambda d: d["sources"]["collector-tw-threads"].update(stealth=True),
            "stealth=true",
        ),
        (
            lambda d: d["sources"]["collector-tw-threads"].update(fetcher="stealth"),
            "fetcher='stealth'",
        ),
        (
            lambda d: d["sources"]["collector-tw-threads"].update(proxy_url="socks5://127.0.0.1:9050"),
            "proxy_url",
        ),
        (
            lambda d: d["sources"]["collector-tw-threads"].update(solve_captcha=True),
            "solve_captcha=true",
        ),
        (
            lambda d: d["sources"]["collector-tw-threads"].update(logged_in=True),
            "logged_in",
        ),
        (
            lambda d: d["sources"]["collector-tw-threads"].update(cookies={"sessionid": "abc"}),
            "cookies",
        ),
    ],
)
def test_startup_refuses_stealth_proxy_captcha_and_login_configs(
    mutator, expected_match: str
) -> None:
    raw = _raw_policy()
    mutator(raw)
    with pytest.raises(CollectorConfigError, match=expected_match):
        validate_collector_config(raw, env={})


@pytest.mark.parametrize(
    ("env_key", "env_val"),
    [
        ("COLLECTOR_STEALTH", "1"),
        ("COLLECTOR_PROXY_URL", "http://proxy.example:8080"),
        ("HTTPS_PROXY", "http://proxy.example:8080"),
        ("COLLECTOR_CAPTCHA_KEY", "secret"),
        ("COLLECTOR_SESSION_COOKIE", "sid=123"),
    ],
)
def test_startup_refuses_forbidden_environment_variables(env_key: str, env_val: str) -> None:
    raw = _raw_policy()
    with pytest.raises(CollectorConfigError, match=env_key):
        validate_collector_config(raw, env={env_key: env_val})


def test_instagram_only_permits_logged_out_popular_tag_pages(
    test_hasher: AuthorHasher,
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    ig_policy = config.get_source("collector-tw-instagram-popular")
    assert ig_policy.logged_in is False
    assert ig_policy.raw_config["popular_tags_only"] is True

    spider = InstagramPopularTagSpider(
        ig_policy, transport=FixtureTransport(), hasher=test_hasher
    )
    for forbidden_url in (
        "https://www.instagram.com/instagram/",
        "https://www.instagram.com/explore/search/keyword/?q=%E5%8F%B0%E8%82%A1",
        "https://www.instagram.com/accounts/login/",
        "https://www.instagram.com/p/ABC123/",
        "https://www.instagram.com/reel/XYZ789/",
    ):
        with pytest.raises(CollectorConfigError):
            spider.collect(url=forbidden_url)


def test_cmoney_enabled_and_ptt_mirrors_disabled_by_default(
    tmp_path: Path, test_hasher: AuthorHasher
) -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    cmoney = config.get_source("collector-tw-cmoney-forum")
    ptt_mirrors = config.get_source("collector-tw-ptt-mirrors")
    assert cmoney.enabled is True
    assert ptt_mirrors.enabled is False

    runner = CollectorRunner(
        config,
        root_dir=tmp_path,
        hasher=test_hasher,
        transport=FixtureTransport(),
    )
    with pytest.raises(SourceDisabledError, match="disabled by default"):
        runner.run_source("collector-tw-ptt-mirrors", run_id="run-disabled-check")


@pytest.mark.parametrize(
    ("source_id", "field_name", "bad_value", "expected_match"),
    [
        ("collector-tw-twse-t86", "max_connections", 2, "max_connections=1"),
        ("collector-tw-twse-t86", "min_interval_seconds", 4.9, "min_interval_seconds must be >= 5.0"),
        ("collector-tw-twse-price-history", "max_connections", 3, "max_connections=1"),
        ("collector-tw-twse-price-history", "min_interval_seconds", 1.0, "min_interval_seconds must be >= 5.0"),
        ("collector-tw-tpex-price-history", "max_connections", 2, "max_connections=1"),
        ("collector-tw-tpex-price-history", "min_interval_seconds", 2.0, "min_interval_seconds must be >= 5.0"),
        ("collector-tw-tpex-institutional-flow", "max_connections", 2, "max_connections=1"),
        ("collector-tw-tpex-institutional-flow", "min_interval_seconds", 4.9, "min_interval_seconds must be >= 5.0"),
        ("collector-tw-tpex-institutional-flow", "backfill_page_granularity", "per_symbol", "per_date_all_stocks"),
        (
            "collector-tw-twse-price-history",
            "backfill_page_granularity",
            "per_symbol_monthly",
            "per_date_all_stocks",
        ),
    ],
)
def test_exchange_website_sources_enforce_single_connection_and_five_second_rate_limit(
    source_id: str, field_name: str, bad_value: object, expected_match: str
) -> None:
    raw = _raw_policy()
    raw["sources"][source_id][field_name] = bad_value
    with pytest.raises(CollectorConfigError, match=expected_match):
        validate_collector_config(raw, env={})


def test_dropped_tpex_flows_and_disabled_by_build_sources_are_refused() -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    assert "collector-tw-tpex-flows" not in config.sources
    with pytest.raises(CollectorConfigError, match="dropped per DEV_PLAN"):
        config.get_source("collector-tw-tpex-flows")

    raw = copy.deepcopy(_raw_policy())
    raw["sources"]["collector-yahoo-news"] = copy.deepcopy(raw["sources"]["collector-news-rss"])
    raw["sources"]["collector-yahoo-news"]["source_id"] = "collector-yahoo-news"
    with pytest.raises(CollectorConfigError, match="DISABLED_BY_BUILD"):
        validate_collector_config(raw, env={})


@pytest.mark.parametrize("sid", ["collector-paper-arxiv", "collector-paper-openalex", "collector-gdelt"])
@pytest.mark.parametrize("terms", [None, [], "momentum", ["not-in-fixed-vocabulary"], ["momentum", "momentum"], ['momentum OR site:evil']])
def test_query_terms_fail_closed_at_startup(sid, terms):
    raw = _raw_policy()
    raw["sources"][sid]["query_terms"] = terms
    with pytest.raises(CollectorConfigError, match="fixed vocabulary"):
        validate_collector_config(raw, env={})


def test_missing_vocabulary_and_social_steering_fail_closed(tmp_path, monkeypatch):
    from collector_stack import config as module
    raw = _raw_policy()
    raw["sources"]["collector-tw-threads"]["query_terms"] = ["momentum"]
    with pytest.raises(CollectorConfigError, match="cannot be steered"):
        validate_collector_config(raw, env={})
    monkeypatch.setattr(module, "QUERY_VOCABULARY_PATH", tmp_path / "missing.json")
    with pytest.raises(CollectorConfigError, match="missing or invalid fixed query vocabulary"):
        validate_collector_config(_raw_policy(), env={})


@pytest.mark.parametrize("override", [
    {"base_urls": ["https://api.gdeltproject.org/api/v2/doc/doc"]},
    {"index_url": "https://other.invalid/lastupdate.txt"},
    {"feed_type": "gkg"}, {"cadence_seconds": 900}, {"max_records_per_call": 250},
    {"fetcher": "api"}, {"max_requests_per_run": 5}, {"min_interval_seconds": 0},
])
def test_gdelt_requires_single_official_hourly_raw_feed(override):
    data = _raw_policy()
    data["sources"]["collector-gdelt"].update(override)
    with pytest.raises(CollectorConfigError, match="official hourly export feed"):
        validate_collector_config(data, env={})


@pytest.mark.parametrize('sid', ['collector-tw-twse-index-breadth', 'collector-tw-twse-taiex-history'])
@pytest.mark.parametrize('field,value', [('min_interval_seconds', 1.0), ('max_connections', 2)])
def test_regime_sources_refuse_unsafe_policy_before_fetch(tmp_path, test_hasher, sid, field, value):
    raw = _raw_policy()
    raw['sources'][sid][field] = value
    config = validate_collector_config(raw, env={})
    transport = FixtureTransport()
    runner = CollectorRunner(config, root_dir=tmp_path, hasher=test_hasher, transport=transport)
    with pytest.raises(CollectorConfigError, match='max_connections=1.*min_interval_seconds >= 5.0'):
        runner.run_source(sid, run_id='unsafe')
    assert transport.calls == []


@pytest.mark.parametrize('field,value', [('min_interval_seconds', 1.0), ('max_connections', 2)])
def test_taifex_vix_refuses_unsafe_policy_before_fetch(tmp_path, test_hasher, field, value):
    raw = _raw_policy()
    raw['sources']['collector-tw-taifex-vix'][field] = value
    transport = FixtureTransport()
    runner = CollectorRunner(validate_collector_config(raw, env={}), root_dir=tmp_path, hasher=test_hasher,
                             transport=transport)
    with pytest.raises(CollectorConfigError, match='max_connections=1.*min_interval_seconds >= 5.0'):
        runner.run_source('collector-tw-taifex-vix', run_id='unsafe')
    assert transport.calls == []


def test_news_rss_policy_uses_finance_and_securities_routes_within_source_limits() -> None:
    from collector_stack.pollers import RssHubNewsPoller

    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    news = config.get_source("collector-news-rss")
    routes = news.raw_config["routes"]
    assert "/cna/aall" not in routes
    assert routes == [
        "/cna/aie",
        "/cna/asc",
        "/udn/news/breakingnews/6",
        "/udn/news/breakingnews/11",
    ]
    assert RssHubNewsPoller.VERIFIED_ROUTES == frozenset(routes)
    assert RssHubNewsPoller.VERIFIED_ROUTES.isdisjoint(
        {
            "/cna/aall",
            "/udn/news/breakingnews/2",
            "/ltn/news/business",
            "/chinatimes/realtimenews/260410",
            "/cw/master",
            "/chinatimes/money",
            "/cw/master/8",
        }
    )
    assert len(routes) == 4 <= news.max_requests_per_run == 10
    assert news.cadence == "hourly"
    assert news.cadence_seconds == 3600
    assert news.min_interval_seconds == 1.0
    assert news.fetcher == "http"
    assert news.respect_robots is True
    assert news.robots_decision == "not_applicable_api"
    assert news.terms_ref == "https://github.com/DIYgod/RSSHub (read 2026-11-10)"
    assert news.attribution_required is False
    assert news.logged_in is False
    assert news.enabled is True
    assert news.raw_config["rsshub_image"] == "diygod/rsshub:chromium-bundled-2026-11-01"
    served = news.raw_config["served_categories"]
    assert set(served) == set(routes)
    assert "產經" in served["/cna/aie"]
    assert "證券" in served["/cna/asc"]
    assert "財經" in served["/udn/news/breakingnews/6"]
    assert "股市" in served["/udn/news/breakingnews/11"]
    disabled = news.raw_config["disabled_routes"]
    assert set(disabled) == {
        "/chinatimes/money",
        "/cw/master/8",
        "/ltn/news/business",
        "/chinatimes/realtimenews/260410",
        "/cw/master",
    }
    assert set(disabled).isdisjoint(routes)
    assert "503" in disabled["/chinatimes/money"]
    assert "503" in disabled["/cw/master/8"]
    assert "404" in disabled["/ltn/news/business"]
    assert "404" in disabled["/chinatimes/realtimenews/260410"]
    assert "404" in disabled["/cw/master"]
    dropped = news.raw_config["dropped_routes"]
    assert set(dropped) == {
        "/cna/aall",
        "/udn/news/breakingnews/2",
        "/ltn/news/business",
        "/chinatimes/realtimenews/260410",
        "/cw/master",
    }
    compose_text = (DEFAULT_POLICY_PATH.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert news.raw_config["rsshub_image"] in compose_text


@pytest.mark.parametrize(
    ("mutator", "expected_match"),
    [
        (lambda s: s.pop("routes", None), "requires a non-empty routes list"),
        (lambda s: s.update(routes=None), "requires a non-empty routes list"),
        (lambda s: s.update(routes=[]), "requires a non-empty routes list"),
        (lambda s: s.update(routes=[""]), "requires a non-empty routes list"),
        (lambda s: s.update(routes=["/"]), "requires a non-empty routes list"),
        (lambda s: s.update(routes=["/cna/aie", "/cna/aie"]), "must not contain duplicates"),
        (
            lambda s: s.update(routes=[f"/cna/r{i}" for i in range(11)]),
            "exceeds max_requests_per_run=10",
        ),
        (lambda s: s.update(routes=["/yahoo/finance"]), "DISABLED_BY_BUILD"),
        (lambda s: s.update(routes=["/ptt/Stock"]), "cannot use /ptt route"),
        (
            lambda s: s.update(routes=["/cna/aie", "/chinatimes/money"]),
            "active routes cannot include disabled_routes",
        ),
    ],
)
def test_news_rss_policy_without_routes_or_with_invalid_routes_fails_validation(
    mutator, expected_match: str
) -> None:
    raw = _raw_policy()
    mutator(raw["sources"]["collector-news-rss"])
    with pytest.raises(CollectorConfigError, match=expected_match):
        validate_collector_config(raw, env={})



# ---- COLLECTOR-MARKET-BUNDLE-PACK-20261222-DEV: optional archive settings ----


def _policy_without_archive() -> dict:
    return {key: value for key, value in _raw_policy().items() if not key.startswith("archive_")}


def test_committed_policy_archives_exactly_the_market_and_macro_sources() -> None:
    assert validate_collector_config(_policy_without_archive(), env={}).archive_sources == ()
    config = validate_collector_config(_raw_policy(), env={})
    assert len(config.archive_sources) == 15
    assert set(config.archive_sources) == ARCHIVABLE_SOURCE_IDS
    assert (config.archive_after_days, config.archive_retention_days, config.raw_retention_days) == (30, 730, 90)


@pytest.mark.parametrize(
    ("changes", "expected_match"),
    [
        ({"archive_sources": ["collector-news-rss"]}, "market and macro"),
        ({"archive_sources": ["collector-tw-ptt-stock"]}, "market and macro"),
        ({"archive_sources": ["collector-unknown"]}, "market and macro"),
        ({"archive_sources": "collector-tw-twse-t86"}, "must be a list"),
        ({"archive_sources": None}, "must be a list"),
        ({"archive_sources": ["collector-tw-twse-t86"] * 2}, "duplicates"),
        ({"archive_retention_days": 730}, "applies only to archive_sources"),
        ({"archive_sources": [], "archive_after_days": 30}, "applies only to archive_sources"),
        ({"archive_sources": ["collector-tw-twse-t86"], "archive_retention_days": 731}, "archive_retention_days"),
        ({"archive_sources": ["collector-tw-twse-t86"], "archive_retention_days": 89}, "archive_retention_days"),
        ({"archive_sources": ["collector-tw-twse-t86"], "archive_after_days": 0}, "archive_after_days"),
        ({"archive_sources": ["collector-tw-twse-t86"], "archive_after_days": True}, "archive_after_days"),
        ({"archive_sources": ["collector-tw-twse-t86"], "raw_retention_days": 91}, "between 1 and 90"),
        ({"raw_retention_days": 0}, "between 1 and 90"),
        ({"raw_retention_days": 730}, "between 1 and 90"),
    ],
)
def test_archive_settings_are_validated_and_raw_retention_stays_within_90_days(changes: dict, expected_match: str) -> None:
    raw = _policy_without_archive()
    raw.update(changes)
    with pytest.raises(CollectorConfigError, match=expected_match):
        validate_collector_config(raw, env={})
