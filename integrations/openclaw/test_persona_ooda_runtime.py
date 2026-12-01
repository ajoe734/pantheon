"""Unit tests for real persona OODA turn execution (injectable HTTP)."""
from __future__ import annotations

import json
import pytest
from typing import Dict

import persona_ooda_runtime as rt


PERSONA = {"id": "persona-crypto", "name": "Crypto Persona"}
CTX = {"persona_id": "persona-crypto", "total_trades": 5992, "alerts": 19}


def test_prompt_includes_state_and_ooda_structure():
    p = rt.build_ooda_prompt(PERSONA, CTX)
    assert "Crypto Persona" in p
    assert "Observe" in p and "Orient" in p and "Decide" in p
    assert "5992" in p  # live state injected
    assert "在，老闆" in p  # explicitly forbids the filler reply


def test_run_turn_posts_to_persona_agent_and_parses_decision():
    captured: Dict[str, object] = {}

    def fake_post(url, body, headers, timeout):
        captured["url"] = url
        captured["body"] = json.loads(body.decode("utf-8"))
        captured["auth"] = headers.get("Authorization")
        return json.dumps({
            "status": "completed",
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "Observe：趨勢轉強。Decide：BTC 加碼，停損 -3%。"}
            ]}],
        }).encode("utf-8")

    turn = rt.run_persona_ooda_turn(
        "persona-crypto", rt.build_ooda_prompt(PERSONA, CTX),
        gateway_url="ws://openclaw-gateway:18789", token="tok", post=fake_post,
    )
    assert turn.status == "completed"
    assert "BTC" in turn.decision and "Decide" in turn.decision
    assert turn.model == "openclaw/persona-crypto"
    # ws -> http base, routed to the persona's own agent
    assert captured["url"] == "http://openclaw-gateway:18789/v1/responses"
    assert captured["body"]["model"] == "openclaw/persona-crypto"
    assert captured["auth"] == "Bearer tok"


def test_empty_decision_is_error_not_silent_success():
    def fake_post(url, body, headers, timeout):
        return json.dumps({"output": [{"type": "message", "content": [{"type": "output_text", "text": ""}]}]}).encode()

    turn = rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=fake_post)
    assert turn.status == "error" and turn.error == "empty decision text"


def test_transport_failure_is_captured():
    def fake_post(url, body, headers, timeout):
        raise OSError("connection refused")

    turn = rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=fake_post)
    assert turn.status == "error" and "connection refused" in (turn.error or "")


