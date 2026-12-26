"""Isolated-clock and controlled-service tests of the TW refresh continuity observation."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from acceptance import tw_refresh_continuity as continuity
from services.runtime_auth_inbound import validate_request_auth

REPO_ROOT = Path(__file__).resolve().parents[1]
T0 = 1_798_000_000.0
REFRESH_START = T0 + 20
RESTORE_DONE = T0 + 100
OK = {"result": "ok", "http_status": 200, "degraded_sections": 0}


class FakeHost:
    """Answers the three docker commands from a per-sample script on an isolated clock."""

    def __init__(self, steps: dict[int, dict] | None = None) -> None:
        self.now = 0.0
        self.steps = steps or {}
        self.commands: list[list[str]] = []

    def step(self) -> dict:
        return self.steps.get(int(self.now // continuity.INTERVAL_SECONDS), {})

    def run(self, command, timeout, stdin):
        self.commands.append(list(command))
        step, verb = self.step(), command[1]
        self.now += step.get("cost", 0) if verb == "exec" else 0
        if step.get("raise_on") == verb:
            raise step["error"]
        if verb == "ps":
            return step.get("ids", "c" * 64) + "\n"
        if verb == "inspect":
            return f"running {step.get('started_at', '2026-12-26T00:00:00.1Z')}\n"
        return json.dumps(step.get("answer", OK))

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def observe(self, duration: int = 120) -> list[dict]:
        lines: list[str] = []
        continuity.observe(
            duration, lambda s: lines.append(json.dumps(s)), run=self.run,
            wall=lambda: T0 + self.now, monotonic=lambda: self.now, sleep=self.sleep,
        )
        return continuity.parse_samples(lines)


def judge(samples: list[dict]) -> dict:
    return continuity.evaluate(samples, REFRESH_START, RESTORE_DONE)


def test_continuous_success_passes_with_its_denominator() -> None:
    host = FakeHost()
    verdict = judge(host.observe())
    assert verdict["status"] == "passed" and verdict["reasons"] == [] and verdict["failures"] == []
    # Slots 15s (before the start at +20s) to 105s (first after the restore at +100s).
    assert verdict["window_expected_samples"] == verdict["window_samples"] == 7
    assert verdict["window_successful_reads"] == 7 and verdict["observed_samples"] == 9
    assert {command[1] for command in host.commands} == {"ps", "inspect", "exec"}


@pytest.mark.parametrize(
    "step, kinds",
    [
        ({"answer": {"result": "connection_refused"}}, {"connection_refused"}),
        ({"answer": {"result": "timeout"}}, {"timeout"}),
        ({"answer": {"result": "invalid_response", "http_status": 503}}, {"invalid_response"}),
        ({"answer": {"result": "made_up"}}, {"observation_error"}),
        ({"ids": ""}, {"container_missing"}),
        ({"ids": "d" * 64}, {"container_replaced"}),
        ({"started_at": "2026-12-26T01:00:00.5Z"}, {"container_restarted"}),
        ({"raise_on": "exec", "error": subprocess.TimeoutExpired("docker", 8)}, {"timeout"}),
        ({"raise_on": "ps", "error": OSError("secret detail")}, {"observation_error"}),
    ],
)
def test_a_failure_in_the_middle_fails_although_first_and_last_are_healthy(step, kinds) -> None:
    samples = FakeHost({4: step}).observe()
    verdict = judge(samples)
    assert samples[1]["result"] == samples[-1]["result"] == "ok"
    assert verdict["status"] == "failed" and kinds <= set(verdict["reasons"])
    first_failure = verdict["failures"][0]
    assert first_failure == {"at": continuity._iso(T0 + 60), "kind": next(iter(kinds))}
    assert "secret detail" not in json.dumps(verdict)


def test_empty_observation_fails() -> None:
    verdict = judge([])
    assert verdict["status"] == "failed"
    assert verdict["reasons"] == ["no_samples", "no_sample_before_refresh_start", "no_sample_after_restore"]
    assert verdict["window_samples"] == verdict["window_expected_samples"] == 0


@pytest.mark.parametrize(
    "keep, reason",
    [
        (lambda s: s["began"] > REFRESH_START, "no_sample_before_refresh_start"),
        (lambda s: s["began"] < RESTORE_DONE, "no_sample_after_restore"),
        (lambda s: s["began"] != T0 + 60, "missing_samples"),
    ],
)
def test_short_window_or_missing_sample_fails(keep, reason) -> None:
    verdict = judge([s for s in FakeHost().observe() if keep(s)])
    assert verdict["status"] == "failed" and verdict["reasons"] == [reason]


def test_an_overrun_sample_leaves_the_skipped_slot_missing() -> None:
    verdict = judge(FakeHost({3: {"cost": 20}}).observe())
    assert verdict["reasons"] == ["missing_samples"]
    assert verdict["window_missing_samples"] == 1
    assert verdict["window_expected_samples"] == verdict["window_samples"] + 1


def test_observation_stops_at_its_deadline_and_cap() -> None:
    assert len(FakeHost().observe(duration=44)) == 3
    assert len(FakeHost().observe(duration=continuity.MAX_DURATION_SECONDS)) == continuity.MAX_SAMPLES
    worst = 2 * continuity.DOCKER_TIMEOUT_SECONDS + continuity.EXEC_TIMEOUT_SECONDS
    assert worst < continuity.INTERVAL_SECONDS


def test_evaluate_command_exit_status(monkeypatch, capsys) -> None:
    text = "".join(json.dumps({k: v for k, v in s.items() if k not in ("began", "ended")}) + "\n" for s in FakeHost().observe())
    window = ["evaluate", "--refresh-started-at", continuity._iso(REFRESH_START),
              "--restore-completed-at", continuity._iso(RESTORE_DONE)]
    for stdin, code in ((text, 0), (text + '{"cut', 0), ("", 1)):
        monkeypatch.setattr(sys, "stdin", stdin.splitlines(True))
        assert continuity.main(window) == code
        assert json.loads(capsys.readouterr().out)["status"] == ("passed" if code == 0 else "failed")


# --- the script that runs inside the container, against a controlled HTTP service ---

SECRET, TENANT = "test-continuity-secret-0123456789abcdef", "tenant-a"


def _summary(**overrides) -> dict:
    body = {key: {"status": "ok", "title": "business content"} for key in continuity.SECTIONS}
    return {**body, "tenant_id": TENANT, **overrides}


def _probe(port: int, timeout: float = 3) -> tuple[dict, str]:
    env = {
        "PATH": os.environ["PATH"], "PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1",
        "PORT": str(port), "PANTHEON_RUNTIME_JWT_SECRET": SECRET, "PANTHEON_TENANT_ID": TENANT,
    }
    out = subprocess.run(
        [sys.executable, "-", str(timeout), ",".join(continuity.SECTIONS)], input=continuity.CONTAINER_PROBE,
        env=env, capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    return json.loads(out), out


def _serve(status: int, body: bytes, delay: float = 0.0):
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append({"path": self.path, "auth": self.headers["Authorization"], "tenant": self.headers["X-Tenant-Id"]})
            time.sleep(delay)
            try:
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


@pytest.mark.parametrize(
    "status, body, expected",
    [
        (200, _summary(), {"result": "ok", "http_status": 200, "degraded_sections": 0}),
        (200, _summary(data_needs={"status": "unavailable", "reason": "x"}), {"result": "ok", "http_status": 200, "degraded_sections": 1}),
        (200, _summary(llm_calls={"status": "unavailable", "reason": "read_time_budget_exceeded"}), {"result": "timeout", "http_status": 200}),
        (200, _summary(tenant_id="other"), {"result": "invalid_response", "http_status": 200}),
        (200, {"tenant_id": TENANT}, {"result": "invalid_response", "http_status": 200}),
        (200, "not json", {"result": "invalid_response", "http_status": 200}),
        (503, _summary(), {"result": "invalid_response", "http_status": 503}),
    ],
)
def test_container_probe_classifies_answers_without_printing_content(status, body, expected) -> None:
    raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    server, seen = _serve(status, raw)
    try:
        answer, out = _probe(server.server_address[1])
    finally:
        server.shutdown()
    assert answer == expected
    assert seen[0]["path"] == "/api/source-ingest/management/discovery-summary" and seen[0]["tenant"] == TENANT
    validate_request_auth(
        authorization=seen[0]["auth"], required_roles=("source_ingest_reader",),
        env={"PANTHEON_RUNTIME_AUTH_MODE": "strict", "PANTHEON_RUNTIME_JWT_SECRET": SECRET},
    )
    for hidden in (SECRET, "Bearer", "business content", TENANT):
        assert hidden not in out


def test_container_probe_refused_then_recovered() -> None:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))  # bound but not listening: connections are refused
        assert _probe(held.getsockname()[1])[0] == {"result": "connection_refused"}
    server, _ = _serve(200, json.dumps(_summary()).encode())
    try:
        assert _probe(server.server_address[1])[0]["result"] == "ok"
    finally:
        server.shutdown()


def test_container_probe_times_out() -> None:
    server, _ = _serve(200, b"{}", delay=2)
    try:
        assert _probe(server.server_address[1], timeout=0.5)[0] == {"result": "timeout"}
    finally:
        server.shutdown()
