"""Regression: the Caddy edge templates must declare baseline security headers
including strict Content-Security-Policy (no unsafe-eval) and stay syntactically valid.

Verification campaign 2026-06-14, round 25, finding F15. The dev FE (a
browser-facing SPA) and both edges previously emitted no security headers and
leaked the upstream Server banner.
Updated by AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208 (SD_FREEZE_VEGA_LITE §1 & §4)
to require strict CSP without unsafe-eval across dev, staging, and production.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CADDY_DIR = Path(__file__).resolve().parent
DEPLOY_DIR = CADDY_DIR.parent
DEV = CADDY_DIR / "dev.Caddyfile.tmpl"
STAGING = CADDY_DIR / "staging.Caddyfile.tmpl"
STAGING_EPHEMERAL = DEPLOY_DIR / "staging" / "Caddyfile.staging.tmpl"
PRODUCTION = DEPLOY_DIR / "production" / "Caddyfile"
SYNC_SCRIPT = CADDY_DIR / "sync-caddy.sh"

_CSP_RE = re.compile(r'^\s*Content-Security-Policy\s+"([^"]+)"\s*$', re.MULTILINE)


def _extract_csp_values(text: str) -> list[str]:
    return _CSP_RE.findall(text)


def _parse_csp_directives(csp: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for raw_part in csp.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        tokens = part.split()
        name = tokens[0].lower()
        assert name not in directives, f"duplicate CSP directive: {name}"
        directives[name] = tokens[1:]
    return directives


def test_dev_fe_site_has_security_headers():
    text = DEV.read_text(encoding="utf-8")
    # The FE site block must carry the browser-facing headers.
    for needle in (
        "X-Content-Type-Options nosniff",
        "X-Frame-Options DENY",
        "Referrer-Policy no-referrer",
        "Strict-Transport-Security",
        "Content-Security-Policy",
        "-Server",
    ):
        assert needle in text, f"dev FE template missing: {needle}"
    assert "CSP is intentionally omitted" not in text


def test_dev_bff_site_has_hsts_csp_and_no_server_banner():
    text = DEV.read_text(encoding="utf-8")
    # Split on the FE-site comment marker (not the placeholder, which also
    # appears in the header comment block).
    bff_block = text.split("# Static execute-plans")[0]
    assert "Strict-Transport-Security" in bff_block
    assert "Content-Security-Policy" in bff_block
    assert "-Server" in bff_block


def test_staging_bff_has_hsts_and_csp():
    text = STAGING.read_text(encoding="utf-8")
    assert "Strict-Transport-Security" in text
    assert "Content-Security-Policy" in text
    assert "-Server" in text


_EXPECTED_FE_SCRIPT_ORIGINS = [
    "'self'",
    "https://apis.google.com",
    "https://www.gstatic.com/recaptcha/",
    "https://www.google.com/recaptcha/",
]


@pytest.mark.parametrize(
    ("path", "expected_csp_count"),
    [
        (DEV, 2),
        (STAGING, 1),
        (STAGING_EPHEMERAL, 2),
        (PRODUCTION, 2),
    ],
)
def test_all_caddyfiles_declare_strict_csp_without_unsafe_eval(path: Path, expected_csp_count: int):
    text = path.read_text(encoding="utf-8")
    assert "unsafe-eval" not in text.lower(), f"{path} must not allow unsafe-eval"
    csp_values = _extract_csp_values(text)
    assert len(csp_values) == expected_csp_count, (
        f"{path} expected {expected_csp_count} Content-Security-Policy headers, found {len(csp_values)}"
    )
    for csp in csp_values:
        directives = _parse_csp_directives(csp)
        assert "default-src" in directives
        assert directives.get("frame-ancestors") == ["'none'"]
        if "script-src" in directives:
            assert directives["script-src"] == _EXPECTED_FE_SCRIPT_ORIGINS, (
                f"{path} script-src must stay locked to self + verified Firebase 12.16.0 OAuth/reCAPTCHA origins, "
                f"got {directives['script-src']}"
            )
            assert "'unsafe-eval'" not in directives["script-src"]
            assert "'unsafe-inline'" not in directives["script-src"]
            assert directives.get("object-src") == ["'none'"]


def test_sync_caddy_verifies_frontend_csp_header():
    script = SYNC_SCRIPT.read_text(encoding="utf-8")
    assert "content-security-policy:" in script
    assert "unsafe-eval" in script
    assert "script-src 'self'" in script


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy binary not available")
@pytest.mark.parametrize("template", [DEV, STAGING])
def test_template_validates(tmp_path, template):
    rendered = (
        template.read_text(encoding="utf-8")
        .replace("__BFF_HOST__", "bff.example.sslip.io")
        .replace("__FE_HOST__", "fe.example.sslip.io")
        .replace("__FE_ROOT__", str(tmp_path))
    )
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(rendered, encoding="utf-8")
    out = subprocess.run(
        ["caddy", "validate", "--config", str(cfg), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
    )
    assert "Valid configuration" in (out.stdout + out.stderr), out.stdout + out.stderr


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy binary not available")
def test_staging_ephemeral_and_production_caddyfiles_validate(tmp_path):
    staging_rendered = (
        STAGING_EPHEMERAL.read_text(encoding="utf-8")
        .replace("__STAGING_BFF_HOST__", "bff.staging.pantheon.internal")
        .replace("__STAGING_FE_HOST__", "app.staging.pantheon.internal")
        .replace("__STAGING_FE_ROOT__", str(tmp_path / "fe"))
        .replace("__STAGING_CONFIG_DIR__", str(tmp_path / "config"))
        .replace("__STAGING_BFF_UPSTREAM__", "127.0.0.1:28001")
        .replace("__STAGING_FE_HTTP_PORT__", "28080")
    )
    staging_cfg = tmp_path / "Caddyfile.staging"
    staging_cfg.write_text(staging_rendered, encoding="utf-8")
    out = subprocess.run(
        ["caddy", "validate", "--config", str(staging_cfg), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
    )
    assert "Valid configuration" in (out.stdout + out.stderr), out.stdout + out.stderr

    prod_root = tmp_path / "prod"
    (prod_root / "proxy").mkdir(parents=True)
    (prod_root / "proxy" / "bff_upstream.caddy").write_text(
        "reverse_proxy 127.0.0.1:8001\n", encoding="utf-8"
    )
    env = {
        **os.environ,
        "PROD_BFF_HOST": "api.mvl-cap.tw",
        "PROD_FE_HOST": "app.mvl-cap.tw",
        "PROD_ROOT": str(prod_root),
    }
    prod_out = subprocess.run(
        ["caddy", "validate", "--config", str(PRODUCTION), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert "Valid configuration" in (prod_out.stdout + prod_out.stderr), prod_out.stdout + prod_out.stderr


def test_bff_sites_have_body_size_limit():
    for tmpl in (DEV, STAGING, STAGING_EPHEMERAL, PRODUCTION):
        text = tmpl.read_text(encoding="utf-8")
        assert "request_body" in text and "max_size" in text, f"{tmpl.name} missing request_body max_size"