def test_daily_whole_turn_budget_allows_slow_completion_and_discards_late_reply(monkeypatch):
    from types import SimpleNamespace
    clock = [0.0]
    seen = []
    monkeypatch.setattr(rt, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def post(url, body, headers, timeout):
        seen.append(timeout)
        clock[0] += 165
        return json.dumps({"id": "resp-1", "status": "completed", "output": [
            {"content": [{"type": "output_text", "text": "Two proposals submitted"}]}]}).encode()

    turn = rt.run_persona_ooda_turn("p", "prompt", post=post, timeout_seconds=180, whole_turn_timeout=True)
    assert turn.status == "completed" and turn.elapsed_ms == 165000 and turn.response_id == "resp-1"
    late = rt.run_persona_ooda_turn("p", "prompt", post=post, timeout_seconds=160, whole_turn_timeout=True)
    assert late.status == "error" and late.failure_reason == "turn_timeout" and not late.decision
    rt.run_persona_ooda_turn("p", "prompt", post=post)
    assert seen == [180, 160, 120.0]  # other callers retain their existing socket timeout behavior


@pytest.mark.parametrize("payload,reason", [
    ({"status": "aborted"}, "turn_aborted"),
    ({"status": "cancelled"}, "turn_aborted"),
    ({"status": "failed", "error": {"message": "Bearer PRIVATE"}}, "turn_failed"),
    ({"status": "incomplete"}, "turn_incomplete"),
    ({"status": "in_progress"}, "turn_incomplete"),
    ({}, "turn_incomplete"),
    ({"status": "completed", "incomplete_details": {"reason": "max_output_tokens"}}, "turn_incomplete"),
    ({"status": "completed", "model": "openclaw/another-persona"}, "turn_identity_mismatch"),
    ([], "turn_response_invalid"),
])
def test_daily_terminal_status_must_be_success_even_with_partial_text(payload, reason):
    if isinstance(payload, dict):
        payload["output"] = [{"content": [{"type": "output_text", "text": "PRIVATE partial proposal"}]}]
    turn = rt.run_persona_ooda_turn("p", "prompt", whole_turn_timeout=True,
                                   post=lambda *args: json.dumps(payload).encode())
    assert turn.status == "error" and turn.failure_reason == reason and not turn.decision
    assert "PRIVATE" not in json.dumps(turn.to_dict())


@pytest.mark.parametrize("error,reason", [
    (TimeoutError("SECRET token in URL"), "turn_timeout"),
    (__import__("urllib.error").error.URLError(TimeoutError("SECRET")), "turn_timeout"),
    (OSError("SECRET bearer"), "turn_transport_unavailable"),
])
def test_daily_failure_classification_redacts_exception_text(error, reason):
    def post(*args):
        raise error
    turn = rt.run_persona_ooda_turn("p", "prompt", whole_turn_timeout=True, post=post)
    assert turn.failure_reason == turn.error == reason
    assert "SECRET" not in json.dumps(turn.to_dict())


@pytest.mark.parametrize("secure", [False, True])
@pytest.mark.parametrize("phase", ["headers", "body", "error_body"])
def test_whole_turn_deadline_closes_actual_slow_drip_http(phase, secure, tmp_path, monkeypatch):
    import threading
    import ssl
    import subprocess
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    disconnected = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            try:
                if phase == "headers":
                    self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                else:
                    self.send_response(504 if phase == "error_body" else 200)
                    self.send_header("Content-Length", "100000")
                    self.end_headers()
                for _ in range(200):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    if disconnected.wait(0.01):
                        break
            except OSError:
                disconnected.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if secure:
        cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True, timeout=15)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(cert, key)
        server.socket = server_context.wrap_socket(server.socket, server_side=True)
        trusted = ssl.create_default_context(cafile=str(cert))
        from integrations.openclaw import deadline_transport
        monkeypatch.setattr(deadline_transport.ssl, "_create_default_https_context", lambda *args, **kwargs: trusted)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        turn = rt.run_persona_ooda_turn("p", "prompt", timeout_seconds=0.1, whole_turn_timeout=True,
                                       gateway_url=f"{'https' if secure else 'http'}://127.0.0.1:{server.server_port}")
        assert turn.status == "error" and turn.failure_reason == "turn_timeout"
        assert disconnected.wait(3), "deadline must close the request, aborting gateway work"
    finally:
        disconnected.set()
        server.shutdown()
        worker.join(5)
        server.server_close()
        assert not worker.is_alive()


def test_brokered_prompt_names_the_tools_and_has_no_json_reply_contract():
    p = rt.build_brokered_cycle_prompt({"persona_id": "persona-crypto", "mandate": "m"}, {"pool": {}})
    for tool in ("persona_memory_recall", "persona_mental_model_read", "persona_proposal_submit"):
        assert tool in p
    assert "Return only JSON" not in p and "ignored" in p


def test_brokered_prompt_requires_own_bank_recall_before_first_proposal_and_keeps_facts_and_mental_model_optional():
    p = rt.build_brokered_cycle_prompt({"persona_id": "persona-crypto", "mandate": "m"}, {"pool": {}})
    tools_line = next(line for line in p.splitlines() if line.startswith("Tools:"))
    required_clause, optional_clause = tools_line.split(";", 1)
    assert "before your first persona_proposal_submit" in required_clause
    assert "must call persona_memory_recall on your own bank" in required_clause
    assert 'bank "own"' in required_clause and "at least once" in required_clause
    assert 'bank "facts"' in optional_clause
    assert "persona_mental_model_read" in optional_clause
    assert "optionally as often as you judge useful" in optional_clause


def test_session_user_is_sent_as_the_openresponses_user():
    seen = {}

    def fake_post(url, body, headers, timeout):
        seen.update(json.loads(body))
        return json.dumps({"output": [{"content": [{"type": "output_text", "text": "done"}]}]}).encode()

    rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=fake_post, session_user="daily-cycle-1")
    assert seen["user"] == "daily-cycle-1"
    seen.clear()
    rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=fake_post)
    assert "user" not in seen


