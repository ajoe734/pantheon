from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import measure_github_api_usage as tool


def _write(path: Path, content: str, *, mtime: datetime | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mtime is not None:
        ts = mtime.timestamp()
        os.utime(path, (ts, ts))


class WindowValidationTests(unittest.TestCase):
    def test_rejects_window_hours_under_one_hour(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            with mock.patch("sys.stderr", io.StringIO()):
                tool.main(["--window-hours", "0.5"])
        self.assertEqual(ctx.exception.code, 2)

    def test_rejects_explicit_range_under_one_hour(self) -> None:
        with self.assertRaises(ValueError):
            tool.resolve_window(
                start_ts="2026-12-27T00:00:00Z",
                end_ts="2026-12-27T00:45:00Z",
            )

    def test_accepts_exact_one_hour_window(self) -> None:
        start, end = tool.resolve_window(
            start_ts="2026-12-27T00:00:00Z",
            end_ts="2026-12-27T01:00:00Z",
        )
        self.assertEqual((end - start).total_seconds(), 3600.0)


class SecretRedactionTests(unittest.TestCase):
    def test_redacts_tokens_and_bearer_headers(self) -> None:
        raw = (
            "ghp_abcdefghijklmnopqrstuvwxyz123456 "
            "github_pat_11ABCDEFG_0123456789abcdefghij "
            "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef "
            "Authorization: token secretvalue12345 "
            "GH_TOKEN=topsecretvalue "
            "GH_TOKEN='single_quoted_secret_123' "
            'GITHUB_TOKEN="double_quoted_secret_456" '
            "Bearer 'quoted_bearer_789'"
        )
        redacted = tool.redact_secrets(raw)
        for leaked in (
            "ghp_abcdefghijklmnopqrstuvwxyz123456",
            "github_pat_11ABCDEFG_0123456789abcdefghij",
            "eyJhbGciOiJIUzI1NiJ9.abcdef",
            "secretvalue12345",
            "topsecretvalue",
            "single_quoted_secret_123",
            "double_quoted_secret_456",
            "quoted_bearer_789",
        ):
            self.assertNotIn(leaked, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_history_github_errors_emit_only_safe_categories_and_no_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ds = Path(tmp) / "dev-sup"
            start = datetime(2026, 12, 27, 0, 0, 0, tzinfo=timezone.utc)
            end = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
            hist_row = {
                "ts": (start + timedelta(minutes=15)).timestamp(),
                "github": {
                    "prs": [9400],
                    "revisions": [{}],
                    "acceptance": {},
                    "errors": {
                        "err1": "GH_TOKEN='super_secret_single_999' failed",
                        "err2": 'GITHUB_TOKEN="super_secret_double_888" HTTP 503',
                        "budget": 2,
                        "unavailable": 1,
                    },
                },
            }
            _write(ds / "history.jsonl", json.dumps(hist_row) + "\n")
            report = tool.build_report(
                status_root=Path(tmp) / "empty-status",
                dev_supervisor_state=ds,
                rollout_state=Path(tmp) / "empty-rollout",
                window_start=start,
                window_end=end,
            )
            emitted = json.dumps(report)
            self.assertNotIn("super_secret_single_999", emitted)
            self.assertNotIn("super_secret_double_888", emitted)
            self.assertFalse(report["credentials_logged"])
            cats = report["tools"]["dev_supervisor"]["error_categories"]
            self.assertEqual(cats.get("rate_limit"), 2)
            self.assertEqual(cats.get("unavailable"), 2)
            self.assertEqual(cats.get("auth_error"), 1)


class AnalyzerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.end = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)
        self.start = self.end - timedelta(hours=2)

    def test_auto_integrator_separates_schedule_counts_from_api_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = "\n".join(
                [
                    "auto-integrator dry_run=False candidates=2",
                    "- TASK-A: waiting PR #101 - PR #101 checks are pending; not merging.",
                    "- TASK-B: waiting PR #102 - PR #102 canonical review gate check is not green; not re-dispatching for verified proof tag at abcdef: dispatched gate run 123 is queued (2m old); waiting.",
                    "auto-integrator dry_run=False candidates=1",
                    "- TASK-A: merged PR #101 - Merged the reviewer-approved head aaaa of PR #101 into dev.",
                    "gh: API rate limit exceeded for user ID 169176954. timestamp 2026-12-27 00:55:00 UTC.",
                ]
            )
            _write(
                root / ".orchestrator" / "logs" / "auto-integrator-cron.log",
                log,
                mtime=self.end,
            )
            result = tool.analyze_auto_integrator(root, self.start, self.end)
            sc = result["schedule_counts"]
            self.assertEqual(sc["runs"], 2)
            self.assertEqual(sc["candidate_evaluations"], 3)
            self.assertEqual(sc["waiting_checks_pending"], 1)
            self.assertEqual(sc["waiting_canonical_review_gate"], 1)
            self.assertEqual(sc["merged"], 1)
            self.assertEqual(sc["rate_limit_error_lines"], 1)
            # 3 candidates * 3 GQL + 1 merge revalidation * 3 GQL = 12 GQL
            self.assertEqual(result["estimated_graphql_calls"], 12)
            # 1 canonical gate wait (3 tags + 1 workflows + 1 runs) + 1 PUT merge = 6 REST
            self.assertEqual(result["estimated_rest_calls"], 6)
            self.assertEqual(result["estimated_total_calls"], 18)

    def test_worker_log_parsers_ignore_prose_and_extract_executed_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / ".orchestrator" / "logs"
            in_win = self.end - timedelta(minutes=20)

            # Antigravity JSONL: 1 executed gh pr view + gh api; prose line ignored
            agy_lines = [
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "tool_name": "read_file",
                            "tool_info": {
                                "parameters": {"Path": "doc.md"},
                                "output": "gh pr view 999 && gh api graphql",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {
                                "parameters": {
                                    "CommandLine": (
                                        "GH_TOKEN=ghp_1234567890123456789012345678 "
                                        "gh pr view 101 --json state && "
                                        "gh api repos/ajoe734/pantheon/pulls/101"
                                    )
                                }
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "state": "ACTIVE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": "gh pr list"}},
                        },
                    }
                ),
            ]
            _write(
                logs_dir / "20261227T003000000000Z-antigravity-antigravity-aaa.log",
                "\n".join(agy_lines),
                mtime=in_win,
            )

            # Claude JSONL: 1 executed Bash gh run list + gh api graphql; tool_result ignored
            claude_lines = [
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {"type": "tool_result", "content": "gh pr view 888"}
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "Bash",
                                    "input": {
                                        "command": "gh run list --limit 5; gh api graphql -f query='{ viewer { login } }'"
                                    },
                                }
                            ]
                        },
                    }
                ),
            ]
            _write(
                logs_dir / "20261227T003500000000Z-claude-claude-bbb.log",
                "\n".join(claude_lines),
                mtime=in_win,
            )

            # Codex plain text: prose ignored, exec line captured
            codex_lines = [
                "Reading instructions: gh pr create --base dev",
                "exec",
                '/usr/bin/bash -lc "gh pr checks 9416 --required; gh workflow list"',
                "succeeded in 50ms:",
                "gh pr view 777",
            ]
            _write(
                logs_dir / "20261227T004000000000Z-codex-codex1_1-ccc.log",
                "\n".join(codex_lines),
                mtime=in_win,
            )

            # Native log excluded
            _write(
                logs_dir / "20261227T004000000000Z-antigravity-native-antigravity-ddd.log",
                "exec\n/usr/bin/bash -lc \"gh pr view 1\"",
                mtime=in_win,
            )

            result = tool.analyze_worker_logs(root, self.start, self.end)
            self.assertEqual(result["worker_runs_in_window"], 3)
            # GraphQL: agy `pr view`, claude `api graphql`, codex `pr checks` => 3
            self.assertEqual(result["estimated_graphql_calls"], 3)
            # REST: agy `api rest`, claude `run list`, codex `workflow list` => 3
            self.assertEqual(result["estimated_rest_calls"], 3)
            self.assertEqual(result["estimated_total_calls"], 6)
            self.assertNotIn("ghp_1234567890123456789012345678", json.dumps(result))

    def test_activity_dev_supervisor_rollout_and_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "status"
            ds = Path(tmp) / "dev-sup"
            rollout = Path(tmp) / "rollout"

            act_lines = [
                json.dumps({"ts": "2026-12-27T00:10:00Z", "type": "handoff"}),
                json.dumps({"ts": "2026-12-27T00:20:00Z", "type": "review_approved"}),
                json.dumps({"ts": "2026-12-27T00:30:00Z", "type": "watchdog_probe"}),
                json.dumps({"ts": "2026-12-26T12:00:00Z", "type": "handoff"}),  # out of window
            ]
            _write(root / "ai-activity-log.jsonl", "\n".join(act_lines))

            hist_row = {
                "ts": (self.end - timedelta(minutes=30)).timestamp(),
                "github": {
                    "prs": [9400, 9401],
                    "revisions": [{}, {}, {}],  # 1 duplicate PR read
                    "acceptance": {"CARD-1": [{}, {}]},
                    "errors": {"pr": "rate_limit"},
                },
            }
            _write(ds / "history.jsonl", json.dumps(hist_row) + "\n")
            _write(
                rollout / "status.json",
                json.dumps({"checked_at": "2026-12-27T00:40:00Z"}),
            )

            before_files = sorted(str(p) for p in Path(tmp).rglob("*"))
            rl_snapshot = {
                "captured_at_utc": "2026-12-27T01:00:00Z",
                "core": {
                    "limit": 5000,
                    "used": 1000,
                    "remaining": 4000,
                    "reset_utc": "2026-12-27T01:30:00Z",
                    "reset_window_elapsed_seconds": 1800.0,
                    "projected_account_hourly": 2000.0,
                },
                "graphql": {
                    "limit": 5000,
                    "used": 200,
                    "remaining": 4800,
                    "reset_utc": "2026-12-27T01:30:00Z",
                    "reset_window_elapsed_seconds": 1800.0,
                    "projected_account_hourly": 400.0,
                },
                "search": {
                    "limit": 30,
                    "used": 0,
                    "remaining": 30,
                    "reset_utc": "2026-12-27T01:01:00Z",
                    "reset_window_elapsed_seconds": 60.0,
                    "projected_account_hourly": 0.0,
                },
            }
            report = tool.build_report(
                status_root=root,
                dev_supervisor_state=ds,
                rollout_state=rollout,
                window_start=self.start,
                window_end=self.end,
                rate_limit_snapshot=rl_snapshot,
            )
            after_files = sorted(str(p) for p in Path(tmp).rglob("*"))
            self.assertEqual(before_files, after_files)
            self.assertFalse(report["credentials_logged"])
            self.assertEqual(report["persistent_writes"], 0)
            self.assertEqual(report["tools"]["dev_supervisor"]["duplicate_pr_reads_in_cycle"], 1)
            self.assertEqual(report["tools"]["ai_status_and_review_bridge"]["observed_events"], 2)
            self.assertEqual(report["tools"]["pantheon_native_rollout"]["observed_events"], 1)
            self.assertEqual(report["tools"]["supervisor_watchdog"]["observed_events"], 1)

            # Verify share percentages sum to ~100%
            share_sum = sum(t["share_of_local_total_pct"] for t in report["tools"].values())
            self.assertAlmostEqual(share_sum, 100.0, delta=0.1)
            # Verify unattributable gap computed against projected account hourly
            self.assertFalse(report["unattributable"]["is_actual_attribution_share"])
            self.assertTrue(report["unattributable"]["graphql_unit_mismatch"])
            self.assertEqual(
                report["unattributable"]["comparison_basis"],
                "single_partial_hour_snapshot_extrapolation_vs_local_window_model",
            )
            self.assertGreater(report["unattributable"]["indicative_hourly_rest_gap"], 0.0)
            self.assertIn("worker_boundary_unlocatable", report["methodology_caveats"])
            self.assertIn("auto_integrator_cron_interpolation", report["methodology_caveats"])
            self.assertIn("incomplete_cycles_at_window_end", report["methodology_caveats"])
            self.assertIn("rate_limit_snapshot_window_mismatch", report["methodology_caveats"])
            self.assertIn("graphql_points_vs_calls_mismatch", report["methodology_caveats"])
            rendered = tool.render_text_report(report)
            self.assertIn("LOCAL TOTAL", rendered)
            self.assertIn("NOT an actual attribution share", rendered)
            self.assertIn("points/h vs local=calls/h", rendered)
            self.assertIn("credentials_logged=False persistent_writes=0", rendered)

    def test_worker_log_event_time_filtering_and_boundary_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs_dir = root / ".orchestrator" / "logs"
            win_start = datetime(2026, 12, 27, 0, 0, 0, tzinfo=timezone.utc)
            win_end = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)

            # Claude log straddling boundary: started 00:59, mtime 02:05.
            # Command at 00:59:30Z IS in window; command at 02:00:00Z IS EXCLUDED!
            claude_lines = [
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-27T00:59:30Z",
                        "message": {
                            "content": [
                                {"type": "tool_use", "name": "Bash", "input": {"command": "gh pr view 10"}}
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-27T02:00:00Z",
                        "message": {
                            "content": [
                                {"type": "tool_use", "name": "Bash", "input": {"command": "gh pr view 20"}}
                            ]
                        },
                    }
                ),
            ]
            _write(
                logs_dir / "20261227T005900000000Z-claude-claude-straddle.log",
                "\n".join(claude_lines),
                mtime=datetime(2026, 12, 27, 2, 5, 0, tzinfo=timezone.utc),
            )

            # Untimestamped Antigravity log straddling boundary -> MUST go to unlocatable_boundary_calls.
            agy_lines = [
                json.dumps(
                    {
                        "step_update": {
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": "gh api repos/ajoe734/pantheon/pulls/30"}},
                        }
                    }
                )
            ]
            _write(
                logs_dir / "20261227T005900000000Z-antigravity-antigravity-straddle.log",
                "\n".join(agy_lines),
                mtime=datetime(2026, 12, 27, 2, 5, 0, tzinfo=timezone.utc),
            )

            # Untimestamped Antigravity log fully inside window -> MUST be confirmed!
            _write(
                logs_dir / "20261227T001000000000Z-antigravity-antigravity-inside.log",
                "\n".join(agy_lines),
                mtime=datetime(2026, 12, 27, 0, 40, 0, tzinfo=timezone.utc),
            )

            result = tool.analyze_worker_logs(root, win_start, win_end)
            self.assertEqual(result["worker_runs_fully_in_window"], 1)
            self.assertEqual(result["worker_runs_boundary_straddling"], 2)
            self.assertEqual(result["excluded_out_of_window_events"], 1)
            # Confirmed: 1 GraphQL (claude 00:59:30Z) + 1 REST (agy fully inside)
            self.assertEqual(result["estimated_graphql_calls"], 1)
            self.assertEqual(result["estimated_rest_calls"], 1)
            self.assertEqual(result["estimated_total_calls"], 2)
            # Unlocatable boundary: 1 REST (agy straddling)
            unloc = result["unlocatable_boundary_calls"]
            self.assertEqual(unloc["rest"], 1)
            self.assertEqual(unloc["graphql"], 0)
            self.assertEqual(unloc["total"], 1)

    def test_activity_log_fractional_second_boundary_and_malformed_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "status"
            ds = Path(tmp) / "dev-sup"
            rollout = Path(tmp) / "rollout"
            win_start = datetime(2026, 12, 27, 0, 0, 0, tzinfo=timezone.utc)
            win_end = datetime(2026, 12, 27, 1, 0, 0, tzinfo=timezone.utc)

            # Fractional-second timestamp at window_start + 0.5s MUST be included
            # (ASCII '.' < 'Z' previously broke full-string lexical comparison).
            # window_end + 0.5s MUST be excluded.
            act_lines = [
                json.dumps({"ts": "2026-12-27T00:00:00.500Z", "type": "handoff"}),
                json.dumps({"ts": "2026-12-27T01:00:00.500Z", "type": "handoff"}),
                json.dumps({"ts": "2026-12-27T01:00:00.000Z", "type": "done"}),
            ]
            _write(root / "ai-activity-log.jsonl", "\n".join(act_lines))
            act_result = tool.analyze_activity_log(root, win_start, win_end)
            self.assertEqual(act_result["ai_status"]["observed_events"], 2)
            self.assertEqual(act_result["ai_status"]["by_event_type"], {"handoff": 1, "done": 1})

            # dev_supervisor safely skips boolean ts and handles unhashable prs entries.
            hist_lines = [
                json.dumps({"ts": True, "github": {"prs": [1], "revisions": [{}]}}),
                json.dumps(
                    {
                        "ts": (win_start + timedelta(minutes=10)).timestamp(),
                        "github": {
                            "prs": [{"number": 9422}, {"number": 9422}, 9423],
                            "revisions": [{}, {}, {}],
                            "acceptance": {},
                        },
                    }
                ),
            ]
            _write(ds / "history.jsonl", "\n".join(hist_lines) + "\n")
            ds_result = tool.analyze_dev_supervisor(ds, win_start, win_end)
            self.assertEqual(ds_result["runs"], 1)
            self.assertEqual(ds_result["unique_prs_sum"], 2)
            self.assertEqual(ds_result["duplicate_pr_reads_in_cycle"], 1)

            # native_rollout safely skips boolean and overflow timestamps.
            _write(rollout / "status.json", json.dumps({"checked_at": True}))
            _write(rollout / "last-verified.json", json.dumps({"verified_at": 1e30}))
            ro_result = tool.analyze_native_rollout(rollout, win_start, win_end)
            self.assertEqual(ro_result["verifications_in_window"], 0)


if __name__ == "__main__":
    unittest.main()
