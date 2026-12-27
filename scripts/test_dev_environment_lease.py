from __future__ import annotations

import copy
import io
import json
import os
import signal
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import dev_environment_lease as lease

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 7, 13, 16, 30, tzinfo=timezone.utc)


def state_for(
    *,
    owner: str = "execute-plans:run-1",
    mode: str = "qualification",
    lease_id: str = "11111111-1111-4111-8111-111111111111",
    heartbeat: datetime = NOW,
    expires: datetime | None = None,
) -> dict:
    expires = expires or heartbeat + timedelta(minutes=5)
    return {
        "schemaVersion": 1,
        "resource": lease.DEFAULT_RESOURCE,
        "mode": mode,
        "owner": owner,
        "leaseId": lease_id,
        "acquiredAt": lease.utc_iso(heartbeat),
        "heartbeatAt": lease.utc_iso(heartbeat),
        "expiresAt": lease.utc_iso(expires),
        "repository": lease.DEFAULT_REPOSITORY,
        "branch": lease.DEFAULT_BRANCH,
        "path": lease.DEFAULT_PATH,
        "expectedBackendSha": "a" * 40,
        "runUrl": "https://github.com/ajoe734/execute-plans/actions/runs/1",
    }


class FakeClient:
    def __init__(self) -> None:
        self.now = NOW
        self.refs = {"main": "d" * 40, lease.DEFAULT_BRANCH: "c" * 40}
        self.state: dict | None = None
        self.content_sha: str | None = None
        self.put_conflicts = 0
        self.delete_conflicts = 0
        self.put_expected_shas: list[str | None] = []
        self.deleted = False
        self.scripted_content: list[lease.RemoteContent | None] = []
        self.get_content_calls = 0

    def get_ref(self, repository: str, branch: str):
        self._assert_repo(repository)
        return self.refs.get(branch), self.now

    def get_default_branch(self, repository: str):
        self._assert_repo(repository)
        return "main", self.now

    def create_ref(self, repository: str, branch: str, sha: str):
        self._assert_repo(repository)
        if branch in self.refs:
            raise lease.GitHubApiError(422, "Reference already exists")
        self.refs[branch] = sha
        return self.now

    def get_content(self, repository: str, branch: str, path: str):
        self._assert_location(repository, branch, path)
        self.get_content_calls += 1
        if self.scripted_content:
            remote = self.scripted_content[0]
            if len(self.scripted_content) > 1:
                self.scripted_content.pop(0)
            return copy.deepcopy(remote)
        if self.state is None:
            return None
        return lease.RemoteContent(
            state=copy.deepcopy(self.state),
            content_sha=str(self.content_sha),
            server_now=self.now,
        )

    def put_content(
        self,
        repository: str,
        branch: str,
        path: str,
        state,
        *,
        expected_sha: str | None,
        message: str,
    ):
        self._assert_location(repository, branch, path)
        self.put_expected_shas.append(expected_sha)
        if self.put_conflicts:
            self.put_conflicts -= 1
            raise lease.LeaseConflict("simulated CAS conflict")
        if self.state is None:
            if expected_sha is not None:
                raise lease.LeaseConflict("unexpected create precondition")
        elif expected_sha != self.content_sha:
            raise lease.LeaseConflict("stale update precondition")
        self.state = copy.deepcopy(dict(state))
        self.content_sha = f"blob-{len(self.put_expected_shas)}"
        return self.content_sha, self.now

    def delete_content(
        self,
        repository: str,
        branch: str,
        path: str,
        *,
        expected_sha: str,
        message: str,
    ):
        self._assert_location(repository, branch, path)
        if self.delete_conflicts:
            self.delete_conflicts -= 1
            raise lease.LeaseConflict("simulated delete conflict")
        if expected_sha != self.content_sha:
            raise lease.LeaseConflict("stale delete precondition")
        self.state = None
        self.content_sha = None
        self.deleted = True
        return self.now

    @staticmethod
    def _assert_repo(repository: str) -> None:
        assert repository == lease.DEFAULT_REPOSITORY

    @staticmethod
    def _assert_location(repository: str, branch: str, path: str) -> None:
        assert repository == lease.DEFAULT_REPOSITORY
        assert branch == lease.DEFAULT_BRANCH
        assert path == lease.DEFAULT_PATH


def manager(client: FakeClient) -> lease.LeaseManager:
    return lease.LeaseManager(
        client,  # type: ignore[arg-type]
        repository=lease.DEFAULT_REPOSITORY,
        branch=lease.DEFAULT_BRANCH,
        path=lease.DEFAULT_PATH,
        resource=lease.DEFAULT_RESOURCE,
    )


class GitHubRetryTests(unittest.TestCase):
    def test_verify_survives_transient_read_errors(self) -> None:
        for first_error in (500, 502, 503, 504, "timeout", "connection"):
            with self.subTest(first_error=first_error):
                state = state_for()
                payload = {
                    "encoding": "base64",
                    "content": lease.base64.b64encode(json.dumps(state).encode()).decode(),
                    "sha": "blob-current",
                }
                response = mock.MagicMock()
                response.__enter__.return_value = response
                response.status = 200
                response.headers = {"Date": "Mon, 13 Jul 2026 16:30:01 GMT"}
                response.read.return_value = json.dumps(payload).encode()
                if first_error == "timeout":
                    error = TimeoutError("timed out")
                elif first_error == "connection":
                    error = urllib.error.URLError("connection reset")
                else:
                    error = urllib.error.HTTPError(
                        "https://api.github.com/test", first_error, "transient", {},
                        io.BytesIO(b'{"message":"temporary failure"}'),
                    )
                client = lease.GitHubClient("secret-sentinel")
                with mock.patch.object(lease.urllib.request, "urlopen", side_effect=[error, response]) as request, mock.patch.object(lease.time, "sleep") as sleep:
                    result = manager(client).verify(
                        lease.public_state(state, content_sha="blob-current"),
                        max_heartbeat_age_seconds=120,
                    )
                self.assertEqual(result["status"], "verified")
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once_with(1)
                self.assertEqual(request.call_args.kwargs["timeout"], 5)

    def test_read_retry_is_bounded_and_does_not_hide_persistent_outage(self) -> None:
        with mock.patch.object(lease.GitHubClient, "_request_once", side_effect=lease.GitHubApiError(500, "unavailable")) as request, mock.patch.object(lease.time, "sleep") as sleep:
            with self.assertRaises(lease.GitHubApiError):
                lease.GitHubClient("sentinel").get_content(
                    lease.DEFAULT_REPOSITORY, lease.DEFAULT_BRANCH, lease.DEFAULT_PATH
                )
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(1), mock.call(2)])

    def test_auth_conflict_and_malformed_responses_are_not_retried(self) -> None:
        for error in (
            lease.GitHubApiError(401, "unauthorized"),
            lease.GitHubApiError(403, "forbidden"),
            lease.GitHubApiError(409, "conflict"),
            lease.LeaseError("malformed lease"),
        ):
            with self.subTest(error=error), mock.patch.object(lease.GitHubClient, "_request_once", side_effect=error) as request, mock.patch.object(lease.time, "sleep") as sleep:
                with self.assertRaises(lease.LeaseError):
                    lease.GitHubClient("sentinel").get_content(
                        lease.DEFAULT_REPOSITORY, lease.DEFAULT_BRANCH, lease.DEFAULT_PATH
                    )
                self.assertEqual(request.call_count, 1)
                sleep.assert_not_called()

    def test_ambiguous_cas_write_is_not_blindly_replayed(self) -> None:
        with mock.patch.object(lease.GitHubClient, "_request_once", side_effect=lease.GitHubApiError(500, "ambiguous write")) as request, mock.patch.object(lease.time, "sleep") as sleep:
            with self.assertRaises(lease.GitHubApiError):
                lease.GitHubClient("sentinel").put_content(
                    lease.DEFAULT_REPOSITORY, lease.DEFAULT_BRANCH, lease.DEFAULT_PATH,
                    state_for(), expected_sha="old-blob", message="heartbeat",
                )
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()


class HeartbeatOwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state.json"
        self.shutdown = self.root / "shutdown.json"
        self.client = FakeClient()
        self.client.state = state_for()
        self.client.content_sha = "a" * 40
        lease.atomic_write_json(self.state, self.client.state, 0o600)
        self.args = [
            "heartbeat-loop", "--state-file", str(self.state),
            "--shutdown-json-out", str(self.shutdown), "--interval-seconds", "2",
        ]
        self.ticks = 321
        self.elapsed = 0.0
        self.client.sleep = self.advance

    def advance(self, seconds):
        self.elapsed += seconds
        self.assertLess(self.elapsed, 4, "owner exit did not interrupt renewal wait")
        if self.elapsed >= 2.5:
            self.ticks = 322

    def run_owner(self, expected=0):
        args = lease.build_parser().parse_args(self.args + ["--owner-pid", "789654"])
        with mock.patch.object(lease.signal, "signal"), mock.patch.object(
            lease, "proc_start_ticks", side_effect=lambda pid: self.ticks
        ), mock.patch.object(lease.os, "kill") as kill:
            self.assertEqual(lease.heartbeat_loop(args, manager(self.client)), expected)
            kill.assert_not_called()
        record = json.loads(self.shutdown.read_text())
        self.assertEqual(record["reason"], "owner_exited")
        self.assertEqual(record["ownerStartTicks"], 321)
        return record

    def test_missing_marker_or_invalid_owner_refused_before_credentials(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            lease, "manager_from_args"
        ) as create, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            for marker in (None, "false", "TRUE", "1", ""):
                if marker is not None:
                    os.environ["GITHUB_ACTIONS"] = marker
                self.assertEqual(lease.run(self.args + ["--parent-pid", "1", "--token-stdin"]), 64)
            for invalid in ("0", "-1", str(os.getpid()), "2147483647"):
                self.assertEqual(lease.run(self.args + ["--owner-pid", invalid]), 64)
            create.assert_not_called()
            self.assertIn("--owner-pid", err.getvalue())
        self.assertFalse(self.shutdown.exists())

    def test_runner_uses_signal_shutdown_without_owner_or_automatic_release(self):
        handlers = {}
        self.client.sleep = lambda _: handlers[signal.SIGTERM](signal.SIGTERM, None)
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), mock.patch.object(
            lease.signal, "signal", side_effect=lambda sig, fn: handlers.update({sig: fn})
        ):
            args = lease.build_parser().parse_args(self.args)
            self.assertEqual(lease.heartbeat_loop(args, manager(self.client)), 0)
        self.assertNotIn("reason", json.loads(self.shutdown.read_text()))
        self.assertFalse(self.client.deleted)

    def test_reaped_owner_releases_on_first_poll_without_a_renewal(self):
        import subprocess

        with subprocess.Popen(["sleep", "10"]) as owner:
            def reap(seconds):
                self.assertLessEqual(seconds, 0.5)
                owner.terminate()
                owner.wait(timeout=2)

            self.client.sleep = mock.Mock(side_effect=reap)
            args = lease.build_parser().parse_args(self.args + ["--owner-pid", str(owner.pid)])
            with mock.patch.object(lease.signal, "signal"):
                self.assertEqual(lease.heartbeat_loop(args, manager(self.client)), 0)
            self.client.sleep.assert_called_once()
        self.assertTrue(self.client.deleted)
        self.assertEqual(self.client.put_expected_shas, [])
        self.assertEqual(json.loads(self.shutdown.read_text())["reason"], "owner_exited")

    def test_pid_reuse_during_get_prevents_put_and_releases_original_only(self):
        original = self.client.get_content

        def replace(*args):
            self.ticks += 1
            return original(*args)

        self.client.get_content = replace
        self.assertEqual(self.run_owner()["releaseStatus"], "released")
        self.assertTrue(self.client.deleted)
        self.assertEqual(self.client.put_expected_shas, [])

    def test_cas_conflict_and_replaced_state_file_never_release_successor(self):
        successor = state_for(lease_id="22222222-2222-4222-8222-222222222222")

        def takeover(*args, **kwargs):
            self.client.state = successor
            self.client.content_sha = "b" * 40
            raise lease.LeaseConflict("successor won")

        def replace_file(seconds):
            lease.atomic_write_json(self.state, successor, 0o600)
            self.ticks += 1

        self.client.sleep = replace_file
        self.client.delete_content = mock.Mock(side_effect=takeover)
        record = self.run_owner(75)
        self.assertEqual(record["releaseError"], "LeaseLost")
        self.client.delete_content.assert_called_once()
        self.assertEqual(self.client.delete_content.call_args.kwargs["expected_sha"], "a" * 40)
        self.assertEqual(self.client.state, successor)
        self.assertEqual(self.client.put_expected_shas, [])

    def test_failed_release_is_terminal_and_redacts_remote_message(self):
        self.client.delete_content = mock.Mock(side_effect=lease.GitHubApiError(403, "secret-sentinel"))
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch(
            "sys.stderr", new_callable=io.StringIO
        ) as err:
            record = self.run_owner(75)
        self.assertEqual(record["releaseStatus"], "failed")
        self.assertEqual(record["releaseError"], "GitHubApiError")
        self.assertNotIn("secret-sentinel", out.getvalue() + err.getvalue() + self.shutdown.read_text())
        self.assertEqual(len(self.client.put_expected_shas), 1)
        self.client.delete_content.assert_called_once()

    def test_exit_during_primary_quota_sleep(self):
        original = self.client.get_content
        self.client.get_content = mock.Mock(side_effect=[
            lease.GitHubRateLimitError(
                403, "quota", server_now=NOW, remaining=0, reset_at=NOW + timedelta(seconds=90)
            ),
            original(lease.DEFAULT_REPOSITORY, lease.DEFAULT_BRANCH, lease.DEFAULT_PATH),
        ])
        self.assertEqual(self.run_owner()["releaseStatus"], "released")
        self.assertEqual(self.elapsed, 2.5)
        self.assertEqual(self.client.put_expected_shas, [])

    def test_exit_during_transient_put_retry(self):
        self.client.put_content = mock.Mock(side_effect=lease.GitHubTransportError("timeout"))
        self.assertEqual(self.run_owner()["releaseStatus"], "released")
        self.assertEqual(self.elapsed, 2.5)
        self.client.put_content.assert_called_once()

    def test_exit_during_http_read_backoff(self):
        client = lease.GitHubClient("sentinel")
        client.heartbeat_owner = lease.HeartbeatOwner(123, 321, 0.1)
        with mock.patch.object(client, "_request_once", side_effect=lease.GitHubTransportError("timeout")) as get, mock.patch.object(
            lease, "proc_start_ticks", side_effect=[321, lease.LeaseLost("gone")]
        ), mock.patch.object(client, "sleep") as sleep:
            with self.assertRaises(lease.OwnerExited):
                client.get_content(lease.DEFAULT_REPOSITORY, lease.DEFAULT_BRANCH, lease.DEFAULT_PATH)
        get.assert_called_once()
        sleep.assert_called_once_with(0.1)


