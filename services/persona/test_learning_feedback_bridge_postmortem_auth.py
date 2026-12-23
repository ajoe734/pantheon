"""learning_feedback_bridge reads Postmortems with the Postmortems credential and tenant.

EVOLUTION-RESEARCH-OWNER-TOTALS-20261222-DEV-2. The bridge talks to a loopback HTTP
server that serves an empty Evolution list and applies the Postmortems read contract
of PR #9144 (bearer, X-Tenant-Id, and a tenant the bearer claims).
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import threading
from typing import Any, Dict, List, Optional

import pytest

from services.memory.institutional_memory_store import InstitutionalMemoryStore
from services.memory.persona_memory_store import PersonaMemoryStore
from services.persona.learning_feedback_bridge import run_learning_feedback_bridge

TOKEN = "postmortems-reader-credential"
EVOLUTION_TOKEN = "evolution-credential"
ROW = {"postmortem_id": "pm-1", "incident_id": "inc-1", "title": "t", "status": "published",
       "root_cause": "cause", "persona_id": "persona-1", "tenant_id": "tenant-a"}


class Owners:
    def __init__(self) -> None:
        self.anonymous_ok = False
        self.requests: List[Dict[str, Optional[str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                auth, tenant = self.headers.get("Authorization"), self.headers.get("X-Tenant-Id")
                outer.requests.append({"path": self.path, "authorization": auth, "tenant": tenant})
                if self.path.startswith("/api/evolution/"):
                    status, body = 200, {"proposals": []}
                else:
                    if auth is None:
                        status = 200 if outer.anonymous_ok else 401
                    elif auth != f"Bearer {TOKEN}":
                        status = 401
                    elif not tenant:
                        status = 400
                    else:
                        status = 200 if tenant == ROW["tenant_id"] else 403
                    body = [ROW] if status == 200 else {"detail": "refused"}
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def postmortem_reads(self) -> List[Dict[str, Optional[str]]]:
        return [r for r in self.requests if r["path"].startswith("/api/postmortems")]


@pytest.fixture
def owners(monkeypatch: pytest.MonkeyPatch):
    for name in ("POSTMORTEMS_AUTH_TOKEN", "POSTMORTEMS_AUTH_TOKEN_FILE", "POSTMORTEMS_DEFAULT_TENANT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", EVOLUTION_TOKEN)
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-evolution")
    srv = Owners()
    yield srv
    srv.httpd.shutdown()
    srv.httpd.server_close()


def _run(owners: Owners, tmp_path) -> Dict[str, Any]:
    return run_learning_feedback_bridge(
        evolution_api_url=owners.url,
        postmortems_api_url=owners.url,
        persona_store=PersonaMemoryStore(tmp_path / "persona.json"),
        institutional_store=InstitutionalMemoryStore(tmp_path / "institutional.json"),
        skip_openclaw_sync=True,
    )


def test_published_read_sends_postmortems_credential_and_tenant(owners, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", "tenant-a")
    report = _run(owners, tmp_path)

    assert owners.postmortem_reads() == [{
        "path": "/api/postmortems?status=published", "authorization": f"Bearer {TOKEN}", "tenant": "tenant-a"}]
    assert owners.requests[0]["authorization"] == f"Bearer {EVOLUTION_TOKEN}"
    assert owners.requests[0]["tenant"] == "tenant-evolution"
    assert report["errors"] == [] and report["written_postmortems"] == ["pm-1"]


@pytest.mark.parametrize("token", [None, "", "  "])
def test_without_credential_the_read_stays_anonymous(owners, monkeypatch, tmp_path, token) -> None:
    owners.anonymous_ok = True
    monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", "tenant-a")
    if token is not None:
        monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", token)
    report = _run(owners, tmp_path)

    read, = owners.postmortem_reads()
    assert (read["authorization"], read["tenant"]) == (None, None)
    assert report["errors"] == [] and report["processed_postmortems"] == 1


@pytest.mark.parametrize("token,tenant,status", [
    (None, None, 401),
    ("rejected-credential", "tenant-a", 401),
    (TOKEN, "tenant-b", 403),  # tenant the credential does not claim
])
def test_owner_refusal_is_reported_as_an_error(
    owners, monkeypatch, tmp_path, caplog, capsys, token, tenant, status
) -> None:
    caplog.set_level(logging.DEBUG)
    if token is not None:
        monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", token)
        monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", tenant)
    report = _run(owners, tmp_path)

    read, = owners.postmortem_reads()
    assert (read["authorization"], read["tenant"]) == (f"Bearer {token}" if token else None, tenant)
    error, = report["errors"]
    assert error.startswith("Postmortem source unavailable:") and str(status) in error
    assert report["processed_postmortems"] == 0
    if token is not None:
        captured = capsys.readouterr()
        assert token not in json.dumps(report) + caplog.text + captured.out + captured.err


@pytest.mark.parametrize("bad", ["secret-part\r\nX-Evil: 1", "secret-part two", "secret-part\u00e9"])
def test_malformed_credential_is_an_error_and_is_not_echoed(
    owners, monkeypatch, tmp_path, caplog, capsys, bad
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", bad)
    report = _run(owners, tmp_path)

    assert owners.postmortem_reads() == []
    assert report["errors"] == ["Postmortem source unavailable: POSTMORTEMS_AUTH_TOKEN is malformed"]
    captured = capsys.readouterr()
    assert "secret-part" not in caplog.text + captured.out + captured.err
