"""Rendered Caddy CSP header verification for AGORA-VIZ-R2-WP6-SERVANT-COPY-AND-CSP-20261208.

Verifies that deploy/caddy/dev.Caddyfile.tmpl (and parity staging/production templates)
renders a strict Content-Security-Policy header that:
1. Supports Firebase 12.16.0 (@firebase/auth) OAuth signInWithPopup + GCP Identity Platform
   flows (gapi.js / gapi.iframes on apis.google.com, /__/auth/iframe on firebaseapp.com/web.app,
   Google OAuth accounts.google.com, token/identity APIs, and path-scoped reCAPTCHA scripts/frames).
2. Preserves strict Vega-Lite AST interpreter execution (vega-interpreter) without ever adding
   'unsafe-eval' or 'unsafe-inline' in script-src.
3. Preserves bundled PluginHost & D1-reviewed plugin same-origin execution ('self' only for app
   modules and workers; zero blob:/data: script or worker loaders; zero wildcard origins).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEV_CADDYFILE = REPO_ROOT / "deploy" / "caddy" / "dev.Caddyfile.tmpl"
STAGING_CADDYFILE = REPO_ROOT / "deploy" / "staging" / "Caddyfile.staging.tmpl"
PROD_CADDYFILE = REPO_ROOT / "deploy" / "production" / "Caddyfile"
SYNC_CADDY_SCRIPT = REPO_ROOT / "deploy" / "caddy" / "sync-caddy.sh"

_CSP_RE = re.compile(r'^\s*Content-Security-Policy\s+"([^"]+)"\s*$', re.MULTILINE)
_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__|\{\$[A-Z0-9_]+\}")

EXPECTED_FE_SCRIPT_SRC = [
    "'self'",
    "https://apis.google.com",
    "https://www.gstatic.com/recaptcha/",
    "https://www.google.com/recaptcha/",
]
EXPECTED_FE_STYLE_SRC = ["'self'", "'unsafe-inline'"]
EXPECTED_FE_IMG_SRC = ["'self'", "data:", "blob:"]
EXPECTED_FE_FONT_SRC = ["'self'", "data:"]
EXPECTED_FE_CONNECT_STATIC = [
    "https://identitytoolkit.googleapis.com",
    "https://securetoken.googleapis.com",
    "https://www.googleapis.com",
    "https://apis.google.com",
    "https://*.firebaseapp.com",
    "https://*.web.app",
]
EXPECTED_FE_FRAME_SRC = [
    "'self'",
    "https://*.firebaseapp.com",
    "https://*.web.app",
    "https://accounts.google.com",
    "https://www.google.com/recaptcha/",
    "https://recaptcha.google.com/recaptcha/",
]


def _render_dev(
    bff_host: str = "api.dev.mvl-cap.tw",
    fe_host: str = "app.dev.mvl-cap.tw",
    fe_root: str = "/var/www/pantheon-dev-fe",
) -> str:
    return (
        DEV_CADDYFILE.read_text(encoding="utf-8")
        .replace("__BFF_HOST__", bff_host)
        .replace("__FE_HOST__", fe_host)
        .replace("__FE_ROOT__", fe_root)
    )


def _split_dev_site_blocks(rendered: str) -> tuple[str, str]:
    parts = rendered.split("# Static execute-plans", 1)
    assert len(parts) == 2, "dev.Caddyfile.tmpl must define separate BFF and FE site blocks"
    return parts[0], parts[1]


def _parse_csp(header_value: str) -> Dict[str, List[str]]:
    directives: Dict[str, List[str]] = {}
    for raw in header_value.split(";"):
        part = raw.strip()
        if not part:
            continue
        tokens = part.split()
        name = tokens[0].lower()
        assert name not in directives, f"duplicate CSP directive {name!r}"
        directives[name] = tokens[1:]
    return directives


def test_rendered_dev_fe_csp_supports_firebase_12_16_oauth_vega_ast_and_bundled_plugin_host() -> None:
    bff_host = "api.dev.mvl-cap.tw"
    rendered = _render_dev(bff_host=bff_host)
    assert "unsafe-eval" not in rendered.lower()
    assert not _PLACEHOLDER_RE.search(rendered)

    bff_block, fe_block = _split_dev_site_blocks(rendered)
    fe_csps = _CSP_RE.findall(fe_block)
    assert len(fe_csps) == 1
    directives = _parse_csp(fe_csps[0])

    # Vega-Lite AST interpreter + bundled PluginHost strict script/worker invariants
    assert directives["default-src"] == ["'self'"]
    assert directives["script-src"] == EXPECTED_FE_SCRIPT_SRC
    for forbidden in ("'unsafe-eval'", "'unsafe-inline'", "*", "http:", "https:", "data:", "blob:"):
        assert forbidden not in directives["script-src"]
    assert directives["worker-src"] == ["'self'"]
    assert "blob:" not in directives["worker-src"]
    assert directives["object-src"] == ["'none'"]
    assert directives["base-uri"] == ["'self'"]
    assert directives["form-action"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]

    # Firebase 12.16.0 OAuth popup (gapi + /__/auth/iframe + Google OAuth + token APIs)
    assert "https://apis.google.com" in directives["script-src"]
    assert directives["connect-src"] == [
        "'self'",
        f"https://{bff_host}",
        f"wss://{bff_host}",
        *EXPECTED_FE_CONNECT_STATIC,
    ]
    assert directives["frame-src"] == EXPECTED_FE_FRAME_SRC

    # UI styling, canvas export, and local bundled font directives
    assert directives["style-src"] == EXPECTED_FE_STYLE_SRC
    assert directives["img-src"] == EXPECTED_FE_IMG_SRC
    assert directives["font-src"] == EXPECTED_FE_FONT_SRC

    # Companion security headers remain present on the rendered FE block
    for required_header in (
        "X-Content-Type-Options nosniff",
        "X-Frame-Options DENY",
        "Referrer-Policy no-referrer",
        'Strict-Transport-Security "max-age=31536000"',
        "-Server",
    ):
        assert required_header in fe_block

    # API-only BFF block remains completely locked down
    bff_csps = _CSP_RE.findall(bff_block)
    assert len(bff_csps) == 1
    assert _parse_csp(bff_csps[0]) == {
        "default-src": ["'none'"],
        "frame-ancestors": ["'none'"],
    }


def test_rendered_dev_fe_csp_passes_sync_caddy_header_guard_contract() -> None:
    rendered = _render_dev()
    _, fe_block = _split_dev_site_blocks(rendered)
    fe_csp = _CSP_RE.findall(fe_block)[0]
    # Mirrors deploy/caddy/sync-caddy.sh post-reload verification check.
    assert fe_csp
    assert "unsafe-eval" not in fe_csp
    assert "script-src 'self'" in fe_csp

    sync_text = SYNC_CADDY_SCRIPT.read_text(encoding="utf-8")
    assert "content-security-policy:" in sync_text
    assert "unsafe-eval" in sync_text
    assert "script-src 'self'" in sync_text


def test_dev_staging_and_production_caddy_templates_share_exact_fe_csp_policy() -> None:
    dev_csp = _CSP_RE.findall(_split_dev_site_blocks(_render_dev("bff.example.test"))[1])[0]
    staging_rendered = STAGING_CADDYFILE.read_text(encoding="utf-8").replace(
        "__STAGING_BFF_HOST__", "bff.example.test"
    )
    staging_csp = _CSP_RE.findall(staging_rendered)[1]
    prod_rendered = PROD_CADDYFILE.read_text(encoding="utf-8").replace(
        "{$PROD_BFF_HOST}", "bff.example.test"
    )
    prod_csp = _CSP_RE.findall(prod_rendered)[1]

    assert dev_csp == staging_csp == prod_csp


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy binary not available")
def test_rendered_dev_caddyfile_passes_caddy_validate(tmp_path: Path) -> None:
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(_render_dev(fe_root=str(tmp_path)), encoding="utf-8")
    out = subprocess.run(
        ["caddy", "validate", "--config", str(cfg), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "Valid configuration" in (out.stdout + out.stderr)
