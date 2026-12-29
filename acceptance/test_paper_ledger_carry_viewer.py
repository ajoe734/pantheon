"""Strict owner reads for the carry probe, independent of the offline ledger audit."""
import json
import runpy
import sys
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

import pytest

from test_paper_ledger_published_positions import strict_owner_reads


@pytest.fixture
def carry(monkeypatch, tmp_path):
    with monkeypatch.context() as scoped:
        scoped.setattr(sys, "path", sys.path.copy())
        probe = runpy.run_path(str(Path(__file__).parent / "probes/paper-ledger-carry-across-bindings"))
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "https://rm.invalid")
    monkeypatch.setenv("PANTHEON_TELEMETRY_URL", "https://tel.invalid")
    monkeypatch.setenv("PANTHEON_PERFORMANCE_STATE_ROOT", str(tmp_path))
    token_file = tmp_path / "operator-token"
    token_file.write_text("file:operator")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_TOKEN_FILE", str(token_file))
    return probe


def test_carry_strict_runtime_manager_and_telemetry(carry, monkeypatch):
    bindings = [{"runtime_id": "rt-a", "binding_id": "rb-a", "deployment_mode": "paper", "status": "paused"}]
    history = {"complete": True, "events": []}
    url = "https://tel.invalid/api/telemetry/paper-accounts/rt-a/history?binding_id=rb-a"
    reads = strict_owner_reads(monkeypatch, "tenant-a", bindings, url, history)
    snapshot = carry["owner_snapshot"]("https://rm.invalid", "https://tel.invalid", ["rt-a"])
    assert reads == ["https://rm.invalid/api/runtime-bindings", url]
    assert snapshot == {"bindings": bindings, "histories": {"rt-a": history}}


def assert_audit_failure(carry, capsys):
    assert carry["main"]([]) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {"status": "failed", "code": "paper_account_ledger_audit_failed"}


@pytest.mark.parametrize("tenant", ["tenant-a", " ", "*", "tenant-a,tenant-b"])
def test_carry_missing_signing_or_invalid_scope_never_reads(carry, monkeypatch, capsys, tenant):
    reads = strict_owner_reads(monkeypatch, tenant, [], None, None)
    if tenant == "tenant-a":
        monkeypatch.delenv("PANTHEON_RUNTIME_JWT_SECRET")
    assert_audit_failure(carry, capsys)
    assert reads == []


@pytest.mark.parametrize("status", [401, 403])
def test_carry_denial_is_redacted_without_retry(carry, monkeypatch, capsys, status):
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-a")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_JWT_SECRET", "test-only-signing-key")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_TOKEN", "legacy:operator")
    reads = []

    def denied(request, timeout):
        reads.append(request.full_url)
        raise HTTPError(request.full_url, status, "private detail " + request.get_header("Authorization"), {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", denied)
    assert_audit_failure(carry, capsys)
    assert reads == ["https://rm.invalid/api/runtime-bindings"]