class HeartbeatRecoveryTests(unittest.TestCase):
    def run_loop(self, root: Path, mgr: lease.LeaseManager) -> tuple[int, list[float]]:
        args = lease.build_parser().parse_args([
            "heartbeat-loop", "--owner-pid", str(os.getppid()), "--state-file", str(root / "state.json"),
            "--interval-seconds", "60", "--failure-json-out", str(root / "failure.json"),
        ])
        handlers = {}
        self.stop_loop = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
        with mock.patch.object(lease.signal, "signal", side_effect=lambda sig, handler: handlers.update({sig: handler})), mock.patch.object(lease.time, "sleep") as sleep:
            result = lease.heartbeat_loop(args, mgr)
        return result, [call.args[0] for call in sleep.call_args_list]

    def test_ambiguous_committed_heartbeat_recovers_with_fresh_cas_and_server_clock(self) -> None:
        client = FakeClient()
        # Server time is deliberately years behind the runner clock.
        client.state = state_for()
        client.content_sha = "blob-current"
        mgr = manager(client)
        original_put = client.put_content
        calls = 0

        def flaky_put(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = original_put(*args, **kwargs)
            if calls == 1:
                raise lease.GitHubApiError(500, "committed but response lost")
            self.stop_loop()
            return result

        client.put_content = flaky_put
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease.atomic_write_json(root / "state.json", lease.public_state(client.state, content_sha="blob-current"), 0o600)
            result, sleeps = self.run_loop(root, mgr)
            self.assertEqual(result, 0)
            self.assertFalse((root / "failure.json").exists())
            self.assertEqual(lease.read_json_file(root / "state.json", "test")["contentSha"], "blob-2")
        self.assertEqual(client.put_expected_shas, ["blob-current", "blob-1"])
        self.assertEqual(client.get_content_calls, 2)
        # Retry after five seconds, without another normal 60s sleep.
        self.assertEqual(sum(sleeps), 65)

    def test_incident_41812400967_two_transient_put_failures_recover_with_fresh_authoritative_gets(self) -> None:
        incident_hb = datetime(2026, 11, 4, 10, 34, 37, tzinfo=timezone.utc)
        incident_exp = datetime(2026, 11, 4, 10, 39, 37, tzinfo=timezone.utc)
        client = FakeClient()
        client.now = datetime(2026, 11, 4, 10, 35, 39, tzinfo=timezone.utc)
        client.state = state_for(
            owner="pantheon:deploy-41812400967",
            mode="deployment",
            heartbeat=incident_hb,
            expires=incident_exp,
        )
        client.content_sha = "blob-current"
        mgr = manager(client)
        original_put = client.put_content
        put_calls = 0

        def incident_put(*args, **kwargs):
            nonlocal put_calls
            put_calls += 1
            if put_calls == 1:
                client.put_expected_shas.append(kwargs.get("expected_sha"))
                client.now = datetime(2026, 11, 4, 10, 35, 57, tzinfo=timezone.utc)
                raise lease.GitHubTransportError("GitHub API request failed: PUT timed out at 10:35:47Z")
            if put_calls == 2:
                client.put_expected_shas.append(kwargs.get("expected_sha"))
                client.now = datetime(2026, 11, 4, 10, 36, 2, tzinfo=timezone.utc)
                raise lease.GitHubTransportError("GitHub API request failed: PUT timed out at 10:35:57Z")
            result = original_put(*args, **kwargs)
            self.stop_loop()
            return result

        client.put_content = incident_put
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease.atomic_write_json(
                root / "state.json",
                lease.public_state(client.state, content_sha="blob-current"),
                0o600,
            )
            args = lease.build_parser().parse_args([
                "heartbeat-loop",
                "--owner-pid", str(os.getppid()),
                "--state-file", str(root / "state.json"),
                "--interval-seconds", "60",
                "--parent-pid", "99999",
                "--failure-json-out", str(root / "failure.json"),
            ])
            handlers = {}
            self.stop_loop = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            with mock.patch.object(
                lease.signal,
                "signal",
                side_effect=lambda sig, handler: handlers.update({sig: handler}),
            ), mock.patch.object(lease.time, "sleep") as sleep, mock.patch.object(
                lease.os, "kill"
            ) as kill_mock:
                result = lease.heartbeat_loop(args, mgr)
            self.assertEqual(result, 0)
            self.assertFalse((root / "failure.json").exists())
            kill_mock.assert_not_called()
            saved = lease.read_json_file(root / "state.json", "test")
            self.assertEqual(saved["contentSha"], "blob-3")
            self.assertEqual(saved["heartbeatAt"], "2026-11-04T10:36:02Z")
            self.assertEqual(saved["expiresAt"], "2026-11-04T10:41:02Z")
        self.assertEqual(client.get_content_calls, 3)
        self.assertEqual(client.put_expected_shas, ["blob-current", "blob-current", "blob-current"])
        self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 70)

    def test_renewal_outage_is_bounded_but_auth_and_ownership_fail_immediately(self) -> None:
        # Persistent transient PUT failures after verified fresh GETs retry across more than 2 attempts
        # until the conservative min(expiresAt, heartbeatAt + 120s) budget is exhausted.
        for transient_put_error in (
            lease.GitHubApiError(500, "outage"),
            lease.GitHubTransportError("timeout"),
        ):
            with self.subTest(transient_put_error=transient_put_error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                client = FakeClient()
                # 18s of freshness remaining (despite 219s of TTL remaining).
                client.state = state_for(
                    heartbeat=NOW - timedelta(seconds=102),
                    expires=NOW + timedelta(seconds=219),
                )
                client.content_sha = "blob-current"
                client.put_content = mock.Mock(side_effect=transient_put_error)
                mgr = manager(client)
                lease.atomic_write_json(
                    root / "state.json",
                    lease.public_state(client.state, content_sha="blob-current"),
                    0o600,
                )
                result, sleeps = self.run_loop(root, mgr)
                self.assertEqual(result, 75)
                self.assertGreaterEqual(client.put_content.call_count, 3)
                self.assertEqual(client.get_content_calls, client.put_content.call_count)
                # Initial 60s interval sleep + retry sleeps bounded by the 18s freshness window (never 219s TTL).
                self.assertLessEqual(sum(sleeps) - 60.0, 18.0)
                self.assertEqual(lease.read_json_file(root / "failure.json", "test")["status"], "lost")

        # Exhausted GETs and non-transient/auth/ownership/CAS/malformed errors fail on attempt 1.
        for immediate_error in (
            lease.GitHubApiError(500, "exhausted get outage"),
            lease.GitHubTransportError("exhausted get timeout"),
            lease.GitHubApiError(401, "unauthorized"),
            lease.GitHubApiError(403, "forbidden"),
            lease.LeaseLost("owner changed or expired"),
            lease.LeaseConflict("CAS changed"),
            lease.LeaseError("malformed lease"),
        ):
            with self.subTest(immediate_error=immediate_error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                client = FakeClient()
                client.state = state_for()
                mgr = manager(client)
                mgr.heartbeat = mock.Mock(side_effect=immediate_error)
                lease.atomic_write_json(
                    root / "state.json",
                    lease.public_state(client.state, content_sha="blob-current"),
                    0o600,
                )
                result, _ = self.run_loop(root, mgr)
                self.assertEqual(result, 75)
                self.assertEqual(mgr.heartbeat.call_count, 1)
                self.assertEqual(lease.read_json_file(root / "failure.json", "test")["status"], "lost")

    def test_ttl_still_live_but_heartbeat_stale_stops_at_120s_freshness_boundary(self) -> None:
        # Incident 41812400967 geometry: 219s TTL remaining (expiresAt=10:39:37Z),
        # but only 39s freshness remaining at 10:35:58Z before 10:36:37Z (heartbeatAt=10:34:37Z + 120s).
        incident_hb = datetime(2026, 11, 4, 10, 34, 37, tzinfo=timezone.utc)
        incident_exp = datetime(2026, 11, 4, 10, 39, 37, tzinfo=timezone.utc)
        client = FakeClient()
        client.now = datetime(2026, 11, 4, 10, 35, 58, tzinfo=timezone.utc)
        client.state = state_for(heartbeat=incident_hb, expires=incident_exp)
        client.content_sha = "blob-current"
        client.put_content = mock.Mock(side_effect=lease.GitHubTransportError("persistent PUT timeout"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease.atomic_write_json(
                root / "state.json",
                lease.public_state(client.state, content_sha="blob-current"),
                0o600,
            )
            result, sleeps = self.run_loop(root, manager(client))
            self.assertEqual(result, 75)
            retry_elapsed = sum(sleeps) - 60.0
            self.assertLessEqual(retry_elapsed, 39.0)
            self.assertGreater(client.put_content.call_count, 2)
            self.assertEqual(lease.read_json_file(root / "failure.json", "test")["status"], "lost")

        # Direct heartbeat call when TTL has 300s left but heartbeat age == 120s fails closed before PUT.
        stale_client = FakeClient()
        stale_client.now = NOW
        stale_client.state = state_for(
            heartbeat=NOW - timedelta(seconds=120),
            expires=NOW + timedelta(seconds=300),
        )
        stale_client.content_sha = "blob-stale-hb"
        stale_client.put_content = mock.Mock()
        with self.assertRaisesRegex(lease.LeaseLost, "heartbeat is stale"):
            manager(stale_client).heartbeat(
                lease.public_state(stale_client.state, content_sha="blob-stale-hb"),
                ttl_seconds=300,
            )
        stale_client.put_content.assert_not_called()

    def test_earlier_expires_at_stops_before_freshness_boundary(self) -> None:
        client = FakeClient()
        # Heartbeat is fresh (10s old -> 110s freshness left), but expiresAt is only 12s away.
        client.state = state_for(
            heartbeat=NOW - timedelta(seconds=10),
            expires=NOW + timedelta(seconds=12),
        )
        client.content_sha = "blob-current"
        client.put_content = mock.Mock(side_effect=lease.GitHubApiError(503, "write unavailable"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease.atomic_write_json(
                root / "state.json",
                lease.public_state(client.state, content_sha="blob-current"),
                0o600,
            )
            result, sleeps = self.run_loop(root, manager(client))
            self.assertEqual(result, 75)
            retry_elapsed = sum(sleeps) - 60.0
            self.assertLessEqual(retry_elapsed, 12.0)
            self.assertEqual(client.put_content.call_count, 4)
            self.assertEqual(lease.read_json_file(root / "failure.json", "test")["status"], "lost")

    def test_failed_get_after_transient_put_never_extends_or_reuses_budget(self) -> None:
        client = FakeClient()
        client.state = state_for()
        client.content_sha = "blob-current"
        original_get = client.get_content

        def get_fails_on_second_renewal(repository: str, branch: str, path: str):
            if client.get_content_calls == 1:
                client.get_content_calls += 1
                raise lease.GitHubTransportError("exhausted GET on retry")
            return original_get(repository, branch, path)

        client.get_content = get_fails_on_second_renewal
        client.put_content = mock.Mock(side_effect=lease.GitHubTransportError("first PUT failed"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease.atomic_write_json(
                root / "state.json",
                lease.public_state(client.state, content_sha="blob-current"),
                0o600,
            )
            result, _ = self.run_loop(root, manager(client))
            self.assertEqual(result, 75)
            self.assertIn("exhausted GET on retry", lease.read_json_file(root / "failure.json", "test")["error"])
        self.assertEqual(client.get_content_calls, 2)
        self.assertEqual(client.put_content.call_count, 1)

    def test_missing_malformed_auth_or_cas_conflict_after_transient_put_fails_closed(self) -> None:
        for second_failure in ("missing", "malformed", "auth401", "auth403", "cas409"):
            with self.subTest(second_failure=second_failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                client = FakeClient()
                client.state = state_for()
                client.content_sha = "blob-current"
                lease.atomic_write_json(
                    root / "state.json",
                    lease.public_state(client.state, content_sha="blob-current"),
                    0o600,
                )
                calls = 0

                def put_side_effect(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        if second_failure == "missing":
                            client.state = None
                        elif second_failure == "malformed":
                            client.state["expiresAt"] = "not-a-timestamp"
                        raise lease.GitHubTransportError("transient PUT before terminal condition")
                    if second_failure == "auth401":
                        raise lease.GitHubApiError(401, "revoked token")
                    if second_failure == "auth403":
                        raise lease.GitHubApiError(403, "forbidden")
                    if second_failure == "cas409":
                        raise lease.LeaseConflict("concurrent CAS conflict")
                    raise AssertionError("unreachable")

                client.put_content = mock.Mock(side_effect=put_side_effect)
                result, _ = self.run_loop(root, manager(client))
                self.assertEqual(result, 75)
                self.assertEqual(lease.read_json_file(root / "failure.json", "test")["status"], "lost")
                expected_puts = 1 if second_failure in ("missing", "malformed") else 2
                self.assertEqual(client.put_content.call_count, expected_puts)
                self.assertEqual(client.get_content_calls, 2)

    def test_request_timeout_and_retry_delays_are_bounded_by_validity_deadline_without_wall_clock_fallback(self) -> None:
        state = state_for(
            heartbeat=NOW - timedelta(seconds=117),
            expires=NOW + timedelta(seconds=200),
        )
        get_payload = {
            "encoding": "base64",
            "content": lease.base64.b64encode(json.dumps(state).encode()).decode(),
            "sha": "blob-current",
        }
        get_response = mock.MagicMock()
        get_response.__enter__.return_value = get_response
        get_response.status = 200
        get_response.headers = {"Date": "Mon, 13 Jul 2026 16:30:00 GMT"}
        get_response.read.return_value = json.dumps(get_payload).encode()

        put_timeout = TimeoutError("PUT timed out")
        client = lease.GitHubClient("secret-sentinel")
        mgr = manager(client)
        local = lease.public_state(state, content_sha="blob-current")
        # Only 3 seconds of freshness remain at server_now (117s age vs 120s limit),
        # so the PUT request timeout must be capped to 3.0s instead of the default 5s.
        with mock.patch.object(
            lease.urllib.request, "urlopen", side_effect=[get_response, put_timeout]
        ) as urlopen_mock:
            with self.assertRaises(lease.GitHubTransportError) as ctx:
                mgr.heartbeat(local, ttl_seconds=300)
        self.assertEqual(urlopen_mock.call_count, 2)
        self.assertAlmostEqual(urlopen_mock.call_args_list[1].kwargs["timeout"], 3.0, places=2)
        budget = getattr(ctx.exception, "_verified_renewal_budget", None)
        self.assertIsNotNone(budget)
        self.assertEqual(
            budget.validity_deadline_utc,
            NOW + timedelta(seconds=3),
        )

    def test_delayed_get_body_deducts_elapsed_and_blocks_put_past_fence(self) -> None:
        server_now = datetime(2026, 11, 4, 10, 35, 58, tzinfo=timezone.utc)
        server_date = "Wed, 04 Nov 2026 10:35:58 GMT"
        # 119s heartbeat age at Date -> 1.0s validity remaining anchored at GET start (100.0 -> 101.0).
        state = state_for(
            owner="synthetic-audit-owner",
            mode="deployment",
            heartbeat=server_now - timedelta(seconds=119),
            expires=server_now + timedelta(seconds=300),
        )
        get_payload = {
            "encoding": "base64",
            "content": lease.base64.b64encode(json.dumps(state).encode()).decode(),
            "sha": "synthetic-current",
        }
        clock = [100.0]
        calls: list[dict[str, object]] = []

        class DelayedGetResponse:
            status = 200

            def __init__(self, method: str, get_elapsed: float) -> None:
                self.method = method
                self.get_elapsed = get_elapsed
                self.headers = {"Date": server_date}

            def __enter__(self) -> DelayedGetResponse:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

            def read(self) -> bytes:
                if self.method == "GET":
                    clock[0] += self.get_elapsed
                    return json.dumps(get_payload).encode()
                raise AssertionError("PUT read should not be reached when GET exhausted fence")

        def urlopen_exhausted(request: object, timeout: float) -> DelayedGetResponse:
            method = getattr(request, "method")
            calls.append({"method": method, "monotonic": clock[0], "timeout": timeout})
            if method == "PUT":
                raise AssertionError("PUT must not dispatch after delayed GET exhausted fence")
            return DelayedGetResponse(method, 4.0)

        client = lease.GitHubClient("synthetic-key-not-a-real-secret")
        mgr = manager(client)
        with mock.patch.object(
            lease.time, "monotonic", side_effect=lambda: clock[0]
        ), mock.patch.object(
            lease.urllib.request, "urlopen", side_effect=urlopen_exhausted
        ):
            with self.assertRaisesRegex(lease.LeaseLost, "validity budget exhausted before renewal write") as ctx:
                mgr.heartbeat(
                    lease.public_state(state, content_sha="synthetic-current"),
                    ttl_seconds=300,
                )
        self.assertIsNone(getattr(ctx.exception, "_verified_renewal_budget", None))
        self.assertEqual(calls, [{"method": "GET", "monotonic": 100.0, "timeout": 5}])
        self.assertEqual(mgr._active_deadline_monotonic, 101.0)

        # Partial GET elapsed: 5s remaining at Date, 3s GET body -> 2s remaining for PUT at 103.0 (fence 105.0).
        state_5s = state_for(
            owner="synthetic-audit-owner",
            mode="deployment",
            heartbeat=server_now - timedelta(seconds=115),
            expires=server_now + timedelta(seconds=300),
        )
        get_payload_5s = {
            "encoding": "base64",
            "content": lease.base64.b64encode(json.dumps(state_5s).encode()).decode(),
            "sha": "synthetic-current",
        }
        clock_partial = [100.0]
        calls_partial: list[dict[str, object]] = []

        def urlopen_partial(request: object, timeout: float) -> DelayedGetResponse:
            method = getattr(request, "method")
            calls_partial.append({"method": method, "monotonic": clock_partial[0], "timeout": timeout})
            if method == "PUT":
                raise TimeoutError("PUT failed after capped timeout")
            resp = DelayedGetResponse(method, 3.0)
            resp.read = lambda: (  # type: ignore[method-assign]
                clock_partial.__setitem__(0, clock_partial[0] + 3.0)
                or json.dumps(get_payload_5s).encode()
            )
            return resp

        client_partial = lease.GitHubClient("synthetic-key-not-a-real-secret")
        mgr_partial = manager(client_partial)
        with mock.patch.object(
            lease.time, "monotonic", side_effect=lambda: clock_partial[0]
        ), mock.patch.object(
            lease.urllib.request, "urlopen", side_effect=urlopen_partial
        ):
            with self.assertRaises(lease.GitHubTransportError) as partial_ctx:
                mgr_partial.heartbeat(
                    lease.public_state(state_5s, content_sha="synthetic-current"),
                    ttl_seconds=300,
                )
        self.assertEqual(
            calls_partial,
            [
                {"method": "GET", "monotonic": 100.0, "timeout": 5},
                {"method": "PUT", "monotonic": 103.0, "timeout": 2.0},
            ],
        )
        partial_budget = getattr(partial_ctx.exception, "_verified_renewal_budget", None)
        self.assertIsNotNone(partial_budget)
        self.assertEqual(partial_budget.deadline_monotonic, 105.0)

    def test_late_successful_put_body_past_validity_fence_is_rejected(self) -> None:
        server_now = datetime(2026, 11, 4, 10, 35, 58, tzinfo=timezone.utc)
        server_date = "Wed, 04 Nov 2026 10:35:58 GMT"
        # 117s heartbeat age at Date -> 3.0s validity remaining anchored at 100.0 (fence 103.0).
        state = state_for(
            owner="synthetic-audit-owner",
            mode="deployment",
            heartbeat=server_now - timedelta(seconds=117),
            expires=server_now + timedelta(seconds=300),
        )
        get_payload = {
            "encoding": "base64",
            "content": lease.base64.b64encode(json.dumps(state).encode()).decode(),
            "sha": "synthetic-current",
        }
        clock = [100.0]
        calls: list[dict[str, object]] = []

        class SlowPutResponse:
            status = 200

            def __init__(self, method: str) -> None:
                self.method = method
                self.headers = {"Date": server_date}

            def __enter__(self) -> SlowPutResponse:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

            def read(self) -> bytes:
                if self.method == "GET":
                    return json.dumps(get_payload).encode()
                clock[0] += 4.0
                return json.dumps({"content": {"sha": "synthetic-new"}}).encode()

        def synthetic_urlopen(request: object, timeout: float) -> SlowPutResponse:
            method = getattr(request, "method")
            calls.append({"method": method, "monotonic": clock[0], "timeout": timeout})
            return SlowPutResponse(method)

        client = lease.GitHubClient("synthetic-key-not-a-real-secret")
        mgr = manager(client)
        with mock.patch.object(
            lease.time, "monotonic", side_effect=lambda: clock[0]
        ), mock.patch.object(
            lease.urllib.request, "urlopen", side_effect=synthetic_urlopen
        ):
            with self.assertRaisesRegex(lease.LeaseLost, "validity budget exhausted") as ctx:
                mgr.heartbeat(
                    lease.public_state(state, content_sha="synthetic-current"),
                    ttl_seconds=300,
                )
        self.assertIsNone(getattr(ctx.exception, "_verified_renewal_budget", None))
        self.assertIsNotNone(mgr._recovery_anchor)
        self.assertEqual(mgr._active_deadline_monotonic, 103.0)
        self.assertEqual(
            calls,
            [
                {"method": "GET", "monotonic": 100.0, "timeout": 5},
                {"method": "PUT", "monotonic": 100.0, "timeout": 3.0},
            ],
        )

    def test_owner_replacement_after_transient_error_is_never_renewed(self) -> None:
        client = FakeClient()
        client.state = state_for()
        client.content_sha = "blob-current"

        def replaced_put(*args, **kwargs):
            client.state["leaseId"] = "22222222-2222-4222-8222-222222222222"
            client.content_sha = "replacement"
            raise lease.GitHubApiError(503, "response unavailable")

        client.put_content = mock.Mock(side_effect=replaced_put)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease.atomic_write_json(root / "state.json", lease.public_state(client.state, content_sha="blob-current"), 0o600)
            result, _ = self.run_loop(root, manager(client))
            self.assertEqual(result, 75)
            self.assertIn("leaseId", lease.read_json_file(root / "failure.json", "test")["error"])
        self.assertEqual(client.put_content.call_count, 1)


class LeaseStateTests(unittest.TestCase):
    def test_validate_state_rejects_wrong_location_and_bad_expiry(self) -> None:
        wrong = state_for()
        wrong["branch"] = "dev"
        with self.assertRaisesRegex(lease.LeaseError, "branch mismatch"):
            lease.validate_state(
                wrong,
                repository=lease.DEFAULT_REPOSITORY,
                branch=lease.DEFAULT_BRANCH,
                path=lease.DEFAULT_PATH,
                resource=lease.DEFAULT_RESOURCE,
            )

        invalid = state_for(expires=NOW)
        with self.assertRaisesRegex(lease.LeaseError, "expiresAt must be after"):
            lease.validate_state(
                invalid,
                repository=lease.DEFAULT_REPOSITORY,
                branch=lease.DEFAULT_BRANCH,
                path=lease.DEFAULT_PATH,
                resource=lease.DEFAULT_RESOURCE,
            )

    def test_public_state_is_sanitized_and_state_file_is_private(self) -> None:
        payload = lease.public_state(state_for(), content_sha="blob-1")
        self.assertNotIn("token", json.dumps(payload).lower())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lease.json"
            lease.atomic_write_json(path, payload, 0o600)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text()), payload)


class LeaseManagerTests(unittest.TestCase):
    def test_bootstrap_creates_dedicated_branch_from_repository_default(self) -> None:
        client = FakeClient()
        del client.refs[lease.DEFAULT_BRANCH]
        result = manager(client).bootstrap("")
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["baseBranch"], "main")
        self.assertEqual(client.refs[lease.DEFAULT_BRANCH], "d" * 40)

    def test_acquire_missing_file_uses_atomic_create(self) -> None:
        client = FakeClient()
        state, content_sha, _ = manager(client).acquire(
            mode="qualification",
            owner="execute-plans:run-2",
            ttl_seconds=300,
            wait_seconds=0,
            poll_seconds=0.01,
            expected_backend_sha="b" * 40,
            run_url="https://github.com/ajoe734/execute-plans/actions/runs/2",
        )
        self.assertEqual(client.put_expected_shas, [None])
        self.assertEqual(content_sha, "blob-1")
        self.assertEqual(state["expectedBackendSha"], "b" * 40)
        self.assertEqual(state["owner"], "execute-plans:run-2")

    def test_active_lease_is_busy_and_never_overwritten(self) -> None:
        client = FakeClient()
        client.state = state_for(owner="other-run")
        client.content_sha = "blob-existing"
        with self.assertRaisesRegex(lease.LeaseBusy, "other-run"):
            manager(client).acquire(
                mode="deployment",
                owner="pantheon:deploy-1",
                ttl_seconds=300,
                wait_seconds=0,
                poll_seconds=0.01,
            )
        self.assertEqual(client.put_expected_shas, [])

    def test_stale_takeover_uses_old_blob_sha(self) -> None:
        client = FakeClient()
        client.state = state_for(owner="stale", expires=NOW - timedelta(seconds=1))
        # Keep the document structurally valid while expired at server time.
        client.state["heartbeatAt"] = lease.utc_iso(NOW - timedelta(minutes=6))
        client.state["acquiredAt"] = lease.utc_iso(NOW - timedelta(minutes=7))
        client.content_sha = "blob-stale"
        state, _, _ = manager(client).acquire(
            mode="deployment",
            owner="pantheon:deploy-2",
            ttl_seconds=300,
            wait_seconds=0,
            poll_seconds=0.01,
        )
        self.assertEqual(client.put_expected_shas, ["blob-stale"])
        self.assertEqual(state["owner"], "pantheon:deploy-2")

    def test_acquire_retries_one_cas_conflict(self) -> None:
        client = FakeClient()
        client.put_conflicts = 1
        state, _, _ = manager(client).acquire(
            mode="qualification",
            owner="execute-plans:retry",
            ttl_seconds=300,
            wait_seconds=2,
            poll_seconds=0.01,
        )
        self.assertEqual(state["owner"], "execute-plans:retry")
        self.assertEqual(len(client.put_expected_shas), 2)

    def test_verify_emits_exact_active_identity(self) -> None:
        client = FakeClient()
        client.state = state_for()
        client.content_sha = "blob-current"
        result = manager(client).verify(
            lease.public_state(client.state, content_sha="blob-old"),
            max_heartbeat_age_seconds=120,
        )
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["verifiedAt"], lease.utc_iso(NOW))
        self.assertEqual(result["contentSha"], "blob-current")
        self.assertEqual(result["heartbeatAgeSeconds"], 0)

    def test_verify_rejects_every_acquisition_immutable_field_mutation(self) -> None:
        mutations = {
            "schemaVersion": 2,
            "repository": "ajoe734/other",
            "branch": "other-coordination",
            "path": ".pantheon/environment-leases/other.json",
            "leaseId": "22222222-2222-4222-8222-222222222222",
            "owner": "other-owner",
            "mode": "deployment",
            "resource": "other-resource",
            "acquiredAt": lease.utc_iso(NOW - timedelta(seconds=1)),
            "expectedBackendSha": "b" * 40,
            "runUrl": "https://github.com/ajoe734/execute-plans/actions/runs/2",
        }
        self.assertEqual(
            set(mutations), set(lease.ACQUISITION_IMMUTABLE_FIELDS)
        )
        original = state_for()
        local = lease.public_state(original, content_sha="blob-original")
        for key, changed in mutations.items():
            with self.subTest(key=key):
                client = FakeClient()
                client.state = copy.deepcopy(original)
                client.state[key] = changed
                client.content_sha = "blob-mutated"
                with self.assertRaisesRegex(
                    lease.LeaseLost, rf"immutable field {key} changed"
                ):
                    manager(client).verify(
                        local,
                        max_heartbeat_age_seconds=120,
                    )

    def test_verify_rejects_removed_optional_acquisition_identity(self) -> None:
        original = state_for()
        local = lease.public_state(original, content_sha="blob-original")
        for key in ("expectedBackendSha", "runUrl"):
            with self.subTest(key=key):
                client = FakeClient()
                client.state = copy.deepcopy(original)
                client.state.pop(key)
                client.content_sha = "blob-mutated"
                with self.assertRaisesRegex(
                    lease.LeaseLost, rf"immutable field {key} changed"
                ):
                    manager(client).verify(
                        local,
                        max_heartbeat_age_seconds=120,
                    )

    def test_verify_fails_closed_on_stale_heartbeat(self) -> None:
        client = FakeClient()
        client.state = state_for(heartbeat=NOW - timedelta(minutes=3), expires=NOW + timedelta(minutes=2))
        client.content_sha = "blob-current"
        with self.assertRaisesRegex(lease.LeaseLost, "heartbeat is stale"):
            manager(client).verify(
                lease.public_state(client.state, content_sha="blob-current"),
                max_heartbeat_age_seconds=120,
            )

    def test_initial_verify_retries_only_the_exact_expired_predecessor(self) -> None:
        client = FakeClient()
        predecessor = state_for(
            owner="execute-plans:previous",
            lease_id="22222222-2222-4222-8222-222222222222",
            heartbeat=NOW - timedelta(minutes=6),
            expires=NOW - timedelta(seconds=1),
        )
        predecessor_sha = "1" * 40
        client.state = copy.deepcopy(predecessor)
        client.content_sha = predecessor_sha
        acquired, content_sha, _ = manager(client).acquire(
            mode="deployment",
            owner="execute-plans:current",
            ttl_seconds=300,
            wait_seconds=0,
            poll_seconds=0.01,
            expected_backend_sha="b" * 40,
            run_url="https://github.com/ajoe734/pantheon/actions/runs/2",
        )
        local = lease.public_state(acquired, content_sha=content_sha)
        current = lease.RemoteContent(
            state=copy.deepcopy(client.state),
            content_sha=str(client.content_sha),
            server_now=client.now,
        )
        client.scripted_content = [
            lease.RemoteContent(
                state=predecessor,
                content_sha=predecessor_sha,
                server_now=client.now,
            ),
            current,
        ]

        result = manager(client).verify(
            local,
            max_heartbeat_age_seconds=120,
            initial_visibility_wait_seconds=0.1,
            initial_visibility_poll_seconds=0.001,
        )

        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["leaseId"], acquired["leaseId"])
        self.assertEqual(client.get_content_calls, 3)  # acquire + two verifies

    def test_initial_verify_fails_immediately_for_foreign_active_replacement(self) -> None:
        client = FakeClient()
        local_state = state_for(
            owner="execute-plans:current",
            mode="deployment",
            lease_id="33333333-3333-4333-8333-333333333333",
        )
        local_state["previousContentSha"] = "1" * 40
        local = lease.public_state(local_state, content_sha="2" * 40)
        client.state = state_for(
            owner="execute-plans:foreign",
            mode="deployment",
            lease_id="44444444-4444-4444-8444-444444444444",
            heartbeat=NOW + timedelta(seconds=1),
        )
        client.content_sha = "3" * 40

        with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
            manager(client).verify(
                local,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=10,
                initial_visibility_poll_seconds=1,
            )
        self.assertEqual(client.get_content_calls, 1)

    def test_initial_verify_times_out_if_exact_predecessor_remains_visible(self) -> None:
        client = FakeClient()
        local_state = state_for(
            owner="execute-plans:current",
            mode="deployment",
            lease_id="33333333-3333-4333-8333-333333333333",
            heartbeat=NOW,
        )
        local_state["previousContentSha"] = "1" * 40
        local = lease.public_state(local_state, content_sha="2" * 40)
        predecessor = state_for(
            owner="execute-plans:previous",
            mode="deployment",
            lease_id="22222222-2222-4222-8222-222222222222",
            heartbeat=NOW - timedelta(minutes=6),
            expires=NOW - timedelta(seconds=1),
        )
        client.scripted_content = [
            lease.RemoteContent(
                state=predecessor,
                content_sha="1" * 40,
                server_now=NOW,
            )
        ]

        with self.assertRaisesRegex(
            lease.LeaseLost, "bounded timeout"
        ):
            manager(client).verify(
                local,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=0.01,
                initial_visibility_poll_seconds=0.001,
            )
        self.assertGreater(client.get_content_calls, 1)

    def test_initial_verify_fails_immediately_for_wrong_predecessor_sha(self) -> None:
        client = FakeClient()
        local_state = state_for(
            owner="execute-plans:current",
            mode="deployment",
            lease_id="33333333-3333-4333-8333-333333333333",
        )
        local_state["previousContentSha"] = "1" * 40
        local = lease.public_state(local_state, content_sha="2" * 40)
        client.state = state_for(
            owner="execute-plans:previous",
            mode="deployment",
            lease_id="22222222-2222-4222-8222-222222222222",
            heartbeat=NOW - timedelta(minutes=6),
            expires=NOW - timedelta(seconds=1),
        )
        client.content_sha = "9" * 40

        with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
            manager(client).verify(
                local,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=10,
                initial_visibility_poll_seconds=1,
            )
        self.assertEqual(client.get_content_calls, 1)

    def test_initial_verify_fails_immediately_without_valid_predecessor_sha(self) -> None:
        for previous_content_sha in (None, "not-a-sha"):
            with self.subTest(previousContentSha=previous_content_sha):
                client = FakeClient()
                local_state = state_for(
                    owner="execute-plans:current",
                    mode="deployment",
                    lease_id="33333333-3333-4333-8333-333333333333",
                )
                local = lease.public_state(local_state, content_sha="2" * 40)
                if previous_content_sha is not None:
                    local["previousContentSha"] = previous_content_sha
                client.state = state_for(
                    owner="execute-plans:previous",
                    mode="deployment",
                    lease_id="22222222-2222-4222-8222-222222222222",
                    heartbeat=NOW - timedelta(minutes=6),
                    expires=NOW - timedelta(seconds=1),
                )
                client.content_sha = "1" * 40

                with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
                    manager(client).verify(
                        local,
                        max_heartbeat_age_seconds=120,
                        initial_visibility_wait_seconds=10,
                        initial_visibility_poll_seconds=1,
                    )
                self.assertEqual(client.get_content_calls, 1)

    def test_initial_verify_does_not_retry_predecessor_without_opt_in(self) -> None:
        client = FakeClient()
        local_state = state_for(
            owner="execute-plans:current",
            mode="deployment",
            lease_id="33333333-3333-4333-8333-333333333333",
        )
        local_state["previousContentSha"] = "1" * 40
        local = lease.public_state(local_state, content_sha="2" * 40)
        client.state = state_for(
            owner="execute-plans:previous",
            mode="deployment",
            lease_id="22222222-2222-4222-8222-222222222222",
            heartbeat=NOW - timedelta(minutes=6),
            expires=NOW - timedelta(seconds=1),
        )
        client.content_sha = "1" * 40

        with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
            manager(client).verify(local, max_heartbeat_age_seconds=120)
        self.assertEqual(client.get_content_calls, 1)

    def _acquire_fresh_create(self, client: FakeClient) -> tuple[dict, lease.RemoteContent]:
        acquired, content_sha, _ = manager(client).acquire(
            mode="deployment",
            owner="pantheon:current",
            ttl_seconds=300,
            wait_seconds=0,
            poll_seconds=0.01,
            expected_backend_sha="b" * 40,
            run_url="https://github.com/ajoe734/pantheon/actions/runs/2",
        )
        self.assertEqual(client.put_expected_shas, [None])
        current = lease.RemoteContent(
            state=copy.deepcopy(client.state),
            content_sha=str(client.content_sha),
            server_now=client.now,
        )
        return lease.public_state(acquired, content_sha=content_sha), current

    def test_initial_verify_retries_missing_lease_then_accepts_exact_acquisition(self) -> None:
        client = FakeClient()
        local, current = self._acquire_fresh_create(client)
        client.scripted_content = [None, None, current]

        result = manager(client).verify(
            local,
            max_heartbeat_age_seconds=120,
            initial_visibility_wait_seconds=0.5,
            initial_visibility_poll_seconds=0.001,
        )

        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["leaseId"], local["leaseId"])
        self.assertEqual(result["owner"], "pantheon:current")
        self.assertEqual(client.get_content_calls, 4)  # acquire + 404, 404, match

    def test_initial_verify_missing_until_deadline_is_lease_lost(self) -> None:
        client = FakeClient()
        local, _ = self._acquire_fresh_create(client)
        client.scripted_content = [None]

        with self.assertRaisesRegex(
            lease.LeaseLost,
            r"initial lease visibility remained missing \(404\) until the bounded timeout",
        ) as ctx:
            manager(client).verify(
                local,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=0.01,
                initial_visibility_poll_seconds=0.001,
            )
        self.assertNotIsInstance(ctx.exception, lease.InitialLeaseVisibilityPending)
        self.assertGreater(client.get_content_calls, 2)

    def test_missing_lease_outside_initial_window_is_lost_immediately(self) -> None:
        client = FakeClient()
        local, _ = self._acquire_fresh_create(client)
        client.state = None
        client.content_sha = None
        calls_after_acquire = client.get_content_calls

        with self.assertRaisesRegex(lease.LeaseLost, "lease is missing$") as ctx:
            manager(client).heartbeat(local, ttl_seconds=300)
        self.assertNotIsInstance(ctx.exception, lease.InitialLeaseVisibilityPending)
        self.assertEqual(client.get_content_calls, calls_after_acquire + 1)
        self.assertEqual(client.put_expected_shas, [None])

        with self.assertRaisesRegex(lease.LeaseLost, "lease is missing$") as ctx:
            manager(client).verify(local, max_heartbeat_age_seconds=120)
        self.assertNotIsInstance(ctx.exception, lease.InitialLeaseVisibilityPending)
        self.assertEqual(client.get_content_calls, calls_after_acquire + 2)

    def test_initial_verify_missing_then_foreign_owner_is_lost(self) -> None:
        client = FakeClient()
        local, _ = self._acquire_fresh_create(client)
        foreign = lease.RemoteContent(
            state=state_for(
                owner="execute-plans:foreign",
                mode="deployment",
                lease_id="44444444-4444-4444-8444-444444444444",
            ),
            content_sha="3" * 40,
            server_now=NOW,
        )
        client.scripted_content = [None, foreign]

        with self.assertRaisesRegex(lease.LeaseLost, "immutable field .* changed") as ctx:
            manager(client).verify(
                local,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=10,
                initial_visibility_poll_seconds=0.001,
            )
        self.assertNotIsInstance(ctx.exception, lease.InitialLeaseVisibilityPending)
        self.assertEqual(client.get_content_calls, 3)  # acquire + 404 + foreign

    def test_initial_visibility_bounds_fail_closed(self) -> None:
        client = FakeClient()
        local = lease.public_state(state_for(), content_sha="blob-current")

        invalid_args = (
            {
                "initial_visibility_wait_seconds": -0.1,
                "initial_visibility_poll_seconds": 1,
                "message": "wait-seconds must be between 0 and 30",
            },
            {
                "initial_visibility_wait_seconds": 31,
                "initial_visibility_poll_seconds": 1,
                "message": "wait-seconds must be between 0 and 30",
            },
            {
                "initial_visibility_wait_seconds": 1,
                "initial_visibility_poll_seconds": 0,
                "message": "poll-seconds must be greater than 0 and at most 5",
            },
            {
                "initial_visibility_wait_seconds": 1,
                "initial_visibility_poll_seconds": 6,
                "message": "poll-seconds must be greater than 0 and at most 5",
            },
        )
        for case in invalid_args:
            with self.subTest(case=case):
                with self.assertRaisesRegex(lease.LeaseError, case["message"]):
                    manager(client).verify(
                        local,
                        max_heartbeat_age_seconds=120,
                        initial_visibility_wait_seconds=case[
                            "initial_visibility_wait_seconds"
                        ],
                        initial_visibility_poll_seconds=case[
                            "initial_visibility_poll_seconds"
                        ],
                    )
                self.assertEqual(client.get_content_calls, 0)

    def test_heartbeat_renews_with_current_blob_sha(self) -> None:
        client = FakeClient()
        client.state = state_for()
        client.content_sha = "blob-current"
        client.now = NOW + timedelta(minutes=1)
        local = lease.public_state(client.state, content_sha="blob-current")
        renewed, content_sha, _ = manager(client).heartbeat(local, ttl_seconds=300)
        self.assertEqual(client.put_expected_shas, ["blob-current"])
        self.assertEqual(content_sha, "blob-1")
        self.assertEqual(renewed["heartbeatAt"], lease.utc_iso(client.now))
        self.assertEqual(
            renewed["expiresAt"], lease.utc_iso(client.now + timedelta(minutes=5))
        )

    def test_heartbeat_and_release_refuse_replacement_owner(self) -> None:
        client = FakeClient()
        original = state_for()
        local = lease.public_state(original, content_sha="blob-original")
        client.state = state_for(
            owner="replacement",
            mode="deployment",
            lease_id="22222222-2222-4222-8222-222222222222",
        )
        client.content_sha = "blob-replacement"
        with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
            manager(client).heartbeat(local, ttl_seconds=300)
        with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
            manager(client).release(local)
        self.assertFalse(client.deleted)

    def test_release_retries_cas_without_deleting_a_different_lease(self) -> None:
        client = FakeClient()
        client.state = state_for()
        client.content_sha = "blob-current"
        client.delete_conflicts = 1
        local = lease.public_state(client.state, content_sha="blob-current")
        result = manager(client).release(local)
        self.assertEqual(result["status"], "released")
        self.assertTrue(client.deleted)

    def test_heartbeat_loop_retries_transient_errors_while_lease_unexpired(self) -> None:
        import subprocess
        import sys
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            failure_file = root / "failure.json"
            shutdown_file = root / "shutdown.json"
            identity_file = root / "identity.json"
            flaky_marker = root / "flaky-count.txt"
            flaky_marker.write_text("0\n", encoding="utf-8")

            now = datetime.now(timezone.utc)
            local_payload = lease.public_state(
                state_for(heartbeat=now, expires=now + timedelta(minutes=5)), content_sha="blob-1"
            )
            lease.atomic_write_json(state_file, local_payload, 0o600)

            # Test script that runs heartbeat-loop with a manager that fails on attempt 1, then succeeds
            script = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(REPO_ROOT / "scripts")!r})
sys.path.insert(0, {str(REPO_ROOT)!r})
import dev_environment_lease as lease
from scripts.test_dev_environment_lease import FakeClient, state_for, manager
from datetime import datetime, timedelta, timezone
import argparse

now = datetime.fromisoformat({now.isoformat()!r})
client = FakeClient()
client.now = now
client.state = state_for(heartbeat=now, expires=now + timedelta(minutes=5))
client.content_sha = "blob-1"
mgr = manager(client)

marker = Path({str(flaky_marker)!r})
original_put = client.put_content

def flaky_put(*args, **kwargs):
    count = int(marker.read_text().strip() or "0") + 1
    marker.write_text(f"{{count}}\\n")
    if count == 1:
        raise lease.GitHubApiError(500, "Simulated 500")
    if count == 2:
        raise lease.GitHubTransportError("Simulated PUT transport timeout")
    return original_put(*args, **kwargs)

client.put_content = flaky_put

args = argparse.Namespace(
    command="heartbeat-loop",
    owner_pid=lease.os.getppid(),
    interval_seconds=1,
    ttl_seconds=300,
    parent_pid=0,
    state_file={str(state_file)!r},
    failure_json_out={str(failure_file)!r},
    shutdown_json_out={str(shutdown_file)!r},
    identity_json_out={str(identity_file)!r},
    token_stdin=False,
)

raise SystemExit(lease.heartbeat_loop(args, mgr))
"""
            sub = subprocess.Popen(
                [sys.executable, "-c", script],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if int(flaky_marker.read_text().strip() or "0") >= 3:
                        break
                    time.sleep(0.1)
                sub.send_signal(signal.SIGTERM)
                _stdout, stderr = sub.communicate(timeout=5)
            finally:
                if sub.poll() is None:
                    sub.kill()
                    sub.communicate(timeout=3)

            self.assertEqual(sub.returncode, 0, stderr)
            self.assertFalse(failure_file.exists())
            self.assertTrue(shutdown_file.exists())
            self.assertGreaterEqual(int(flaky_marker.read_text().strip()), 3)

    def test_heartbeat_loop_fails_immediately_on_lease_lost(self) -> None:
        import argparse

        client = FakeClient()
        client.state = state_for()
        client.content_sha = "blob-1"
        mgr = manager(client)

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            failure_file = Path(tmp) / "failure.json"
            shutdown_file = Path(tmp) / "shutdown.json"
            identity_file = Path(tmp) / "identity.json"

            local_payload = lease.public_state(client.state, content_sha="blob-1")
            lease.atomic_write_json(state_file, local_payload, 0o600)

            def lost_heartbeat(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], str, datetime]:
                raise lease.LeaseLost("lease expired or stolen")

            mgr.heartbeat = lost_heartbeat  # type: ignore[assignment]

            args = argparse.Namespace(
                command="heartbeat-loop",
                owner_pid=os.getppid(),
                interval_seconds=1,
                ttl_seconds=300,
                parent_pid=0,
                state_file=str(state_file),
                failure_json_out=str(failure_file),
                shutdown_json_out=str(shutdown_file),
                identity_json_out=str(identity_file),
                token_stdin=False,
            )

            ret = lease.heartbeat_loop(args, mgr)
            self.assertEqual(ret, 75)
            self.assertTrue(failure_file.exists())
            failure = json.loads(failure_file.read_text(encoding="utf-8"))
            self.assertEqual(failure["status"], "lost")


class RateLimitHandlingTests(unittest.TestCase):
    def setUp(self):
        jitter = mock.patch.object(lease.random, "uniform", return_value=2.0)
        jitter.start()
        self.addCleanup(jitter.stop)

    def test_secondary_limit_on_acquisition_put_rereads_remote_cas_before_restore(self):
        client = FakeClient()
        client.state = state_for(heartbeat=NOW - timedelta(seconds=400))
        client.content_sha = "a" * 40
        original_put = client.put_content
        attempted_shas = []
        def limited_once(*args, **kwargs):
            attempted_shas.append(kwargs["expected_sha"])
            if len(attempted_shas) == 1:
                raise lease.GitHubRateLimitError(429, "secondary rate limit",
                                               retry_after_seconds=42, server_now=client.now)
            return original_put(*args, **kwargs)
        client.put_content = limited_once
        def reset(seconds):
            client.now += timedelta(seconds=seconds)
            client.content_sha = "b" * 40
        client.sleep = reset
        mgr = manager(client)
        state, sha, _ = mgr.acquire(mode="deployment", owner="deploy:rollback",
                                   ttl_seconds=300, wait_seconds=3900, poll_seconds=5)
        verified = mgr.verify(lease.public_state(state, content_sha=sha), max_heartbeat_age_seconds=120)
        restore = mock.Mock()
        # Restore may only be called with the verified, freshly acquired ID.
        if verified["status"] == "verified":
            restore(verified["leaseId"])
        self.assertEqual(attempted_shas, ["a" * 40, "b" * 40])
        restore.assert_called_once_with(state["leaseId"])
        self.assertEqual(state["previousContentSha"], "b" * 40)

    def test_permission_denials_never_wait_or_authorize_quota_acquire_or_verify(self):
        for status in (401, 403):
            for phase in ("quota", "acquire", "verify"):
                with self.subTest(status=status, phase=phase):
                    client = FakeClient()
                    client.state = state_for(owner="deploy:rollback")
                    client.content_sha = "a" * 40
                    denied = lease.classify_github_http_error(status, "Permission denied")
                    mgr = manager(client)
                    if phase == "quota":
                        client.get_rate_limit = mock.Mock(side_effect=denied)
                        call = lambda: mgr.wait_for_core_quota()
                    elif phase == "acquire":
                        client.get_ref = mock.Mock(side_effect=denied)
                        call = lambda: mgr.acquire(mode="deployment", owner="deploy:rollback",
                                                  ttl_seconds=300, wait_seconds=3900, poll_seconds=5)
                    else:
                        client.get_content = mock.Mock(side_effect=denied)
                        call = lambda: mgr.verify(client.state, max_heartbeat_age_seconds=120,
                                                 rate_limit_wait_seconds=3900)
                    with mock.patch.object(mgr, "_sleep") as sleep:
                        with self.assertRaises(lease.GitHubApiError):
                            call()
                    sleep.assert_not_called()
                    self.assertEqual(client.put_expected_shas, [])

    def test_guard_verification_does_not_wait_or_reacquire_for_rollback_owner(self):
        client = FakeClient()
        local = state_for(owner="deploy:rollback")
        client.get_content = mock.Mock(side_effect=lease.GitHubRateLimitError(
            429, "secondary rate limit", retry_after_seconds=60, server_now=NOW))
        mgr = manager(client)
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(mgr, "_sleep") as sleep:
            with self.assertRaises(lease.GitHubRateLimitError):
                mgr.verify(local, max_heartbeat_age_seconds=120)
        sleep.assert_not_called()
        self.assertEqual(client.put_expected_shas, [])

    def test_verification_after_reset_does_not_reacquire_a_foreign_lease(self):
        client = FakeClient()
        local = state_for(owner="deploy:rollback")
        foreign = state_for(owner="foreign", lease_id="22222222-2222-4222-8222-222222222222")
        client.get_content = mock.Mock(side_effect=[
            lease.GitHubRateLimitError(429, "secondary rate limit", retry_after_seconds=10, server_now=NOW),
            lease.RemoteContent(state=foreign, content_sha="f" * 40, server_now=NOW),
        ])
        mgr = manager(client)
        with mock.patch.object(mgr, "_sleep") as sleep:
            with self.assertRaises(lease.LeaseLost):
                mgr.verify(local, max_heartbeat_age_seconds=120, rate_limit_wait_seconds=3900)
        sleep.assert_called_once()
        self.assertEqual(client.put_expected_shas, [])

    def test_http_transport_preserves_rate_limit_headers(self):
        for status, headers in ((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW.timestamp()) + 120)}),
                                (429, {"Retry-After": "42"})):
            with self.subTest(status=status):
                headers["Date"] = "Mon, 13 Jul 2026 16:30:00 GMT"
                error = urllib.error.HTTPError("https://api.github.com/test", status, "rate limit", headers,
                                              io.BytesIO(b'{"message":"API rate limit exceeded"}'))
                client = lease.GitHubClient("fixture-token")
                with mock.patch.object(lease.urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(lease.GitHubRateLimitError) as caught:
                        client._request("GET", "/test", allowed=(200,))
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.server_now, NOW)

    def test_classify_primary_403_secondary_429_and_plain_auth_denial(self) -> None:
        reset_time = datetime(2026, 11, 14, 7, 58, 56, tzinfo=timezone.utc)
        server_now = datetime(2026, 11, 14, 7, 50, 54, tzinfo=timezone.utc)

        primary_err = lease.classify_github_http_error(
            403,
            "API rate limit exceeded for user ID 169176954.",
            '{"message":"API rate limit exceeded for user ID 169176954."}',
            {
                "Date": "Sat, 14 Nov 2026 07:50:54 GMT",
                "X-RateLimit-Limit": "5000",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(reset_time.timestamp())),
            },
        )
        self.assertIsInstance(primary_err, lease.GitHubRateLimitError)
        assert isinstance(primary_err, lease.GitHubRateLimitError)
        self.assertTrue(lease.is_rate_limit_error(primary_err))
        self.assertFalse(lease.is_transient_error(primary_err))
        self.assertEqual(primary_err.reason, "rate_limited")
        self.assertEqual(primary_err.rate_limit_kind, "primary")
        self.assertEqual(primary_err.remaining, 0)
        self.assertEqual(primary_err.reset_at, reset_time)
        self.assertEqual(primary_err.server_now, server_now)

        secondary_429 = lease.classify_github_http_error(
            429,
            "You have exceeded a secondary rate limit. Please wait a few minutes before you try again.",
            '{"message":"You have exceeded a secondary rate limit."}',
            {
                "Date": "Sat, 14 Nov 2026 07:50:54 GMT",
                "Retry-After": "42",
            },
        )
        self.assertIsInstance(secondary_429, lease.GitHubRateLimitError)
        assert isinstance(secondary_429, lease.GitHubRateLimitError)
        self.assertTrue(lease.is_rate_limit_error(secondary_429))
        self.assertFalse(lease.is_transient_error(secondary_429))
        self.assertEqual(secondary_429.reason, "rate_limited")
        self.assertEqual(secondary_429.rate_limit_kind, "secondary")
        self.assertEqual(secondary_429.retry_after_seconds, 42.0)

        secondary_403_retry_after = lease.classify_github_http_error(
            403,
            "Forbidden",
            '{"message":"Forbidden"}',
            {
                "Date": "Sat, 14 Nov 2026 07:50:54 GMT",
                "X-RateLimit-Remaining": "4200",
                "Retry-After": "30",
            },
        )
        self.assertIsInstance(secondary_403_retry_after, lease.GitHubRateLimitError)
        assert isinstance(secondary_403_retry_after, lease.GitHubRateLimitError)
        self.assertEqual(secondary_403_retry_after.rate_limit_kind, "secondary")
        self.assertEqual(secondary_403_retry_after.retry_after_seconds, 30.0)

        for status, msg, headers in (
            (
                401,
                "Bad credentials",
                {"Date": "Sat, 14 Nov 2026 07:50:54 GMT"},
            ),
            (
                403,
                "Resource not accessible by integration",
                {
                    "Date": "Sat, 14 Nov 2026 07:50:54 GMT",
                    "X-RateLimit-Remaining": "4912",
                    "X-RateLimit-Reset": str(int(reset_time.timestamp())),
                },
            ),
            (
                404,
                "Not Found",
                {"Date": "Sat, 14 Nov 2026 07:50:54 GMT"},
            ),
            (
                409,
                "Conflict",
                {"Date": "Sat, 14 Nov 2026 07:50:54 GMT"},
            ),
            (
                422,
                "Unprocessable Entity",
                {"Date": "Sat, 14 Nov 2026 07:50:54 GMT"},
            ),
        ):
            with self.subTest(status=status, msg=msg):
                plain_err = lease.classify_github_http_error(
                    status,
                    msg,
                    json.dumps({"message": msg}),
                    headers,
                )
                self.assertIsInstance(plain_err, lease.GitHubApiError)
                self.assertNotIsInstance(plain_err, lease.GitHubRateLimitError)
                self.assertFalse(lease.is_rate_limit_error(plain_err))
                self.assertFalse(lease.is_transient_error(plain_err))

    def test_root_43569948128_heartbeat_rate_limit_loss_then_compensation_waits_and_restores_with_fresh_cas(
        self,
    ) -> None:
        # Root 43569948128 timeline on 2026-11-14:
        # - 07:49:54Z: last verified heartbeat (expiresAt 07:54:54Z, freshness deadline 07:51:54Z)
        # - 07:50:54Z: heartbeat renewal hits 403 API rate limit exceeded (reset at 07:58:56Z, 482s away > 60s remaining freshness)
        # - 07:54:04Z: compensation rollback lease acquisition hits the same 403 rate limit until 07:58:56Z
        hb_at = datetime(2026, 11, 14, 7, 49, 54, tzinfo=timezone.utc)
        exp_at = datetime(2026, 11, 14, 7, 54, 54, tzinfo=timezone.utc)
        fail_at = datetime(2026, 11, 14, 7, 50, 54, tzinfo=timezone.utc)
        comp_start = datetime(2026, 11, 14, 7, 54, 4, tzinfo=timezone.utc)
        reset_at = datetime(2026, 11, 14, 7, 58, 56, tzinfo=timezone.utc)

        deploy_active_sha = "1" * 40
        client = FakeClient()
        client.now = fail_at
        client.state = state_for(
            owner="pantheon:deploy-43569948128",
            mode="deployment",
            heartbeat=hb_at,
            expires=exp_at,
        )
        client.content_sha = deploy_active_sha
        mgr = manager(client)

        rate_limit_403 = lease.GitHubRateLimitError(
            403,
            "API rate limit exceeded for user ID 169176954.",
            '{"message":"API rate limit exceeded for user ID 169176954."}',
            rate_limit_kind="primary",
            remaining=0,
            reset_at=reset_at,
            server_now=fail_at,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            failure_file = root / "failure.json"
            rollback_state_file = root / "rollback-state.json"
            lease.atomic_write_json(
                state_file,
                lease.public_state(client.state, content_sha=deploy_active_sha),
                0o600,
            )

            # Phase 1: At 07:50:54Z, heartbeat renewal hits 403 primary rate limit.
            # Remaining verified freshness is 60s (until 07:51:54Z), while reset is 482s away (07:58:56Z).
            # Heartbeat must NOT wait past verified freshness; it immediately reports lost with reason="rate_limited".
            original_get_content = client.get_content
            client.get_content = mock.MagicMock(side_effect=rate_limit_403)  # type: ignore[method-assign]

            hb_args = lease.build_parser().parse_args(
                [
                    "heartbeat-loop",
                    "--owner-pid", str(os.getppid()),
                    "--state-file",
                    str(state_file),
                    "--interval-seconds",
                    "60",
                    "--failure-json-out",
                    str(failure_file),
                ]
            )
            with mock.patch.object(lease.signal, "signal"), mock.patch.object(
                lease.time, "sleep"
            ) as hb_sleep:
                hb_exit = lease.heartbeat_loop(hb_args, mgr)

            self.assertEqual(hb_exit, 75)
            # Only the normal 60s interval sleep occurred before the single rate-limited renewal attempt.
            self.assertEqual(sum(call.args[0] for call in hb_sleep.call_args_list), 60.0)
            failure_payload = json.loads(failure_file.read_text(encoding="utf-8"))
            self.assertEqual(failure_payload["status"], "lost")
            self.assertEqual(failure_payload["reason"], "rate_limited")
            self.assertEqual(failure_payload["rateLimitKind"], "primary")
            self.assertEqual(failure_payload["rateLimitResetAt"], "2026-11-14T07:58:56Z")

            # Phase 2: At 07:54:04Z, compensation runs rollback lease acquire + verify.
            # While client.now < reset_at (07:58:56Z), GitHub returns 403 rate limit.
            # When compensation sleeps, clock advances past 07:58:56Z (and past predecessor expiresAt 07:54:54Z).
            client.now = comp_start
            slept_intervals: list[float] = []

            def advance_clock(seconds: float) -> None:
                slept_intervals.append(seconds)
                client.now = client.now + timedelta(seconds=seconds)

            client.sleep = advance_clock  # type: ignore[attr-defined]

            def rate_limited_get_ref(repository: str, branch: str):
                if client.now < reset_at:
                    raise lease.GitHubRateLimitError(
                        403,
                        "API rate limit exceeded for user ID 169176954.",
                        rate_limit_kind="primary",
                        remaining=0,
                        reset_at=reset_at,
                        server_now=client.now,
                    )
                return client.refs.get(branch), client.now

            def rate_limited_get_content(repository: str, branch: str, path: str):
                if client.now < reset_at:
                    raise lease.GitHubRateLimitError(
                        403,
                        "API rate limit exceeded for user ID 169176954.",
                        rate_limit_kind="primary",
                        remaining=0,
                        reset_at=reset_at,
                        server_now=client.now,
                    )
                return original_get_content(repository, branch, path)

            client.get_ref = rate_limited_get_ref  # type: ignore[method-assign]
            client.get_content = rate_limited_get_content  # type: ignore[method-assign]

            comp_mgr = manager(client)
            acquired_state, acquired_sha, written_at = comp_mgr.acquire(
                mode="deployment",
                owner="pantheon:deploy-43569948128:rollback",
                ttl_seconds=300,
                wait_seconds=3900,
                poll_seconds=5.0,
                expected_backend_sha="b" * 40,
                run_url="https://github.com/ajoe734/pantheon/actions/runs/43569948128",
            )
            # Wait was 292s (07:54:04Z -> 07:58:56Z) + 2s bounded jitter = 294s.
            self.assertEqual(slept_intervals, [294.0])
            self.assertEqual(client.now, datetime(2026, 11, 14, 7, 58, 58, tzinfo=timezone.utc))
            self.assertEqual(written_at, datetime(2026, 11, 14, 7, 58, 58, tzinfo=timezone.utc))
            # Fresh CAS replaced the expired predecessor deploy_active_sha with a fresh leaseId.
            self.assertEqual(client.put_expected_shas, [deploy_active_sha])
            self.assertEqual(acquired_state["previousContentSha"], deploy_active_sha)
            self.assertNotEqual(acquired_state["leaseId"], "11111111-1111-4111-8111-111111111111")
            self.assertEqual(acquired_state["owner"], "pantheon:deploy-43569948128:rollback")

            local_rollback = lease.public_state(acquired_state, content_sha=acquired_sha)
            lease.atomic_write_json(rollback_state_file, local_rollback, 0o600)

            verified = comp_mgr.verify(
                local_rollback,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=15.0,
                initial_visibility_poll_seconds=1.0,
                state_file=str(rollback_state_file),
            )
            self.assertEqual(verified["status"], "verified")
            self.assertEqual(verified["owner"], "pantheon:deploy-43569948128:rollback")
            self.assertEqual(verified["leaseId"], acquired_state["leaseId"])

    def test_heartbeat_retries_short_secondary_rate_limit_only_within_verified_freshness(
        self,
    ) -> None:
        client = FakeClient()
        # 50s of verified freshness remaining (heartbeat 70s ago, max freshness 120s).
        hb_at = NOW - timedelta(seconds=70)
        exp_at = NOW + timedelta(seconds=230)
        client.state = state_for(heartbeat=hb_at, expires=exp_at)
        client.content_sha = "blob-initial"
        mgr = manager(client)

        original_put = client.put_content
        put_attempts = 0

        def rate_limited_then_ok_put(*args, **kwargs):
            nonlocal put_attempts
            put_attempts += 1
            if put_attempts == 1:
                raise lease.GitHubRateLimitError(
                    429,
                    "You have exceeded a secondary rate limit.",
                    rate_limit_kind="secondary",
                    retry_after_seconds=10.0,
                    server_now=client.now,
                )
            res = original_put(*args, **kwargs)
            self.stop_loop()
            return res

        client.put_content = rate_limited_then_ok_put  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            failure_file = root / "failure.json"
            lease.atomic_write_json(
                state_file,
                lease.public_state(client.state, content_sha="blob-initial"),
                0o600,
            )
            args = lease.build_parser().parse_args(
                [
                    "heartbeat-loop",
                    "--owner-pid", str(os.getppid()),
                    "--state-file",
                    str(state_file),
                    "--interval-seconds",
                    "60",
                    "--failure-json-out",
                    str(failure_file),
                ]
            )
            handlers = {}
            self.stop_loop = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            with mock.patch.object(
                lease.signal,
                "signal",
                side_effect=lambda sig, handler: handlers.update({sig: handler}),
            ), mock.patch.object(lease.time, "sleep") as sleep_mock:
                rc = lease.heartbeat_loop(args, mgr)

            self.assertEqual(rc, 0)
            self.assertFalse(failure_file.exists())
            # 60s initial interval + (10s retry-after + 2s jitter) = 72s
            self.assertAlmostEqual(
                sum(call.args[0] for call in sleep_mock.call_args_list), 72.0
            )
            saved = lease.read_json_file(state_file, "state")
            self.assertEqual(saved["contentSha"], "blob-1")

    def test_compensation_verify_waits_for_rate_limit_and_reacquires_fresh_lease_when_ttl_expired(
        self,
    ) -> None:
        client = FakeClient()
        client.now = datetime(2026, 11, 14, 8, 0, 0, tzinfo=timezone.utc)
        mgr = manager(client)

        initial_state, _, _ = mgr.acquire(
            mode="deployment",
            owner="pantheon:deploy-99:rollback",
            ttl_seconds=300,
            wait_seconds=60,
            poll_seconds=5.0,
            expected_backend_sha="a" * 40,
        )
        initial_sha = "2" * 40
        client.content_sha = initial_sha
        # During initial verify, GitHub rate-limits for 400s (longer than the 300s TTL).
        reset_at = client.now + timedelta(seconds=400)
        original_get_content = client.get_content
        verify_get_calls = 0

        def get_content_rate_limited_once(repository: str, branch: str, path: str):
            nonlocal verify_get_calls
            verify_get_calls += 1
            if verify_get_calls == 1:
                raise lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=reset_at,
                    server_now=client.now,
                )
            return original_get_content(repository, branch, path)

        client.get_content = get_content_rate_limited_once  # type: ignore[method-assign]
        slept: list[float] = []

        def advance_clock(seconds: float) -> None:
            slept.append(seconds)
            client.now = client.now + timedelta(seconds=seconds)

        client.sleep = advance_clock  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "rollback-state.json"
            local_state = lease.public_state(initial_state, content_sha=initial_sha)
            lease.atomic_write_json(state_file, local_state, 0o600)

            verified = mgr.verify(
                local_state,
                max_heartbeat_age_seconds=120,
                initial_visibility_wait_seconds=15.0,
                initial_visibility_poll_seconds=1.0,
                rate_limit_wait_seconds=3900.0,
                ttl_seconds=300,
                state_file=str(state_file),
            )
            self.assertEqual(slept, [402.0])
            self.assertEqual(verified["status"], "verified")
            # Re-acquired a fresh lease with a new leaseId and fresh CAS after waiting out the 400s reset.
            self.assertNotEqual(verified["leaseId"], initial_state["leaseId"])
            self.assertEqual(client.put_expected_shas, [None, initial_sha])
            persisted = lease.read_json_file(state_file, "rollback state")
            self.assertEqual(persisted["leaseId"], verified["leaseId"])
            self.assertEqual(local_state["leaseId"], verified["leaseId"])

    def test_reset_beyond_budget_fails_with_rate_limited_rollback_pending_exit_79(
        self,
    ) -> None:
        client = FakeClient()
        client.now = datetime(2026, 11, 14, 7, 54, 4, tzinfo=timezone.utc)
        # Reset is 4000s in the future, exceeding the 3900s compensation budget.
        reset_beyond = client.now + timedelta(seconds=4000)

        def always_rate_limited(*args, **kwargs):
            raise lease.GitHubRateLimitError(
                403,
                "API rate limit exceeded for user ID 169176954.",
                rate_limit_kind="primary",
                remaining=0,
                reset_at=reset_beyond,
                server_now=client.now,
            )

        client.get_ref = always_rate_limited  # type: ignore[method-assign]
        mgr = manager(client)

        with self.assertRaises(lease.RateLimitedRollbackPending) as ctx:
            mgr.acquire(
                mode="deployment",
                owner="pantheon:deploy-43569948128:rollback",
                ttl_seconds=300,
                wait_seconds=3900,
                poll_seconds=5.0,
            )
        self.assertIn("rate_limited_rollback_pending", str(ctx.exception))

        # Verify main() translates RateLimitedRollbackPending to exit code 79 and explicit reason on stderr.
        stderr_buf = io.StringIO()
        with mock.patch.object(
            lease, "run", side_effect=ctx.exception
        ), mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as exit_ctx:
                lease.main()
        self.assertEqual(
            exit_ctx.exception.code, lease.RATE_LIMITED_ROLLBACK_PENDING_EXIT_CODE
        )
        self.assertEqual(exit_ctx.exception.code, 79)
        self.assertIn(
            "environment lease rate_limited_rollback_pending:",
            stderr_buf.getvalue(),
        )

    def test_wait_for_core_quota_waits_when_below_default_1500_and_never_fails(
        self,
    ) -> None:
        client = FakeClient()
        client.now = datetime(2026, 11, 14, 7, 45, 0, tzinfo=timezone.utc)
        reset_at = datetime(2026, 11, 14, 7, 58, 56, tzinfo=timezone.utc)
        slept: list[float] = []

        def advance_clock(seconds: float) -> None:
            slept.append(seconds)
            client.now = client.now + timedelta(seconds=seconds)

        client.sleep = advance_clock  # type: ignore[attr-defined]
        calls = 0

        def fake_get_rate_limit() -> dict:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "limit": 5000,
                    "remaining": 842,
                    "resetEpoch": int(reset_at.timestamp()),
                    "resetAt": reset_at,
                    "serverNow": client.now,
                }
            return {
                "limit": 5000,
                "remaining": 5000,
                "resetEpoch": int((client.now + timedelta(hours=1)).timestamp()),
                "resetAt": client.now + timedelta(hours=1),
                "serverNow": client.now,
            }

        client.get_rate_limit = fake_get_rate_limit  # type: ignore[attr-defined]
        mgr = manager(client)

        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            result = mgr.wait_for_core_quota()

        self.assertEqual(result["status"], "quota_ready")
        self.assertEqual(result["minRemaining"], 1500)
        self.assertEqual(result["remaining"], 5000)
        self.assertEqual(result["attempts"], 2)
        # 836s until 07:58:56Z + 2s jitter = 838s
        self.assertEqual(slept, [838.0])
        logs = [
            json.loads(line)
            for line in stderr_buf.getvalue().strip().splitlines()
            if line.strip()
        ]
        statuses = [entry["status"] for entry in logs]
        self.assertEqual(
            statuses,
            ["quota_observed", "quota_waiting", "quota_observed"],
        )
        self.assertEqual(logs[0]["remaining"], 842)
        self.assertEqual(logs[1]["waitSeconds"], 838.0)
        self.assertEqual(logs[2]["remaining"], 5000)


class HeartbeatQuotaWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        jitter = mock.patch.object(lease.random, "uniform", return_value=2.0)
        jitter.start()
        self.addCleanup(jitter.stop)

    @staticmethod
    def _mock_http_response(
        status: int,
        payload: dict,
        headers: dict[str, str],
    ) -> mock.MagicMock:
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.headers = headers
        response.read.return_value = json.dumps(payload).encode("utf-8")
        return response

    def test_root_52003185391_quota_recovery_preserves_expiry_for_verify(self) -> None:
        # The verify log shows the 403, not its reset header. Model reset as
        # the observed extended expiry minus the 120s buffer.
        reset = datetime(2026, 12, 26, 20, 49, 12, tzinfo=timezone.utc)
        client = FakeClient()
        client.state = state_for(
            mode="deployment",
            owner="pantheon:ajoe734/pantheon:52003185391:1",
            heartbeat=reset.replace(minute=38, second=30),
        )
        client.content_sha = "initial"
        mgr = manager(client)
        local = lease.public_state(client.state, content_sha=client.content_sha)
        for minute, second, remaining in [(39, 31, 1499), (40, 33, 1501), (41, 35, 1501)]:
            client.now = reset.replace(minute=minute, second=second)
            client.scripted_content = [
                lease.RemoteContent(
                    state=client.state,
                    content_sha=client.content_sha,
                    server_now=client.now,
                    rate_limit_remaining=remaining,
                    rate_limit_reset_at=reset,
                )
            ]
            renewed, sha, _ = mgr.heartbeat(local, ttl_seconds=300, min_remaining_quota=1500)
            local = lease.public_state(renewed, content_sha=sha)
            with self.subTest(heartbeat=local["heartbeatAt"]):
                self.assertEqual(local["expiresAt"], "2026-12-26T20:51:12Z")

        client.scripted_content.clear()
        client.now = reset.replace(minute=42, second=26)
        quota = lease.GitHubRateLimitError(
            403, "API rate limit exceeded", rate_limit_kind="primary",
            remaining=0, reset_at=reset, server_now=client.now,
        )

        def advance(seconds: float) -> None:
            client.now += timedelta(seconds=seconds)
            client.content_sha = "fresh-after-reset"

        with mock.patch.object(
            client, "get_content", wraps=client.get_content, side_effect=[quota, mock.DEFAULT]
        ), mock.patch.object(client, "sleep", create=True, side_effect=advance) as sleep:
            verified = mgr.verify(local, max_heartbeat_age_seconds=120)
        sleep.assert_called_once_with(408.0)  # 406s to reset + fixed jitter
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["heartbeatAt"], "2026-12-26T20:49:14Z")
        self.assertEqual(verified["expiresAt"], "2026-12-26T20:54:14Z")
        self.assertEqual(
            client.put_expected_shas, ["initial", "blob-1", "blob-2", "fresh-after-reset"]
        )

    def test_renewal_preserves_only_live_remote_expiry_within_ttl_cap(self) -> None:
        for caller in ("heartbeat", "verify"):
            for remaining in (0, 180, 600, 3700):
                with self.subTest(caller=caller, remaining=remaining):
                    client = FakeClient()
                    client.state = state_for(
                        mode="deployment",
                        heartbeat=NOW - timedelta(seconds=60),
                        expires=NOW + timedelta(seconds=remaining),
                    )
                    client.content_sha = "current"
                    local = lease.public_state(client.state, content_sha="old")
                    local["expiresAt"] = lease.utc_iso(NOW + timedelta(seconds=1800))
                    mgr = manager(client)

                    def renew():
                        if caller == "heartbeat":
                            return mgr.heartbeat(local, ttl_seconds=300)[0]
                        return mgr.verify(
                            local, max_heartbeat_age_seconds=120, require_heartbeat_after=NOW
                        )

                    if remaining == 0:
                        with self.assertRaises(lease.LeaseLost):
                            renew()
                        self.assertEqual(client.put_expected_shas, [])
                    else:
                        expected = min(3600, max(300, remaining))
                        self.assertEqual(
                            renew()["expiresAt"], lease.utc_iso(NOW + timedelta(seconds=expected))
                        )
                        self.assertEqual(client.put_expected_shas, ["current"])

    def test_root_47959867093_unextended_primary_403_12min_reset_still_fails_closed(
        self,
    ) -> None:
        # Exact Root 47959867093 failure geometry without prior low-quota extension:
        # heartbeat at 01:34:37Z with 300s TTL -> expiresAt 01:39:37Z.
        # At 01:35:37Z a primary quota 403 arrives with reset at 01:47:03Z (686s away > expiresAt).
        hb_at = datetime(2026, 12, 8, 1, 34, 37, tzinfo=timezone.utc)
        exp_at = datetime(2026, 12, 8, 1, 39, 37, tzinfo=timezone.utc)
        fail_at = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc)

        client = FakeClient()
        client.now = fail_at
        client.state = state_for(
            owner="pantheon:ajoe734/pantheon:47959867093:1",
            mode="deployment",
            heartbeat=hb_at,
            expires=exp_at,
        )
        client.content_sha = "1" * 40
        client.get_content = mock.MagicMock(  # type: ignore[method-assign]
            side_effect=lease.GitHubRateLimitError(
                403,
                "API rate limit exceeded for user ID 169176954.",
                '{"message":"API rate limit exceeded for user ID 169176954."}',
                rate_limit_kind="primary",
                remaining=0,
                reset_at=reset_at,
                server_now=fail_at,
            )
        )
        mgr = manager(client)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            failure_file = root / "failure.json"
            lease.atomic_write_json(
                state_file,
                lease.public_state(client.state, content_sha="1" * 40),
                0o600,
            )
            args = lease.build_parser().parse_args(
                [
                    "heartbeat-loop",
                    "--owner-pid", str(os.getppid()),
                    "--state-file",
                    str(state_file),
                    "--interval-seconds",
                    "60",
                    "--parent-pid",
                    "99999",
                    "--failure-json-out",
                    str(failure_file),
                ]
            )
            with mock.patch.object(lease.signal, "signal"), mock.patch.object(
                lease.time, "sleep"
            ) as sleep_mock, mock.patch.object(lease.os, "kill") as kill_mock:
                rc = lease.heartbeat_loop(args, mgr)

            self.assertEqual(rc, 75)
            self.assertEqual(sum(call.args[0] for call in sleep_mock.call_args_list), 60.0)
            kill_mock.assert_called_once_with(99999, signal.SIGTERM)
            failure = lease.read_json_file(failure_file, "failure")
            self.assertEqual(failure["status"], "lost")
            self.assertEqual(failure["reason"], "rate_limited")
            self.assertEqual(failure["rateLimitKind"], "primary")
            self.assertEqual(failure["rateLimitResetAt"], "2026-12-08T01:47:03Z")

    def test_renewal_reads_http_headers_extends_expires_at_below_floor_and_caps_at_3600s(
        self,
    ) -> None:
        base_now = datetime(2026, 12, 8, 1, 28, 37, tzinfo=timezone.utc)
        base_date = "Tue, 08 Dec 2026 01:28:37 GMT"
        cases = [
            (
                "at_floor_not_extended",
                {},
                1500,
                base_now + timedelta(seconds=1106),
                base_now + timedelta(seconds=300),
            ),
            (
                "below_default_floor_extends_to_reset_plus_120s",
                {},
                1499,
                datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc),
                datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc),
            ),
            (
                "below_floor_caps_at_3600s_ttl_limit",
                {},
                100,
                base_now + timedelta(seconds=3550),
                base_now + timedelta(seconds=3600),
            ),
            (
                "below_floor_near_reset_preserves_normal_ttl",
                {},
                100,
                base_now + timedelta(seconds=60),
                base_now + timedelta(seconds=300),
            ),
            (
                "custom_env_floor_2000_triggers_extension",
                {"PANTHEON_DEV_LEASE_MIN_REMAINING_QUOTA": "2000"},
                1999,
                datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc),
                datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc),
            ),
        ]
        for label, env_patch, remaining, reset_at, expected_expires in cases:
            with self.subTest(label=label):
                initial = state_for(
                    owner="pantheon:ajoe734/pantheon:47959867093:1",
                    mode="deployment",
                    heartbeat=base_now - timedelta(seconds=60),
                    expires=base_now + timedelta(seconds=240),
                )
                get_payload = {
                    "encoding": "base64",
                    "content": lease.base64.b64encode(
                        json.dumps(initial).encode("utf-8")
                    ).decode("ascii"),
                    "sha": "a" * 40,
                }
                get_resp = self._mock_http_response(
                    200,
                    get_payload,
                    {
                        "Date": base_date,
                        "X-RateLimit-Remaining": str(remaining),
                        "X-RateLimit-Reset": str(int(reset_at.timestamp())),
                    },
                )
                put_resp = self._mock_http_response(
                    200,
                    {"content": {"sha": "b" * 40}},
                    {
                        "Date": base_date,
                        "X-RateLimit-Remaining": str(max(0, remaining - 1)),
                        "X-RateLimit-Reset": str(int(reset_at.timestamp())),
                    },
                )
                client = lease.GitHubClient("secret-sentinel")
                mgr = manager(client)
                with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch.object(
                    lease.urllib.request, "urlopen", side_effect=[get_resp, put_resp]
                ) as urlopen_mock:
                    renewed, content_sha, _ = mgr.heartbeat(
                        lease.public_state(initial, content_sha="a" * 40),
                        ttl_seconds=300,
                    )
                self.assertEqual(urlopen_mock.call_count, 2)
                self.assertEqual(content_sha, "b" * 40)
                self.assertEqual(renewed["expiresAt"], lease.utc_iso(expected_expires))
                # No new lease field is added.
                self.assertEqual(set(renewed.keys()), set(initial.keys()))
                # Exactly one PUT request containing the exact renewed JSON.
                put_req = urlopen_mock.call_args_list[1].args[0]
                self.assertEqual(put_req.method, "PUT")
                put_body = json.loads(put_req.data.decode("utf-8"))
                written_state = json.loads(
                    lease.base64.b64decode(put_body["content"]).decode("utf-8")
                )
                self.assertEqual(set(written_state.keys()), set(initial.keys()))
                self.assertEqual(
                    written_state["expiresAt"], lease.utc_iso(expected_expires)
                )

    def test_root_47959867093_low_quota_renewal_then_12min_primary_403_waits_and_renews_after_reset(
        self,
    ) -> None:
        # Root 47959867093 timeline with low-quota expiresAt extension:
        # - 01:28:37Z: renewal sees remaining=1420 (< 1500), reset=01:47:03Z -> writes expiresAt=01:49:03Z.
        # - 01:35:37Z: primary quota 403 arrives (reset=01:47:03Z, 686s away < safe deadline 01:48:33Z).
        # - Heartbeat logs one structured wait line, waits 688s until 01:47:05Z, then proves ownership
        #   with a fresh authoritative GET and fresh CAS PUT renewal.
        t_extend = datetime(2026, 12, 8, 1, 28, 37, tzinfo=timezone.utc)
        t_403 = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc)
        expected_extended_exp = datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc)

        client = FakeClient()
        client.now = t_extend
        client.state = state_for(
            owner="pantheon:ajoe734/pantheon:47959867093:1",
            mode="deployment",
            heartbeat=t_extend - timedelta(seconds=60),
            expires=t_extend + timedelta(seconds=240),
        )
        client.content_sha = "1" * 40
        mgr = manager(client)

        phase = ["extend"]
        original_get = client.get_content
        original_put = client.put_content
        put_calls = 0

        def scripted_get(repository: str, branch: str, path: str):
            if phase[0] == "extend":
                remote = original_get(repository, branch, path)
                assert remote is not None
                return lease.RemoteContent(
                    state=remote.state,
                    content_sha=remote.content_sha,
                    server_now=client.now,
                    rate_limit_remaining=1420,
                    rate_limit_reset_at=reset_at,
                )
            if client.now < reset_at:
                raise lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded for user ID 169176954.",
                    '{"message":"API rate limit exceeded for user ID 169176954."}',
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=reset_at,
                    server_now=client.now,
                )
            remote = original_get(repository, branch, path)
            assert remote is not None
            return lease.RemoteContent(
                state=remote.state,
                content_sha=remote.content_sha,
                server_now=client.now,
                rate_limit_remaining=4999,
                rate_limit_reset_at=client.now + timedelta(hours=1),
            )

        def scripted_put(*args, **kwargs):
            nonlocal put_calls
            put_calls += 1
            result = original_put(*args, **kwargs)
            if put_calls == 1:
                phase[0] = "quota_exhausted"
                # Set clock 60s before 01:35:37Z so the next 60s heartbeat interval lands at 01:35:37Z.
                client.now = t_403 - timedelta(seconds=60)
            else:
                self.stop_loop()
            return result

        slept: list[float] = []

        def advance_sleep(seconds: float) -> None:
            slept.append(seconds)
            if phase[0] == "quota_exhausted":
                client.now = client.now + timedelta(seconds=seconds)

        client.get_content = scripted_get  # type: ignore[method-assign]
        client.put_content = scripted_put  # type: ignore[method-assign]
        client.sleep = advance_sleep  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            failure_file = root / "failure.json"
            lease.atomic_write_json(
                state_file,
                lease.public_state(client.state, content_sha="1" * 40),
                0o600,
            )
            args = lease.build_parser().parse_args(
                [
                    "heartbeat-loop",
                    "--owner-pid", str(os.getppid()),
                    "--state-file",
                    str(state_file),
                    "--interval-seconds",
                    "60",
                    "--parent-pid",
                    "99999",
                    "--failure-json-out",
                    str(failure_file),
                ]
            )
            handlers = {}
            self.stop_loop = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            stderr_buf = io.StringIO()
            with mock.patch.object(
                lease.signal,
                "signal",
                side_effect=lambda sig, handler: handlers.update({sig: handler}),
            ), mock.patch.object(lease.os, "kill") as kill_mock, mock.patch(
                "sys.stderr", stderr_buf
            ):
                rc = lease.heartbeat_loop(args, mgr)

            self.assertEqual(rc, 0)
            self.assertFalse(failure_file.exists())
            kill_mock.assert_not_called()
            self.assertEqual(put_calls, 2)
            # First PUT used initial blob and extended expiresAt to reset + 120s;
            # second PUT used blob-1 (fresh authoritative GET after reset) and restored normal TTL.
            self.assertEqual(client.put_expected_shas, ["1" * 40, "blob-1"])
            saved = lease.read_json_file(state_file, "state")
            self.assertEqual(saved["contentSha"], "blob-2")
            self.assertEqual(saved["heartbeatAt"], "2026-12-08T01:47:05Z")
            self.assertEqual(saved["expiresAt"], "2026-12-08T01:52:05Z")

            wait_logs = [
                json.loads(line)
                for line in stderr_buf.getvalue().splitlines()
                if line.strip()
            ]
            self.assertEqual(len(wait_logs), 1)
            entry = wait_logs[0]
            self.assertEqual(entry["status"], "rate_limit_waiting")
            self.assertEqual(entry["phase"], "heartbeat")
            self.assertEqual(entry["rateLimitResetAt"], "2026-12-08T01:47:03Z")
            self.assertEqual(entry["waitSeconds"], 688.0)
            self.assertEqual(
                entry["verifiedExpiresAt"], lease.utc_iso(expected_extended_exp)
            )

    def test_primary_403_on_renewal_put_waits_inside_verified_expires_at_and_renews_with_fresh_cas(
        self,
    ) -> None:
        t_403 = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc)
        extended_exp = datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc)

        client = FakeClient()
        client.now = t_403
        client.state = state_for(
            owner="pantheon:ajoe734/pantheon:47959867093:1",
            mode="deployment",
            heartbeat=t_403 - timedelta(seconds=60),
            expires=extended_exp,
        )
        client.content_sha = "1" * 40
        mgr = manager(client)

        original_put = client.put_content
        put_attempts = 0

        def put_403_then_ok(*args, **kwargs):
            nonlocal put_attempts
            put_attempts += 1
            if put_attempts == 1:
                raise lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=reset_at,
                    server_now=client.now,
                )
            result = original_put(*args, **kwargs)
            self.stop_loop()
            return result

        def advance_sleep(seconds: float) -> None:
            if put_attempts >= 1:
                client.now = client.now + timedelta(seconds=seconds)

        client.put_content = put_403_then_ok  # type: ignore[method-assign]
        client.sleep = advance_sleep  # type: ignore[attr-defined]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            failure_file = root / "failure.json"
            lease.atomic_write_json(
                state_file,
                lease.public_state(client.state, content_sha="1" * 40),
                0o600,
            )
            args = lease.build_parser().parse_args(
                [
                    "heartbeat-loop",
                    "--owner-pid", str(os.getppid()),
                    "--state-file",
                    str(state_file),
                    "--interval-seconds",
                    "60",
                    "--failure-json-out",
                    str(failure_file),
                ]
            )
            handlers = {}
            self.stop_loop = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            stderr_buf = io.StringIO()
            with mock.patch.object(
                lease.signal,
                "signal",
                side_effect=lambda sig, handler: handlers.update({sig: handler}),
            ), mock.patch("sys.stderr", stderr_buf):
                rc = lease.heartbeat_loop(args, mgr)

            self.assertEqual(rc, 0)
            self.assertFalse(failure_file.exists())
            self.assertEqual(put_attempts, 2)
            self.assertEqual(client.get_content_calls, 2)
            saved = lease.read_json_file(state_file, "state")
            self.assertEqual(saved["heartbeatAt"], "2026-12-08T01:47:05Z")
            wait_logs = [
                json.loads(line)
                for line in stderr_buf.getvalue().splitlines()
                if line.strip()
            ]
            self.assertEqual(len(wait_logs), 1)
            self.assertEqual(wait_logs[0]["phase"], "heartbeat")
            self.assertEqual(wait_logs[0]["rateLimitResetAt"], "2026-12-08T01:47:03Z")
            self.assertEqual(wait_logs[0]["waitSeconds"], 688.0)
            self.assertEqual(wait_logs[0]["verifiedExpiresAt"], "2026-12-08T01:49:03Z")

    def test_verify_waits_for_primary_quota_403_within_verified_expires_at_and_renews_with_fresh_cas(
        self,
    ) -> None:
        t_403 = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc)
        extended_exp = datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc)

        client = FakeClient()
        client.now = t_403
        client.state = state_for(
            owner="pantheon:ajoe734/pantheon:47959867093:1",
            mode="deployment",
            heartbeat=t_403 - timedelta(seconds=60),
            expires=extended_exp,
        )
        client.content_sha = "1" * 40
        original_get = client.get_content

        def get_403_until_reset(repository: str, branch: str, path: str):
            if client.now < reset_at:
                raise lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=reset_at,
                    server_now=client.now,
                )
            return original_get(repository, branch, path)

        slept: list[float] = []

        def advance_sleep(seconds: float) -> None:
            slept.append(seconds)
            client.now = client.now + timedelta(seconds=seconds)

        client.get_content = get_403_until_reset  # type: ignore[method-assign]
        client.sleep = advance_sleep  # type: ignore[attr-defined]
        mgr = manager(client)

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            local = lease.public_state(client.state, content_sha="1" * 40)
            lease.atomic_write_json(state_file, local, 0o600)
            stderr_buf = io.StringIO()
            with mock.patch("sys.stderr", stderr_buf):
                verified = mgr.verify(
                    local,
                    max_heartbeat_age_seconds=120,
                    state_file=str(state_file),
                )
            self.assertEqual(verified["status"], "verified")
            self.assertEqual(verified["heartbeatAt"], "2026-12-08T01:47:05Z")
            self.assertEqual(verified["heartbeatAgeSeconds"], 0)
            self.assertEqual(verified["contentSha"], "blob-1")
            self.assertEqual(client.put_expected_shas, ["1" * 40])
            self.assertEqual(slept, [688.0])
            persisted = lease.read_json_file(state_file, "state")
            self.assertEqual(persisted["contentSha"], "blob-1")
            logs = [
                json.loads(line)
                for line in stderr_buf.getvalue().splitlines()
                if line.strip()
            ]
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["phase"], "verify")
            self.assertEqual(logs[0]["rateLimitResetAt"], "2026-12-08T01:47:03Z")
            self.assertEqual(logs[0]["waitSeconds"], 688.0)
            self.assertEqual(logs[0]["verifiedExpiresAt"], "2026-12-08T01:49:03Z")

    def test_verify_reuses_fresh_heartbeat_renewal_after_primary_quota_403_without_duplicate_put(
        self,
    ) -> None:
        t_403 = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc)
        extended_exp = datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc)

        client = FakeClient()
        client.now = t_403
        client.state = state_for(
            owner="pantheon:ajoe734/pantheon:47959867093:1",
            mode="deployment",
            heartbeat=t_403 - timedelta(seconds=60),
            expires=extended_exp,
        )
        client.content_sha = "1" * 40
        local = lease.public_state(client.state, content_sha="1" * 40)
        original_get = client.get_content

        def get_403_then_already_renewed(repository: str, branch: str, path: str):
            if client.now < reset_at:
                raise lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=reset_at,
                    server_now=client.now,
                )
            # Simulate heartbeat-loop having already completed its post-reset CAS renewal.
            client.state["heartbeatAt"] = lease.utc_iso(reset_at + timedelta(seconds=1))
            client.state["expiresAt"] = lease.utc_iso(reset_at + timedelta(seconds=301))
            client.content_sha = "2" * 40
            return original_get(repository, branch, path)

        client.get_content = get_403_then_already_renewed  # type: ignore[method-assign]
        client.sleep = lambda s: setattr(client, "now", client.now + timedelta(seconds=s))  # type: ignore[attr-defined]
        mgr = manager(client)

        verified = mgr.verify(local, max_heartbeat_age_seconds=120)
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(verified["contentSha"], "2" * 40)
        self.assertEqual(client.put_expected_shas, [])

    def test_primary_quota_403_wait_fails_closed_when_foreign_holder_took_lease_after_reset(
        self,
    ) -> None:
        t_403 = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        reset_at = datetime(2026, 12, 8, 1, 47, 3, tzinfo=timezone.utc)
        extended_exp = datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc)

        for caller in ("heartbeat_loop", "verify"):
            with self.subTest(caller=caller), tempfile.TemporaryDirectory() as tmp:
                client = FakeClient()
                client.now = t_403
                owned = state_for(
                    owner="pantheon:ajoe734/pantheon:47959867093:1",
                    mode="deployment",
                    heartbeat=t_403 - timedelta(seconds=60),
                    expires=extended_exp,
                )
                foreign = state_for(
                    owner="pantheon:foreign-holder",
                    mode="deployment",
                    lease_id="22222222-2222-4222-8222-222222222222",
                    heartbeat=reset_at + timedelta(seconds=1),
                    expires=reset_at + timedelta(seconds=301),
                )
                client.state = copy.deepcopy(owned)
                client.content_sha = "1" * 40
                local = lease.public_state(owned, content_sha="1" * 40)

                def get_403_then_foreign(repository: str, branch: str, path: str):
                    if client.now < reset_at:
                        raise lease.GitHubRateLimitError(
                            403,
                            "API rate limit exceeded",
                            rate_limit_kind="primary",
                            remaining=0,
                            reset_at=reset_at,
                            server_now=client.now,
                        )
                    return lease.RemoteContent(
                        state=copy.deepcopy(foreign),
                        content_sha="9" * 40,
                        server_now=client.now,
                    )

                client.get_content = get_403_then_foreign  # type: ignore[method-assign]
                waited_once = [False]

                def advance_sleep(seconds: float) -> None:
                    if caller == "verify" or waited_once[0]:
                        client.now = client.now + timedelta(seconds=seconds)

                client.sleep = advance_sleep  # type: ignore[attr-defined]
                mgr = manager(client)

                if caller == "verify":
                    with self.assertRaisesRegex(lease.LeaseLost, "leaseId changed"):
                        mgr.verify(local, max_heartbeat_age_seconds=120)
                else:
                    root = Path(tmp)
                    state_file = root / "state.json"
                    failure_file = root / "failure.json"
                    lease.atomic_write_json(state_file, local, 0o600)

                    def hb_sleep(seconds: float) -> None:
                        if waited_once[0]:
                            client.now = client.now + timedelta(seconds=seconds)

                    def hb_get(repository: str, branch: str, path: str):
                        waited_once[0] = True
                        return get_403_then_foreign(repository, branch, path)

                    client.get_content = hb_get  # type: ignore[method-assign]
                    client.sleep = hb_sleep  # type: ignore[attr-defined]
                    args = lease.build_parser().parse_args(
                        [
                            "heartbeat-loop",
                            "--owner-pid", str(os.getppid()),
                            "--state-file",
                            str(state_file),
                            "--interval-seconds",
                            "60",
                            "--failure-json-out",
                            str(failure_file),
                        ]
                    )
                    with mock.patch.object(lease.signal, "signal"):
                        rc = lease.heartbeat_loop(args, mgr)
                    self.assertEqual(rc, 75)
                    failure = lease.read_json_file(failure_file, "failure")
                    self.assertEqual(failure["status"], "lost")
                    self.assertIn("leaseId changed", failure["error"])
                self.assertEqual(client.put_expected_shas, [])

    def test_mutual_exclusion_acquire_treats_extended_expires_at_as_busy_despite_stale_heartbeat(
        self,
    ) -> None:
        now = datetime(2026, 12, 8, 1, 44, 0, tzinfo=timezone.utc)
        client = FakeClient()
        client.now = now
        # Heartbeat is 10 minutes stale during a quota wait, but expiresAt is still 5 minutes ahead.
        client.state = state_for(
            owner="pantheon:ajoe734/pantheon:47959867093:1",
            mode="deployment",
            heartbeat=now - timedelta(minutes=10),
            expires=now + timedelta(minutes=5),
        )
        client.content_sha = "1" * 40
        with self.assertRaisesRegex(lease.LeaseBusy, "47959867093"):
            manager(client).acquire(
                mode="deployment",
                owner="pantheon:competitor",
                ttl_seconds=300,
                wait_seconds=0,
                poll_seconds=0.01,
            )
        self.assertEqual(client.put_expected_shas, [])

    def test_negative_cases_keep_current_fail_closed_behavior(self) -> None:
        base_now = datetime(2026, 12, 8, 1, 35, 37, tzinfo=timezone.utc)
        extended_exp = datetime(2026, 12, 8, 1, 49, 3, tzinfo=timezone.utc)
        cases = [
            (
                "reset_beyond_verified_expires_at",
                base_now,
                extended_exp,
                lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=extended_exp + timedelta(seconds=60),
                    server_now=base_now,
                ),
            ),
            (
                "reset_inside_safety_margin",
                base_now,
                extended_exp,
                lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=extended_exp - timedelta(seconds=20),
                    server_now=base_now,
                ),
            ),
            (
                "now_inside_safety_margin",
                extended_exp - timedelta(seconds=20),
                extended_exp,
                lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=extended_exp - timedelta(seconds=10),
                    server_now=extended_exp - timedelta(seconds=20),
                ),
            ),
            (
                "secondary_429_beyond_freshness",
                base_now,
                extended_exp,
                lease.GitHubRateLimitError(
                    429,
                    "You have exceeded a secondary rate limit.",
                    rate_limit_kind="secondary",
                    retry_after_seconds=180.0,
                    server_now=base_now,
                ),
            ),
            (
                "secondary_403_retry_after_beyond_freshness",
                base_now,
                extended_exp,
                lease.GitHubRateLimitError(
                    403,
                    "Forbidden",
                    rate_limit_kind="secondary",
                    retry_after_seconds=180.0,
                    server_now=base_now,
                ),
            ),
            (
                "plain_401_unauthorized",
                base_now,
                extended_exp,
                lease.classify_github_http_error(401, "Bad credentials"),
            ),
            (
                "plain_403_without_rate_limit_evidence",
                base_now,
                extended_exp,
                lease.classify_github_http_error(
                    403,
                    "Resource not accessible by integration",
                    headers={
                        "Date": "Tue, 08 Dec 2026 01:35:37 GMT",
                        "X-RateLimit-Remaining": "4900",
                    },
                ),
            ),
            (
                "primary_403_missing_server_date",
                base_now,
                extended_exp,
                lease.GitHubRateLimitError(
                    403,
                    "API rate limit exceeded",
                    rate_limit_kind="primary",
                    remaining=0,
                    reset_at=base_now + timedelta(seconds=120),
                    server_now=None,
                ),
            ),
        ]
        for label, now, expires, error in cases:
            for caller in ("verify", "heartbeat_loop"):
                with self.subTest(label=label, caller=caller), tempfile.TemporaryDirectory() as tmp:
                    client = FakeClient()
                    client.now = now
                    client.state = state_for(
                        owner="pantheon:ajoe734/pantheon:47959867093:1",
                        mode="deployment",
                        heartbeat=now - timedelta(seconds=60),
                        expires=expires,
                    )
                    client.content_sha = "1" * 40
                    client.get_content = mock.MagicMock(side_effect=error)  # type: ignore[method-assign]
                    local = lease.public_state(client.state, content_sha="1" * 40)
                    mgr = manager(client)

                    if caller == "verify":
                        with mock.patch.object(mgr, "_sleep") as sleep_mock:
                            with self.assertRaises(lease.GitHubApiError):
                                mgr.verify(local, max_heartbeat_age_seconds=120)
                        sleep_mock.assert_not_called()
                    else:
                        root = Path(tmp)
                        state_file = root / "state.json"
                        failure_file = root / "failure.json"
                        lease.atomic_write_json(state_file, local, 0o600)
                        args = lease.build_parser().parse_args(
                            [
                                "heartbeat-loop",
                                "--owner-pid", str(os.getppid()),
                                "--state-file",
                                str(state_file),
                                "--interval-seconds",
                                "60",
                                "--failure-json-out",
                                str(failure_file),
                            ]
                        )
                        with mock.patch.object(lease.signal, "signal"), mock.patch.object(
                            lease.time, "sleep"
                        ) as sleep_mock:
                            rc = lease.heartbeat_loop(args, mgr)
                        self.assertEqual(rc, 75)
                        # Only the initial 60s interval sleep occurred; zero rate-limit wait sleep.
                        self.assertEqual(
                            sum(call.args[0] for call in sleep_mock.call_args_list), 60.0
                        )
                        self.assertEqual(
                            lease.read_json_file(failure_file, "failure")["status"],
                            "lost",
                        )


if __name__ == "__main__":
    unittest.main()
