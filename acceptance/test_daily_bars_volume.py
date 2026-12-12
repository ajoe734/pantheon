import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

from acceptance.daily_bars_volume import evaluate, main, resolve_base_url


def test_evaluate_passes_when_only_old_days_are_over_the_threshold():
    ok, detail = evaluate({"days_over_threshold": 1, "days": [{"trade_date": "2026-11-20"}], "examined_days": 60, "stored_days": 484},
                          "2026-11-26")
    assert ok and "newer than 2026-11-26: 0" in detail


def test_evaluate_fails_for_a_day_newer_than_the_fix():
    assert evaluate({"days_over_threshold": 1, "days": [{"trade_date": "2026-11-27"}]}, "2026-11-26")[0] is False


def test_main_skips_when_the_service_url_is_unset(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_SOURCE_INGEST_URL", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_API_URL", raising=False)
    assert main() == 77


def test_resolve_base_url_prefers_acceptance_override_over_container_env():
    assert resolve_base_url({
        "ACCEPTANCE_SOURCE_INGEST_URL": "http://override:8097",
        "SOURCE_INGEST_API_URL": "http://source-ingest:8097",
    }) == "http://override:8097"
    assert resolve_base_url({"SOURCE_INGEST_API_URL": "http://source-ingest:8097"}) == "http://source-ingest:8097"
    assert resolve_base_url({}) == ""


def test_main_uses_container_source_ingest_api_url_when_acceptance_url_unset(monkeypatch, capsys):
    payload = {
        "health_records": [],
        "count": 0,
        "daily_bars": {
            "volume": {
                "days_over_threshold": 1,
                "days": [{"trade_date": "2026-11-20", "no_value": 10, "traded_rows": 100}],
                "examined_days": 60,
                "stored_days": 484,
                "unretained_days": 0,
                "completion_failed": False,
            }
        },
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/api/source-ingest/health"
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.delenv("ACCEPTANCE_SOURCE_INGEST_URL", raising=False)
        monkeypatch.setenv("SOURCE_INGEST_API_URL", f"http://127.0.0.1:{server.server_port}")
        assert main() == 0
        out = capsys.readouterr().out
        assert "passed:" in out and "newer than 2026-11-26: 0" in out
    finally:
        server.shutdown()
        server.server_close()
