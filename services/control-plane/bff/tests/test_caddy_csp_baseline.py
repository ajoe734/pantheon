"""Regression tests for strict Caddy Content-Security-Policy baseline across
dev, staging, and production ingress configs.

Task: AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208 (P0-5)
Governing contracts:
- SD_FREEZE_VEGA_LITE.md §1 & §4 (strict CSP without 'unsafe-eval' and without
  'unsafe-inline' scripts so Vega-Lite runs via vega-interpreter AST evaluation)
- SD_FREEZE_PLUGIN_RUNTIME.md §1 (no arbitrary remote script origins)
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
DEV_CADDYFILE = REPO_ROOT / "deploy" / "caddy" / "dev.Caddyfile.tmpl"
STAGING_LIVE_CADDYFILE = REPO_ROOT / "deploy" / "caddy" / "staging.Caddyfile.tmpl"
STAGING_EPHEMERAL_CADDYFILE = REPO_ROOT / "deploy" / "staging" / "Caddyfile.staging.tmpl"
PROD_CADDYFILE = REPO_ROOT / "deploy" / "production" / "Caddyfile"
SYNC_CADDY_SCRIPT = REPO_ROOT / "deploy" / "caddy" / "sync-caddy.sh"

_CSP_LINE_RE = re.compile(r'^\s*Content-Security-Policy\s+"([^"]+)"\s*$', re.MULTILINE)
_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__|\{\$[A-Z0-9_]+\}")

_EXPECTED_FIREBASE_SCRIPT_ORIGINS = (
    "https://apis.google.com",
    "https://www.gstatic.com/recaptcha/",
    "https://www.google.com/recaptcha/",
)
_EXPECTED_GCP_IDENTITY_CONNECT_ORIGINS = (
    "https://identitytoolkit.googleapis.com",
    "https://securetoken.googleapis.com",
    "https://www.googleapis.com",
    "https://apis.google.com",
    "https://*.firebaseapp.com",
    "https://*.web.app",
)
_EXPECTED_GCP_IDENTITY_FRAME_ORIGINS = (
    "https://*.firebaseapp.com",
    "https://*.web.app",
    "https://accounts.google.com",
    "https://www.google.com/recaptcha/",
    "https://recaptcha.google.com/recaptcha/",
)


def _extract_top_level_blocks(caddyfile_text: str) -> Dict[str, str]:
    """Parse top-level Caddyfile site/snippet blocks keyed by their header label."""
    blocks: Dict[str, str] = {}
    lines = caddyfile_text.splitlines()
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if stripped.endswith("{"):
            label = stripped[:-1].strip()
            depth = 0
            buf: List[str] = []
            while i < len(lines):
                line = lines[i]
                buf.append(line)
                in_quotes = False
                for ch in line:
                    if ch == '"':
                        in_quotes = not in_quotes
                    elif not in_quotes:
                        if ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1
                i += 1
                if depth == 0:
                    break
            assert depth == 0, f"unbalanced braces in Caddyfile block {label!r}"
            blocks[label] = "\n".join(buf)
        else:
            i += 1
    return blocks


def _extract_single_csp(block_text: str, context: str) -> str:
    matches = _CSP_LINE_RE.findall(block_text)
    assert len(matches) == 1, f"{context}: expected exactly 1 Content-Security-Policy header, found {len(matches)}"
    return matches[0]


def _parse_csp(policy: str) -> Dict[str, List[str]]:
    directives: Dict[str, List[str]] = {}
    for raw in policy.split(";"):
        part = raw.strip()
        if not part:
            continue
        tokens = part.split()
        directive = tokens[0].lower()
        assert directive not in directives, f"duplicate CSP directive {directive!r} in {policy!r}"
        directives[directive] = tokens[1:]
    return directives


def _assert_structural_caddyfile_syntax(text: str, label: str) -> None:
    """Verify balanced braces and closed double-quoted tokens even when caddy binary is absent."""
    brace_depth = 0
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        in_quotes = False
        for ch in raw_line:
            if ch == "#" and not in_quotes:
                break
            if ch == '"':
                in_quotes = not in_quotes
            elif not in_quotes:
                if ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth -= 1
                    assert brace_depth >= 0, f"{label}:{lineno}: unexpected closing brace"
        assert not in_quotes, f"{label}:{lineno}: unclosed double quote"
    assert brace_depth == 0, f"{label}: unbalanced braces (final depth={brace_depth})"


def _render_dev(bff_host: str = "api.dev.mvl-cap.tw", fe_host: str = "app.dev.mvl-cap.tw") -> str:
    return (
        DEV_CADDYFILE.read_text(encoding="utf-8")
        .replace("__BFF_HOST__", bff_host)
        .replace("__FE_HOST__", fe_host)
        .replace("__FE_ROOT__", "/var/www/pantheon-dev-fe")
    )


def _render_staging_ephemeral(
    bff_host: str = "bff.staging.pantheon.internal",
    fe_host: str = "app.staging.pantheon.internal",
) -> str:
    return (
        STAGING_EPHEMERAL_CADDYFILE.read_text(encoding="utf-8")
        .replace("__STAGING_BFF_HOST__", bff_host)
        .replace("__STAGING_FE_HOST__", fe_host)
        .replace("__STAGING_FE_ROOT__", "/opt/pantheon-staging/fe")
        .replace("__STAGING_CONFIG_DIR__", "/opt/pantheon-staging/config")
        .replace("__STAGING_BFF_UPSTREAM__", "127.0.0.1:28001")
        .replace("__STAGING_FE_HTTP_PORT__", "28080")
    )


def _render_production(bff_host: str = "api.mvl-cap.tw", fe_host: str = "app.mvl-cap.tw") -> str:
    return (
        PROD_CADDYFILE.read_text(encoding="utf-8")
        .replace("{$PROD_BFF_HOST}", bff_host)
        .replace("{$PROD_FE_HOST}", fe_host)
        .replace("{$PROD_ROOT}", "/opt/pantheon-prod")
    )


@pytest.mark.parametrize(
    ("env_name", "rendered", "fe_block_label", "expected_bff_host"),
    [
        ("dev", _render_dev(), "app.dev.mvl-cap.tw", "api.dev.mvl-cap.tw"),
        (
            "staging",
            _render_staging_ephemeral(),
            "(staging_fe_routes)",
            "bff.staging.pantheon.internal",
        ),
        ("production", _render_production(), "app.mvl-cap.tw", "api.mvl-cap.tw"),
    ],
)
def test_fe_spa_csp_enforces_strict_vega_lite_and_vite_bff_contract(
    env_name: str,
    rendered: str,
    fe_block_label: str,
    expected_bff_host: str,
) -> None:
    """SD_FREEZE_VEGA_LITE §1 & §4: real strict CSP without unsafe-eval or inline scripts,
    allowing only Vite self bundles, the environment BFF origin, and GCP Identity Platform."""
    _assert_structural_caddyfile_syntax(rendered, f"{env_name}-rendered")
    assert "unsafe-eval" not in rendered.lower(), f"{env_name} Caddyfile must never allow unsafe-eval"

    blocks = _extract_top_level_blocks(rendered)
    assert fe_block_label in blocks, f"{env_name} missing FE block {fe_block_label!r}"
    fe_block = blocks[fe_block_label]

    csp = _extract_single_csp(fe_block, f"{env_name}:{fe_block_label}")
    assert not _PLACEHOLDER_RE.search(csp), f"{env_name} FE CSP has unresolved placeholder: {csp!r}"

    directives = _parse_csp(csp)

    # Core strict script execution rules (SD_FREEZE_VEGA_LITE §4.2, SD_FREEZE_PLUGIN_RUNTIME §1,
    # and Firebase 12.16.0 signInWithPopup / reCAPTCHA allowlist).
    assert directives.get("default-src") == ["'self'"]
    assert directives.get("script-src") == ["'self'", *_EXPECTED_FIREBASE_SCRIPT_ORIGINS], (
        f"{env_name} script-src must allow only 'self' + explicit Firebase 12.16.0 OAuth/reCAPTCHA origins "
        "(no unsafe-eval, no unsafe-inline, no arbitrary remote scripts)"
    )
    for forbidden in ("'unsafe-eval'", "'unsafe-inline'", "*", "http:", "https:", "data:", "blob:"):
        assert forbidden not in directives["script-src"]

    # Vite + React + ECharts + Vega-Lite canvas styling & asset directives.
    assert directives.get("style-src") == ["'self'", "'unsafe-inline'"]
    assert directives.get("img-src") == ["'self'", "data:", "blob:"]
    assert directives.get("font-src") == ["'self'", "data:"]
    assert directives.get("worker-src") == ["'self'"]

    # BFF API/SSE + GCP Identity Platform connect origins (no wildcards or open schemes).
    expected_connect = [
        "'self'",
        f"https://{expected_bff_host}",
        f"wss://{expected_bff_host}",
        *_EXPECTED_GCP_IDENTITY_CONNECT_ORIGINS,
    ]
    assert directives.get("connect-src") == expected_connect
    for wildcard in ("*", "http:", "https:", "ws:", "wss:"):
        assert wildcard not in directives["connect-src"]

    # Frame, object, base, form, and clickjacking hardening.
    assert directives.get("frame-src") == ["'self'", *_EXPECTED_GCP_IDENTITY_FRAME_ORIGINS]
    assert directives.get("object-src") == ["'none'"]
    assert directives.get("base-uri") == ["'self'"]
    assert directives.get("form-action") == ["'self'"]
    assert directives.get("frame-ancestors") == ["'none'"]

    # Baseline companion security headers remain intact on every FE block.
    for companion in (
        "X-Content-Type-Options nosniff",
        "X-Frame-Options DENY",
        "Referrer-Policy no-referrer",
        'Strict-Transport-Security "max-age=31536000"',
        "-Server",
    ):
        assert companion in fe_block, f"{env_name} FE block missing companion header: {companion}"


@pytest.mark.parametrize(
    ("env_name", "rendered", "bff_block_label"),
    [
        ("dev", _render_dev(), "api.dev.mvl-cap.tw"),
        (
            "staging-live",
            STAGING_LIVE_CADDYFILE.read_text(encoding="utf-8").replace(
                "__BFF_HOST__", "api.staging.mvl-cap.tw"
            ),
            "api.staging.mvl-cap.tw",
        ),
        ("staging-ephemeral", _render_staging_ephemeral(), "bff.staging.pantheon.internal"),
        ("production", _render_production(), "api.mvl-cap.tw"),
    ],
)
def test_bff_api_edge_blocks_ship_lockdown_csp(
    env_name: str,
    rendered: str,
    bff_block_label: str,
) -> None:
    """API-only BFF site blocks must emit default-src 'none'; frame-ancestors 'none'."""
    _assert_structural_caddyfile_syntax(rendered, f"{env_name}-bff")
    blocks = _extract_top_level_blocks(rendered)
    assert bff_block_label in blocks, f"{env_name} missing BFF block {bff_block_label!r}"

    csp = _extract_single_csp(blocks[bff_block_label], f"{env_name}:{bff_block_label}")
    assert "unsafe-eval" not in csp.lower()
    assert "unsafe-inline" not in csp.lower()
    assert _parse_csp(csp) == {
        "default-src": ["'none'"],
        "frame-ancestors": ["'none'"],
    }


def test_dev_staging_production_fe_csp_policies_have_exact_parity() -> None:
    """Dev, staging, and production must ship the same canonical FE CSP policy
    differing only in the environment-specific BFF host origin."""
    normalized: Dict[str, str] = {}
    for env_name, rendered, block_label, bff_host in (
        ("dev", _render_dev(), "app.dev.mvl-cap.tw", "api.dev.mvl-cap.tw"),
        (
            "staging",
            _render_staging_ephemeral(),
            "(staging_fe_routes)",
            "bff.staging.pantheon.internal",
        ),
        ("production", _render_production(), "app.mvl-cap.tw", "api.mvl-cap.tw"),
    ):
        blocks = _extract_top_level_blocks(rendered)
        csp = _extract_single_csp(blocks[block_label], env_name)
        normalized[env_name] = csp.replace(bff_host, "<BFF_HOST>")

    assert normalized["dev"] == normalized["staging"] == normalized["production"]


def test_staging_fe_sites_import_shared_csp_snippet() -> None:
    """Both the HTTPS staging FE site and loopback gate-collector HTTP site
    must import (staging_fe_routes) so CSP is enforced identically."""
    blocks = _extract_top_level_blocks(_render_staging_ephemeral())
    assert "import staging_fe_routes" in blocks["app.staging.pantheon.internal"]
    assert "import staging_fe_routes" in blocks["http://127.0.0.1:28080"]


def test_dev_template_no_longer_omits_csp_and_sync_script_checks_csp() -> None:
    dev_raw = DEV_CADDYFILE.read_text(encoding="utf-8")
    assert "CSP is intentionally omitted" not in dev_raw
    assert "https://__BFF_HOST__" in dev_raw

    sync_raw = SYNC_CADDY_SCRIPT.read_text(encoding="utf-8")
    assert "content-security-policy:" in sync_raw
    assert "unsafe-eval" in sync_raw
    assert "script-src 'self'" in sync_raw
