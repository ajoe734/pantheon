"""Offline viewer and Management HTTP fixtures. No access to a deployed pair."""
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scripts import probe_management_cross_page_invariants as probe
from scripts.dev_acceptance_stage import mint_viewer_token

TOKEN = "fake.private.bearer"
ENV = {"ACCEPTANCE_VIEWER_CLIENT_ID": "fixture-viewer", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "fixture-secret"}
PRIVATE = "sensitive-response-0123"


def sample():
    def page(total):
        return {"total": total, "next_page_token": None}

    ids = ("one", "two")
    return {
        "cockpit": {"data": {
            "today": {"items": [{"persona_id": p} for p in ids], "summary": {"persona_count": 2}},
            "portfolio_book_summary": {"total_pnl": 100, "currency": "TWD"},
            "runtime_health": {"groups": [{"group_id": "incident", "status": "degraded",
                                           "details": {"open_incidents": 1}}]}}},
        "fleet": {"page_info": page(2), "data": {
            "items": [{"persona_id": p, "persona_purpose": "trading", "data_scope": "regular",
                       "archived": False, "state": "paper_owner"} for p in ids],
            "summary": {"total_personas": 2, "by_lifecycle_state": {"paper_owner": 2},
                        "population": {"authorized_total": 4, "archived_total": 1, "active_total": 3,
                                       "by_purpose": {"trading": 3, "advisory_assistant": 1}}}}},
        "pulse": {"data": {
            "summary": {"operator_scope": {"status": "verified", "persona_count": 2, "runtime_count": 2},
                        "runtime_count": 2, "pnl_currency": "TWD", "total_pnl": 100.01},
            "runtime_rows": [{"persona_id": p, "runtime_id": "runtime-" + p, "pnl_currency": "TWD",
                              "telemetry_summary": {"metrics": {"pnl": amount}}}
                             for p, amount in zip(ids, [102.05, -2.04])]}},
        "ranking": {"page_info": page(2), "data": {
            "summary": {"persona_count": 2, "evidence_ref_count": 1},
            "evidence_refs": [{"ref_id": "public"}],
            "items": [{"persona_id": p, "evidence_refs": [{"ref_id": "telemetry:" + p}]} for p in ids]}},
        # Explicit exposure currency is the pending upstream contract.
        "exposure": {"data": {"summary": {"total_pnl": 100.05, "currency": "TWD"}}},
        "strategies": {"page_info": page(2), "items": [{"state": "draft"}, {"state": "approved"}],
                       "meta": {"visible_state_counts": {"draft": 1, "approved": 1, "retired": 7}}},
        "personas": {"page_info": {**page(4), "canonical_total": 4, "filtered_total": 4},
                     "items": [{"id": p, "state": "paper_owner", "personaPurpose": "trading"} for p in ids] +
                     [{"id": "old", "state": "retired", "personaPurpose": "trading"},
                      {"id": "helper", "state": "consultable", "personaPurpose": "advisory_assistant"}]},
        "incidents": {"page_info": page(1), "items": [{"incident_id": "i1", "status": "investigating"}],
                      "meta": {"surfaces": {"incidents": {"status": "ok"}}}},
        "risk": {"page_info": page(2), "meta": {"surfaces": {"risk_radar": {"status": "ok"}}},
                 "data": {"items": [{"risk_state": "normal"}, {"risk_state": "watch"}],
                          "summary": {"by_risk_state": {"normal": 1, "watch": 1},
                                      "indicator_count": 2, "returned_indicator_count": 2,
                                      "ok_count": 1, "watch_count": 1, "unknown_count": 0, "critical_count": 0}}},
    }


@contextlib.contextmanager
def serve(pages, *, delays=None, errors=None):
    paths = {path: name for name, path in probe.PATHS.items()}
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, name, value):
            calls.append((self.command, self.path))
            time.sleep((delays or {}).get(name, 0))
            code, value = (errors or {}).get(name, (200, value))
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            try:
                self.wfile.write(value if isinstance(value, bytes) else json.dumps(value).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/bff/auth/dev-login" or body != {
                "client_id": ENV["ACCEPTANCE_VIEWER_CLIENT_ID"], "client_secret": ENV["ACCEPTANCE_VIEWER_CLIENT_SECRET"],
                "grant_type": "client_credentials",
            }:
                self.send_error(403)
                return
            self.reply("login", {"access_token": TOKEN})

        def do_GET(self):
            if self.path == "/deployment.json":
                return self.reply("manifest", {"deploymentState": "accepted", "frontendSha": "b"*40, "bffCommit": "a"*40})
            if self.path == "/bff/version":
                return self.reply("version", {"source_commit_sha": "a"*40})
            if self.headers.get("Authorization") != "Bearer " + TOKEN:
                self.send_error(401)
                return
            key = paths.get(self.path, "unexpected")
            self.reply(key, pages.get(key))

    class Server(ThreadingHTTPServer):
        request_queue_size = 32

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()
