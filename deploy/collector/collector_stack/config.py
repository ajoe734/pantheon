"""Collector stack configuration and start-up policy enforcement (SD §6.2, §6.3)."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

DEFAULT_POLICY_PATH = Path(__file__).resolve().parent.parent / "fetch-policy.json"
QUERY_VOCABULARY_PATH = DEFAULT_POLICY_PATH.with_name("query_vocabulary.json")
QUERY_SOURCE_IDS = frozenset({"collector-paper-arxiv", "collector-paper-openalex", "collector-gdelt"})
GDELT_INDEX_URL = "https://data.gdeltproject.org/gdeltv2/lastupdate.txt"
GDELT_BASE_URL = "https://data.gdeltproject.org/gdeltv2/"


def load_query_vocabulary() -> dict[str, list[str]]:
    """The committed vocabulary is shared with research; no host override or fallback."""
    try:
        raw = json.loads(QUERY_VOCABULARY_PATH.read_text(encoding="utf-8"))
        terms = raw["terms"]
        if raw["schema_version"] != "collector_query_vocabulary.v1" or not isinstance(terms, dict) or not terms:
            raise ValueError("invalid vocabulary")
        for term, aliases in terms.items():
            if not isinstance(term, str) or not term or any(c in term for c in '\"():*'):
                raise ValueError("invalid query term")
            if not isinstance(aliases, list) or not aliases or not all(isinstance(a, str) and a for a in aliases):
                raise ValueError("invalid demand aliases")
        return terms
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CollectorConfigError("missing or invalid fixed query vocabulary") from exc


def validate_query_terms(source_id: str, terms: Any) -> tuple[str, ...]:
    vocabulary = load_query_vocabulary()
    if (not isinstance(terms, list) or not terms or len(terms) > 12
            or not all(isinstance(t, str) and t in vocabulary for t in terms)
            or len(set(terms)) != len(terms)):
        raise CollectorConfigError(f"source {source_id} query_terms must contain 1..12 unique fixed vocabulary terms")
    return tuple(terms)

ALLOWED_SCHEMA_VERSIONS = frozenset({"collector_fetch_policy.v1"})
ALLOWED_FETCHERS = frozenset({"http", "browser", "api"})
ALLOWED_ROBOTS_DECISIONS = frozenset(
    {"allowed", "exempted_by_operator_2026-11-10", "not_applicable_api"}
)
OPERATOR_ROBOTS_EXEMPT_SOURCES = frozenset(
    {"collector-tw-threads", "collector-tw-instagram-popular"}
)
EXCHANGE_WEBSITE_SOURCE_IDS = frozenset(
    {
        "collector-tw-twse-t86",
        "collector-tw-twse-price-history",
        "collector-tw-tpex-price-history",
        "collector-tw-tpex-institutional-flow",
    }
)
EXCHANGE_SURVIVORSHIP_SOURCE_IDS = frozenset(
    {
        "collector-tw-trading-holidays",
        "collector-tw-trading-suspension",
        "collector-tw-corporate-actions",
    }
)
# Only these market and macro sources may be packed and kept past raw_retention_days (operator decision
# 2026-12-22). The SD §6.4 90-day limit is a personal-data rule, so no social, news, video, paper or
# library source may ever be listed.
ARCHIVABLE_SOURCE_IDS = EXCHANGE_WEBSITE_SOURCE_IDS | EXCHANGE_SURVIVORSHIP_SOURCE_IDS | frozenset(
    {
        "collector-tw-twse-openapi",
        "collector-tw-twse-taiex-history",
        "collector-tw-twse-index-breadth",
        "collector-tw-taifex-vix",
        "collector-tw-macro-cbc",
        "collector-tw-macro-ndc",
        "collector-tw-macro-dgbas",
        "collector-macro-dbnomics",
    }
)
ARCHIVE_AFTER_DAYS = 30
ARCHIVE_RETENTION_DAYS = 730
DISABLED_BY_BUILD_TOKENS = frozenset({"yahoo", "cnyes", "anue"})
DROPPED_SOURCE_IDS = frozenset({"collector-tw-tpex-flows"})

FORBIDDEN_GLOBAL_BOOL_FLAGS = (
    "stealth_fetching",
    "stealth",
    "headless_stealth",
    "cloudflare_turnstile_bypass",
    "cloudflare_bypass",
    "turnstile_bypass",
    "spoof_fingerprint",
    "proxy_rotation",
    "use_proxy",
    "captcha_solving",
    "solve_captcha",
    "logged_in_sessions",
    "logged_in",
    "allow_login",
    "cookie_reuse",
)

FORBIDDEN_NONEMPTY_KEYS = (
    "proxies",
    "proxy_url",
    "residential_proxy",
    "captcha_solver",
    "captcha_api_key",
    "captcha_provider",
    "cookies",
    "session_cookie",
    "auth_cookie",
    "cookie_jar",
    "login_username",
    "login_password",
    "account_credentials",
)

FORBIDDEN_ENV_VARS = (
    "COLLECTOR_STEALTH",
    "COLLECTOR_PROXY_URL",
    "COLLECTOR_PROXIES",
    "COLLECTOR_CAPTCHA_KEY",
    "COLLECTOR_CAPTCHA_SOLVER",
    "COLLECTOR_SESSION_COOKIE",
    "COLLECTOR_LOGIN_USER",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class CollectorConfigError(ValueError):
    """Raised when the collector configuration violates start-up safety policies."""


@dataclass(frozen=True)
class SourceFetchPolicy:
    source_id: str
    section_ref: str
    description: str
    base_urls: tuple[str, ...]
    cadence: str
    cadence_seconds: int
    max_requests_per_run: int
    min_interval_seconds: float
    fetcher: str
    respect_robots: bool
    robots_decision: str
    terms_ref: str
    attribution_required: bool
    attribution: str
    logged_in: bool
    enabled: bool
    max_connections: int = 1
    raw_config: Mapping[str, Any] = field(default_factory=dict)

    @property
    def policy_hash(self) -> str:
        canonical = json.dumps(dict(self.raw_config), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def offering(self, env: Mapping[str, str]) -> dict[str, Any]:
        """Host capability, separate from the outcome of its last fetch.

        Optional timer inventory is supplied by host provisioning; never infer that
        a source is scheduled merely because it ran once. No secret value is returned.
        """
        reasons = []
        if not self.enabled:
            reasons.append(str(self.raw_config.get("disabled_reason") or "disabled_by_fetch_policy"))
        credential = {
            "collector-youtube-finance": "YOUTUBE_DATA_API_KEY",
            "collector-youtube-gemini-notes": "GEMINI_API_KEY",
        }.get(self.source_id)
        if credential:
            available = bool(env.get(credential, "").strip())
            if not available and env.get(f"{credential}_FILE"):
                try:
                    available = bool(Path(env[f"{credential}_FILE"]).read_text().strip())
                except OSError:
                    pass
            if not available:
                reasons.append(f"missing_credential:{credential}")
        # Unset, blank or whitespace-only inventory is not authoritative: keep timer state unknown
        # rather than reading it as an empty inventory that disables every source.
        scheduled = {sid.strip() for sid in (env.get("COLLECTOR_SCHEDULED_SOURCE_IDS") or "").split(",")} - {""}
        timer_enabled = (self.source_id in scheduled) if scheduled else None
        if timer_enabled is False:
            reasons.append("no_timer")
        return {"offered": not reasons, "offered_reason": "; ".join(reasons) or None,
                "policy_enabled": self.enabled, "timer_enabled": timer_enabled}

    def validate_target_url(self, url: str) -> None:
        parsed = urlparse(url)
        lowered = url.lower()
        for token in DISABLED_BY_BUILD_TOKENS:
            if token in lowered:
                raise CollectorConfigError(
                    f"source {self.source_id} target URL {url!r} references DISABLED_BY_BUILD source {token!r}"
                )
        if self.source_id == "collector-library-books":
            if parsed.scheme not in ("file", ""):
                raise CollectorConfigError(
                    f"collector-library-books only permits local operator files, got URL {url!r}"
                )
            return
        if not any(url.startswith(base) for base in self.base_urls):
            raise CollectorConfigError(
                f"source {self.source_id} target URL {url!r} is outside allowed base_urls {self.base_urls}"
            )
        if self.source_id == "collector-tw-instagram-popular":
            path = parsed.path or ""
            allowed_prefixes = tuple(
                self.raw_config.get("allowed_path_prefixes") or ("/explore/tags/", "/popular/")
            )
            forbidden_prefixes = tuple(
                self.raw_config.get("forbidden_path_prefixes")
                or ("/explore/search/", "/accounts/login", "/p/", "/reel/")
            )
            if any(path.startswith(fp) for fp in forbidden_prefixes) or not any(
                path.startswith(ap) for ap in allowed_prefixes
            ):
                raise CollectorConfigError(
                    f"Instagram source only permits logged-out popular tag pages {allowed_prefixes}, got {url!r}"
                )


@dataclass(frozen=True)
class CollectorConfig:
    schema_version: str
    collector_version: str
    purpose: str
    contact_user_agent: str
    browser_user_agent_mode: str
    raw_retention_days: int
    auto_pause_consecutive_blocks: int
    disabled_by_build_sources: tuple[str, ...]
    dropped_sources: tuple[str, ...]
    sources: Mapping[str, SourceFetchPolicy]
    # Optional; empty means packing is off and every source keeps the raw_retention_days rule.
    archive_sources: tuple[str, ...] = ()
    archive_after_days: int = ARCHIVE_AFTER_DAYS
    archive_retention_days: int = ARCHIVE_RETENTION_DAYS

    def get_source(self, source_id: str) -> SourceFetchPolicy:
        _ensure_survivorship_spiders_registered()
        if source_id in DROPPED_SOURCE_IDS or source_id in self.dropped_sources:
            raise CollectorConfigError(
                f"source {source_id!r} was dropped per DEV_PLAN §2 (uses TPEx OpenAPI directly)"
            )
        if source_id not in self.sources:
            raise CollectorConfigError(f"unknown collector source_id: {source_id!r}")
        return self.sources[source_id]


def _check_forbidden_settings(mapping: Mapping[str, Any], *, context: str) -> None:
    for flag in FORBIDDEN_GLOBAL_BOOL_FLAGS:
        if bool(mapping.get(flag, False)):
            raise CollectorConfigError(
                f"start-up refused: forbidden setting {flag}=true in {context} "
                "(stealth fetching, proxy rotation, CAPTCHA solving, and logged-in sessions are prohibited)"
            )
    for key in FORBIDDEN_NONEMPTY_KEYS:
        val = mapping.get(key)
        if val not in (None, False, "", [], (), {}):
            raise CollectorConfigError(
                f"start-up refused: forbidden non-empty setting {key} in {context} "
                "(proxies, CAPTCHA solvers, and session cookies/credentials are prohibited)"
            )
    fetcher = str(mapping.get("fetcher") or "").strip().lower()
    if fetcher in {"stealth", "stealthy", "camoufox", "undetected", "proxy"}:
        raise CollectorConfigError(
            f"start-up refused: forbidden fetcher={fetcher!r} in {context}"
        )


def _check_environment(env: Mapping[str, str] | None = None) -> None:
    environ = os.environ if env is None else env
    for var in FORBIDDEN_ENV_VARS:
        value = str(environ.get(var) or "").strip()
        if value and value.lower() not in {"0", "false", "no", "off"}:
            raise CollectorConfigError(
                f"start-up refused: forbidden environment variable {var} is set"
            )


def _validate_archive_settings(raw: Mapping[str, Any], *, raw_retention_days: int) -> dict[str, Any]:
    """archive_sources / archive_after_days / archive_retention_days: all optional, off without a source list."""
    listed = raw.get("archive_sources", [])
    if not isinstance(listed, list) or not all(isinstance(sid, str) for sid in listed):
        raise CollectorConfigError("archive_sources must be a list of source ids")
    if len(set(listed)) != len(listed):
        raise CollectorConfigError("archive_sources must not contain duplicates")
    refused = sorted(set(listed) - (ARCHIVABLE_SOURCE_IDS & set(raw["sources"])))
    if refused:
        raise CollectorConfigError(
            f"archive_sources may only name configured market and macro sources, refused: {refused}"
        )
    settings: dict[str, Any] = {"archive_sources": tuple(listed)}
    for key, low, high in (
        ("archive_after_days", 1, raw_retention_days),
        ("archive_retention_days", raw_retention_days, ARCHIVE_RETENTION_DAYS),
    ):
        if key not in raw:
            continue
        value = raw[key]
        if not listed:
            raise CollectorConfigError(f"{key} applies only to archive_sources, which is empty")
        if type(value) is not int or not low <= value <= high:
            raise CollectorConfigError(f"{key} must be an integer between {low} and {high}, got {value!r}")
        settings[key] = value
    return settings


def validate_collector_config(
    raw: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
) -> CollectorConfig:
    """Validate collector configuration at start-up; fail closed on any policy violation."""

    if not isinstance(raw, Mapping):
        raise CollectorConfigError("collector configuration must be a JSON object")

    _check_environment(env)
    _check_forbidden_settings(raw, context="global config")

    schema_version = str(raw.get("schema_version") or "").strip()
    if schema_version not in ALLOWED_SCHEMA_VERSIONS:
        raise CollectorConfigError(f"unsupported collector config schema_version: {schema_version!r}")

    collector_version = str(raw.get("collector_version") or "").strip()
    if not collector_version:
        raise CollectorConfigError("collector_version is required")

    purpose = str(raw.get("purpose") or "").strip()
    if purpose != "aggregate market attention and sentiment research":
        raise CollectorConfigError(
            "purpose must equal 'aggregate market attention and sentiment research' per SD §6.4"
        )

    browser_ua_mode = str(raw.get("browser_user_agent_mode") or "").strip()
    if browser_ua_mode != "stock_chromium":
        raise CollectorConfigError(
            f"browser_user_agent_mode must be 'stock_chromium' (no fingerprint spoofing), got {browser_ua_mode!r}"
        )

    contact_ua = str(raw.get("contact_user_agent") or "").strip()
    if not contact_ua or "PantheonCollector" not in contact_ua:
        raise CollectorConfigError("contact_user_agent must identify PantheonCollector with contact address")

    raw_retention_days = int(raw.get("raw_retention_days") or 0)
    if raw_retention_days <= 0 or raw_retention_days > 90:
        raise CollectorConfigError("raw_retention_days must be between 1 and 90 per SD §6.4/§6.6")

    auto_pause_blocks = int(raw.get("auto_pause_consecutive_blocks") or 0)
    if auto_pause_blocks != 2:
        raise CollectorConfigError("auto_pause_consecutive_blocks must be 2 per SD §6.3")

    raw_sources = raw.get("sources")
    if not isinstance(raw_sources, Mapping) or not raw_sources:
        raise CollectorConfigError("sources mapping is required and cannot be empty")

    parsed_sources: dict[str, SourceFetchPolicy] = {}
    for key, entry in raw_sources.items():
        if not isinstance(entry, Mapping):
            raise CollectorConfigError(f"source entry {key!r} must be an object")
        source_id = str(entry.get("source_id") or key).strip()
        if source_id != key:
            raise CollectorConfigError(f"source key {key!r} does not match source_id {source_id!r}")
        if source_id in DROPPED_SOURCE_IDS:
            raise CollectorConfigError(
                f"source {source_id!r} is dropped per DEV_PLAN §2 and must not be configured as an active source"
            )
        if any(tok in source_id.lower() for tok in DISABLED_BY_BUILD_TOKENS):
            raise CollectorConfigError(
                f"source {source_id!r} is DISABLED_BY_BUILD per 2026-09-02 licence decision"
            )

        _check_forbidden_settings(entry, context=f"source {source_id}")
        if source_id in QUERY_SOURCE_IDS:
            validate_query_terms(source_id, entry.get("query_terms"))
        elif "query_terms" in entry:
            raise CollectorConfigError(f"source {source_id} cannot be steered by query_terms")

        if source_id == "collector-gdelt":
            if (entry.get("base_urls") != [GDELT_BASE_URL]
                    or entry.get("index_url") != GDELT_INDEX_URL
                    or entry.get("feed_type") != "export"
                    or entry.get("cadence") != "hourly"
                    or entry.get("cadence_seconds") != 3600
                    or entry.get("fetcher") != "http"
                    or entry.get("max_requests_per_run") != 2
                    or float(entry.get("min_interval_seconds", 0)) < 5
                    or any(k in entry for k in ("max_records_per_call", "default_window", "query", "api_url"))):
                raise CollectorConfigError("collector-gdelt requires the official hourly export feed policy")

        if entry.get("logged_in") is not False:
            raise CollectorConfigError(f"source {source_id} must explicitly set logged_in=false")

        fetcher = str(entry.get("fetcher") or "").strip()
        if fetcher not in ALLOWED_FETCHERS:
            raise CollectorConfigError(
                f"source {source_id} fetcher must be one of {sorted(ALLOWED_FETCHERS)}, got {fetcher!r}"
            )

        respect_robots = entry.get("respect_robots")
        if not isinstance(respect_robots, bool):
            raise CollectorConfigError(f"source {source_id} respect_robots must be a boolean")

        robots_decision = str(entry.get("robots_decision") or "").strip()
        if robots_decision not in ALLOWED_ROBOTS_DECISIONS:
            raise CollectorConfigError(
                f"source {source_id} robots_decision must be one of {sorted(ALLOWED_ROBOTS_DECISIONS)}"
            )
        if not respect_robots:
            if (
                source_id not in OPERATOR_ROBOTS_EXEMPT_SOURCES
                or robots_decision != "exempted_by_operator_2026-11-10"
            ):
                raise CollectorConfigError(
                    f"source {source_id} cannot disable respect_robots without operator exemption"
                )

        base_urls_raw = entry.get("base_urls")
        if not isinstance(base_urls_raw, list) or not base_urls_raw:
            raise CollectorConfigError(f"source {source_id} must declare a non-empty base_urls list")
        base_urls = tuple(str(u).strip() for u in base_urls_raw if str(u).strip())
        for u in base_urls:
            for tok in DISABLED_BY_BUILD_TOKENS:
                if tok in u.lower():
                    raise CollectorConfigError(
                        f"source {source_id} base_url {u!r} references DISABLED_BY_BUILD source {tok!r}"
                    )

        if source_id == "collector-tw-instagram-popular":
            if not entry.get("popular_tags_only", False):
                raise CollectorConfigError(
                    "collector-tw-instagram-popular must set popular_tags_only=true"
                )
            for u in base_urls:
                parsed = urlparse(u)
                if not (
                    parsed.path.startswith("/explore/tags/") or parsed.path.startswith("/popular/")
                ):
                    raise CollectorConfigError(
                        f"collector-tw-instagram-popular base_url {u!r} must be a popular/tag path only"
                    )

        terms_ref = str(entry.get("terms_ref") or "").strip()
        if not terms_ref:
            raise CollectorConfigError(f"source {source_id} terms_ref is required")

        attribution_required = bool(entry.get("attribution_required", False))
        attribution = str(entry.get("attribution") or "").strip()
        if attribution_required and not attribution:
            raise CollectorConfigError(
                f"source {source_id} requires non-empty attribution text when attribution_required=true"
            )

        max_requests = int(entry.get("max_requests_per_run") or 0)
        if max_requests <= 0:
            raise CollectorConfigError(f"source {source_id} max_requests_per_run must be > 0")

        if source_id == "collector-news-rss":
            raw_routes = entry.get("routes")
            if (
                not isinstance(raw_routes, list)
                or not raw_routes
                or not all(isinstance(r, str) and r.strip().strip("/") for r in raw_routes)
            ):
                raise CollectorConfigError(
                    "source collector-news-rss requires a non-empty routes list in fetch-policy.json"
                )
            norm_routes: list[str] = []
            for raw_route in raw_routes:
                norm_route = "/" + raw_route.strip().lstrip("/")
                lowered_route = norm_route.lower()
                for tok in DISABLED_BY_BUILD_TOKENS:
                    if tok in lowered_route:
                        raise CollectorConfigError(
                            f"source collector-news-rss route {raw_route!r} references DISABLED_BY_BUILD source {tok!r}"
                        )
                if "/ptt" in lowered_route:
                    raise CollectorConfigError(
                        "source collector-news-rss cannot use /ptt route; use PttStockSpider instead"
                    )
                norm_routes.append(norm_route)
            if len(set(norm_routes)) != len(norm_routes):
                raise CollectorConfigError(
                    "source collector-news-rss routes must not contain duplicates"
                )
            if len(norm_routes) > max_requests:
                raise CollectorConfigError(
                    f"source collector-news-rss routes count ({len(norm_routes)}) exceeds max_requests_per_run={max_requests}"
                )
            disabled_routes = entry.get("disabled_routes")
            if disabled_routes is not None:
                if not isinstance(disabled_routes, Mapping) or not all(
                    isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                    for k, v in disabled_routes.items()
                ):
                    raise CollectorConfigError(
                        "source collector-news-rss disabled_routes must map route strings to non-empty observed reasons"
                    )
                overlap = set(norm_routes) & {"/" + k.strip().lstrip("/") for k in disabled_routes}
                if overlap:
                    raise CollectorConfigError(
                        f"source collector-news-rss active routes cannot include disabled_routes {sorted(overlap)}"
                    )

        min_interval = float(entry.get("min_interval_seconds", -1.0))
        if min_interval < 0.0:
            raise CollectorConfigError(f"source {source_id} min_interval_seconds must be >= 0")
        if source_id == "collector-paper-arxiv" and min_interval < 3.0:
            raise CollectorConfigError("collector-paper-arxiv min_interval_seconds must be >= 3.0 per arXiv ToU")

        max_connections = int(entry.get("max_connections") or 1)
        if max_connections <= 0:
            raise CollectorConfigError(f"source {source_id} max_connections must be >= 1")
        if source_id in EXCHANGE_WEBSITE_SOURCE_IDS:
            if entry.get("max_connections") != 1 or max_connections != 1:
                raise CollectorConfigError(
                    f"source {source_id} must set max_connections=1 (single connection for exchange websites)"
                )
            if min_interval < 5.0:
                raise CollectorConfigError(
                    f"source {source_id} min_interval_seconds must be >= 5.0 (at most 1 request every 5 seconds)"
                )
            granularity = str(entry.get("backfill_page_granularity") or "per_date_all_stocks").strip()
            if granularity != "per_date_all_stocks":
                raise CollectorConfigError(
                    f"source {source_id} backfill_page_granularity must be 'per_date_all_stocks', got {granularity!r}"
                )
        if source_id in EXCHANGE_SURVIVORSHIP_SOURCE_IDS:
            if entry.get("max_connections") != 1 or max_connections != 1:
                raise CollectorConfigError(
                    f"source {source_id} must set max_connections=1 (single connection for exchange websites)"
                )
            if min_interval < 5.0:
                raise CollectorConfigError(
                    f"source {source_id} min_interval_seconds must be >= 5.0 (at most 1 request every 5 seconds)"
                )

        cadence = str(entry.get("cadence") or "").strip()
        cadence_seconds = int(entry.get("cadence_seconds") or 86400)
        if not cadence or cadence_seconds <= 0:
            raise CollectorConfigError(f"source {source_id} must specify valid cadence and cadence_seconds")

        enabled = entry.get("enabled")
        if not isinstance(enabled, bool):
            raise CollectorConfigError(f"source {source_id} enabled must be a boolean")

        parsed_sources[source_id] = SourceFetchPolicy(
            source_id=source_id,
            section_ref=str(entry.get("section_ref") or ""),
            description=str(entry.get("description") or ""),
            base_urls=base_urls,
            cadence=cadence,
            cadence_seconds=cadence_seconds,
            max_requests_per_run=max_requests,
            min_interval_seconds=min_interval,
            fetcher=fetcher,
            respect_robots=respect_robots,
            robots_decision=robots_decision,
            terms_ref=terms_ref,
            attribution_required=attribution_required,
            attribution=attribution,
            logged_in=False,
            enabled=enabled,
            max_connections=max_connections,
            raw_config=dict(entry),
        )

    return CollectorConfig(
        schema_version=schema_version,
        collector_version=collector_version,
        purpose=purpose,
        contact_user_agent=contact_ua,
        browser_user_agent_mode=browser_ua_mode,
        raw_retention_days=raw_retention_days,
        auto_pause_consecutive_blocks=auto_pause_blocks,
        disabled_by_build_sources=tuple(str(x) for x in (raw.get("disabled_by_build_sources") or ())),
        dropped_sources=tuple(str(x) for x in (raw.get("dropped_sources") or ())),
        sources=parsed_sources,
        **_validate_archive_settings(raw, raw_retention_days=raw_retention_days),
    )


def _ensure_survivorship_spiders_registered() -> None:
    import importlib
    import sys

    for mod_name in ("collector_stack.runner", "deploy.collector.collector_stack.runner"):
        runner_mod = sys.modules.get(mod_name)
        if runner_mod is None:
            continue
        runner_cls = getattr(runner_mod, "CollectorRunner", None)
        if runner_cls is None or getattr(runner_cls, "_survivorship_spiders_registered", False):
            continue
        orig_build = runner_cls._build_collector
        pkg_name = str(getattr(runner_mod, "__package__", "") or "").strip()

        def _make_build(orig: Any, pkg: str) -> Any:
            def _build_collector(self: Any, policy: SourceFetchPolicy) -> Any:
                sid = policy.source_id
                if sid in EXCHANGE_SURVIVORSHIP_SOURCE_IDS:
                    spiders_mod = importlib.import_module(f"{pkg}.spiders") if pkg else None
                    if spiders_mod is None:
                        from . import spiders as spiders_mod  # type: ignore[no-redef]
                    cls = (
                        spiders_mod.TwCorporateActionSpider
                        if sid == spiders_mod.TwCorporateActionSpider.source_id
                        else (
                            spiders_mod.TwTradingHolidayScheduleSpider
                            if sid == spiders_mod.TwTradingHolidayScheduleSpider.source_id
                            else spiders_mod.TwTradingSuspensionSpider
                        )
                    )
                    return cls(policy, transport=self.transport, contact_user_agent=self.config.contact_user_agent)
                return orig(self, policy)

            return _build_collector

        runner_cls._build_collector = _make_build(orig_build, pkg_name)  # type: ignore[method-assign]
        runner_cls._survivorship_spiders_registered = True  # type: ignore[attr-defined]


def load_collector_config(
    path: Path | str = DEFAULT_POLICY_PATH,
    *,
    env: Mapping[str, str] | None = None,
) -> CollectorConfig:
    """Load and validate fetch-policy.json from disk."""

    _ensure_survivorship_spiders_registered()
    policy_path = Path(path)
    raw = json.loads(policy_path.read_text(encoding="utf-8"))
    return validate_collector_config(raw, env=env)