def test_broker_client_registers_and_reads_the_run_record_with_the_service_token():
    calls = []

    def post(url, body, headers, timeout):
        calls.append((url, json.loads(body), headers["X-Pantheon-Service-Token"]))
        return json.dumps({"status": "ok", "run": {"run_ref": "ptr-1"}}).encode()

    client = rt.AdapterToolBrokerClient("http://adapter:1/", "svc", post=post)
    assert client.register_run("persona-crypto", "daily_cycle", "u-1") == {"run_ref": "ptr-1"}
    assert calls == [("http://adapter:1/api/openclaw-adapter/agents/persona-tools/runs",
                      {"persona_id": "persona-crypto", "purpose": "daily_cycle", "session_user": "u-1"}, "svc")]
    with __import__("pytest").raises(rt.ToolBrokerUnavailable):
        rt.AdapterToolBrokerClient("http://adapter:1", "", post=post).register_run("p", "daily_cycle", "u")


def test_blocked_tools_report_and_backend_actually_used_are_named():
    def fake_post(url, body, headers, timeout):
        return json.dumps({"model": "anthropic/claude-sonnet-4-6", "provider": "claude-cli", "output": [
            {"type": "message", "content": [{"type": "output_text",
             "text": "Both tool calls are returning missing host identity"}]}]}).encode()

    turn = rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=fake_post)
    assert turn.blocked_reason == "persona_tools_blocked:missing_host_identity"
    assert (turn.model_used, turn.provider) == ("anthropic/claude-sonnet-4-6", "claude-cli")


def test_plain_reply_has_no_blocked_reason_and_auth_failure_is_named():
    import urllib.error

    def ok(url, body, headers, timeout):
        return json.dumps({"output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}]}).encode()

    assert rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=ok).blocked_reason == ""

    def denied(url, body, headers, timeout):
        raise urllib.error.HTTPError(url, 401, "unauthorized", {}, None)

    turn = rt.run_persona_ooda_turn("persona-crypto", "p", token="t", post=denied)
    assert turn.status == "error" and turn.error == "model_auth_failed"


# --- PERSONA-CYCLE-TURN-INPUT-BOUNDED-20261120 --------------------------------
PROMPT_BUDGET_CHARS = 40_000  # stated in evidence.json


def _hosted_observe(count=78, valued=37, mark_chars=14_600):
    rows = []
    for i in range(count):
        row = {"schema_version": "quarter_equity.v1", "as_of": f"2026-11-{1 + i // 4:02d}T{i % 24:02d}:00:00Z",
               "status": "known" if i < valued else "unknown", "equity": 1_000_000.0 + i}
        if i < valued:
            row["mark_refs"] = ["m" * 40] * (mark_chars // 41)
        rows.append(row)
    return {"pool": {"digest": "d"}, "telemetry": [{
        "runtime_id": "rt-3b65a843", "pnl": -1234.5, "ledger_fill_count": 17,
        "positions_status": "marks_unavailable", "positions_unavailable_reason": "mark_stale_for_2330",
        "quarter_equity_observations": rows}]}


def test_hosted_shape_prompt_is_bounded_and_keeps_the_facts():
    observe = _hosted_observe()
    assert len(json.dumps(observe)) > 500_000
    prompt = rt.build_brokered_cycle_prompt({"persona_id": "p"}, observe)
    assert len(prompt) < PROMPT_BUDGET_CHARS
    assert "mark_refs" not in prompt
    for fact in ("-1234.5", "17", "marks_unavailable", "mark_stale_for_2330", "1000036.0"):
        assert fact in prompt
    el = json.loads(prompt.split("Observe:\n", 1)[1])["telemetry"][0]["quarter_equity_observations_elided"]
    assert el["length"] == 78 and el["first_as_of"] < el["last_as_of"]
    assert el["latest_valued"]["equity"] == 1_000_036.0
    assert len(el["last_valued"]) == rt.VALUED_POINTS_KEPT == 5
    assert el["source_ref"] == "telemetry://runtime-summaries/rt-3b65a843"
    assert len(observe["telemetry"][0]["quarter_equity_observations"]) == 78  # input untouched


def test_prompt_size_does_not_grow_with_series_length():
    small = len(rt.build_brokered_cycle_prompt({"persona_id": "p"}, _hosted_observe()))
    huge = rt.build_brokered_cycle_prompt({"persona_id": "p"}, _hosted_observe(20000, 10000, 1000))
    assert len(huge) < PROMPT_BUDGET_CHARS and abs(len(huge) - small) < 2_000


def test_context_overflow_is_a_named_turn_error():
    import urllib.error, io

    def refused(url, body, headers, timeout):
        raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(
            b"[context-overflow-precheck] estimatedPromptTokens=203248 promptBudgetBeforeReserve=180000"))

    turn = rt.run_persona_ooda_turn("p", "x", token="t", post=refused)
    assert turn.status == "error" and turn.error == rt.TURN_CONTEXT_OVERFLOW
