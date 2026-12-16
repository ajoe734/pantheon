"""Fail-closed proofs for the canonical review-before-merge gate.

The regression fixtures replay eleven live 2026-07-26 governance failures
from recorded canonical state: the premature auto-merges of Pantheon PRs
#4212, #4213 and #4214, the seven later events on PRs #4217, #4222, #4225
(auto-merge enable, then direct merge), #4226, #4227 and #4230, and the
still-armed auto-merge request Human/Ops found on the BEHIND PR #4201. They
are data only: no test impersonates the owner or the reviewer, and nothing
here writes canonical status, activity, or GitHub state.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / ".orchestrator"))

import common as orchestrator_common
from scripts.git import auto_integrator
from scripts.git import task_review_merge_gate as gate
from scripts.git.test_auto_integrator import FakeRunner, completed


NOW = datetime(2026, 7, 26, 22, 0, 0, tzinfo=timezone.utc)


def task_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "id": "ABC-001",
        "title": "Ready",
        "status": "review_approved",
        "owner": "Codex",
        "reviewer": "Claude",
    }
    row.update(overrides)
    return row


def approval_binding(**overrides: Any) -> dict[str, Any]:
    """The PR identity `ai_status.py::command_approve` stamps on an approval."""

    binding = {
        "pr": 100,
        "head_sha": "b" * 40,
        "head_branch": "task/ABC-001",
        "base": "dev",
    }
    binding.update(overrides)
    return binding


def approval_event(**overrides: Any) -> dict[str, Any]:
    event = {
        "ts": "2026-07-26T12:00:00Z",
        "agent": "Claude",
        "type": "review_approved",
        "task_id": "ABC-001",
        "message": "Independent review approved the exact head.",
        "review_binding": approval_binding(),
    }
    event.update(overrides)
    return event


def operator_acceptance_event(**overrides: Any) -> dict[str, Any]:
    """A distinct Human/Ops exact-head acceptance, never reviewer evidence."""

    binding = dict(overrides.pop("review_binding", approval_binding()))
    evidence = {
        "repository": "ajoe734/pantheon",
        "pr": binding["pr"],
        "head_sha": binding["head_sha"],
        "head_branch": binding["head_branch"],
        "base": binding["base"],
        "decision": "operator-accept",
        "actor": "Human/Ops",
        "mode": "operator_exact_head",
        "operator_acceptance_proof_ref": (
            "refs/tags/pantheon-review/operator-accept/" + binding["head_sha"]
        ),
    }
    evidence.update(overrides.pop("operator_acceptance", {}))
    event = {
        "ts": "2026-07-26T12:00:00Z",
        "agent": "Human/Ops",
        "type": "operator_accepted",
        "task_id": "ABC-001",
        "message": "Human/Ops accepted this exact head.",
        "review_binding": binding,
        "operator_acceptance": evidence,
    }
    event.update(overrides)
    return event


def research_refusals_events(note: str | None = None) -> list[dict[str, Any]]:
    """Project the nine real #1144 audit events named in this task's brief.

    Extracted read-only from coordination-root/archive/logs on 2026-12-01.
    Messages, timestamps, actors and exact review identity are unchanged;
    worker transport/lease fields are omitted. An override replaces only the
    16:43Z note to prove the same history with an actual review instruction.
    """
    events = [{'ts': '2026-11-30T15:19:36Z',
      'agent': 'Codex',
      'type': 'handoff',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'message': 'Handoff to Claude2: PR #1144 head dcc5539e54c7c241b5c4b768f05ac5e1bc391ce3 ready for '
                 'exact-head review: all nine hosted run shapes and four consumers covered in both '
                 'locales; 86 tests, typecheck, focused eslint and live-config build passed. '
                 'Functional evidence committed; hosted acceptance reserved for coordinator after '
                 'release. No new requests/jobs/writers; auto-merge off.',
      'event_id': 'ai-status-event-c76bbdce461b6373112dc7087ecb4f4d0b072ec4924b794550bb8ae82bbfc5b5'},
     {'ts': '2026-11-30T15:23:47Z',
      'agent': 'Claude2',
      'type': 'review_approved',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'message': 'Independent review of PR #1144 head dcc5539: three refusal tokens added to '
                 'KNOWN_REASON_TOKENS with zh-TW/en-US sentences only under research.demand.reasons; '
                 "parsing reads header before first ';' (also in Alpha Factory reason selection); "
                 'survivorship names only false coverage flags, no raw code; over_limit shows '
                 'symbols/days/cap, over_memory no byte counts; completed zero-try memory/limit cards '
                 'show muted stop sentence, attempted cards none. Reran 6 focused suites 86/86 pass, '
                 'typecheck pass. diff_budget: production +39/-5 net +34, test +189/-0 net +189, '
                 'docs/evidence +104 net +104, exit 0. No test deletions; no new request/job/writer; '
                 "auto-merge off. Nit: completed-stop regex requires a ':' detail after the token "
                 '(hosted shapes always carry it). Hosted acceptance reserved for coordinator.',
      'review_binding': {'base': 'dev',
                         'head_branch': 'task/FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
                         'head_sha': 'dcc5539e54c7c241b5c4b768f05ac5e1bc391ce3',
                         'pr': 1144},
      'event_id': 'ai-status-event-ac4179f67b0a7ac3bfde013e2da0ac82cf55538d9e1ae486cc838ac7be6a76eb'},
     {'ts': '2026-11-30T15:39:16Z',
      'agent': 'Human/Ops',
      'type': 'note',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'message': '2026-11-30 Human/Ops tooling residual on reviewed FE PR #1144 exact head '
                 'dcc5539e54c7. The existing #7478 problem-register case recurred in execute-plans. '
                 'Workflow_dispatch runs 46449815551, 46450110534 and 46451064059 were cancelled as '
                 'the integrator re-dispatched the same verified proof on its next cycles. Run '
                 '46452022971 ultimately published the SUCCESS context at 15:35:34Z and the two '
                 'Component merge gates are progressing. The frontend workflow '
                 '.github/workflows/pantheon-canonical-review-gate.yml is missing run-name. Its '
                 'generic display title prevents existing outstanding_gate_dispatch_wait from '
                 'recognizing a queued exact-head run. Read-only reproduction found no matching run '
                 'for the real pending title. The exact-head run title made the installed predicate '
                 'return the existing pending run and excluded an unrelated head. Attach the incident '
                 'to AUTO-INTEGRATOR-GATE-REDISPATCH-LIVELOCK-20261117 (#7478). The workflow metadata '
                 'correction belongs to that tooling class. Evidence '
                 '/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/fe-review-gate-redispatch-1144.c65vsilo/evidence.json '
                 'SHA256 7b794b62b00f75b0f5fe2e5cb4de0cfa12882e820f7984758ea1eb853b12195c.\n'
                 '\n'
                 'Previous exact-head product review:\n'
                 'Independent review of PR #1144 head dcc5539: three refusal tokens added to '
                 'KNOWN_REASON_TOKENS with zh-TW/en-US sentences only under research.demand.reasons; '
                 "parsing reads header before first ';' (also in Alpha Factory reason selection); "
                 'survivorship names only false coverage flags, no raw code; over_limit shows '
                 'symbols/days/cap, over_memory no byte counts; completed zero-try memory/limit cards '
                 'show muted stop sentence, attempted cards none. Reran 6 focused suites 86/86 pass, '
                 'typecheck pass. diff_budget: production +39/-5 net +34, test +189/-0 net +189, '
                 'docs/evidence +104 net +104, exit 0. No test deletions; no new request/job/writer; '
                 "auto-merge off. Nit: completed-stop regex requires a ':' detail after the token "
                 '(hosted shapes always carry it). Hosted acceptance reserved for coordinator.',
      'operator_mode': 'local_human_ops',
      'event_id': 'ai-status-event-58f586b46efbc5f61f7d8dd17d793f8a714485479d5775b79861c151a5395b58'},
     {'ts': '2026-11-30T15:54:59Z',
      'agent': 'Human/Ops',
      'type': 'completion_milestone',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'track': 'hosted',
      'status': 'external_wait',
      'message': 'Original hosted acceptance is pending the first exact hosted FE/BFF release '
                 'containing execute-plans PR #1144. For /management/experiments/rtask-20261125-014 '
                 'run the existing read-only readability-only acceptance. Require zero failed run '
                 'cards without a reason and no enum_code finding for template_search_unavailable, '
                 'survivorship_unattested, includes_delisted, includes_suspended, '
                 'market_evaluation_over_memory, or market_evaluation_over_limit. This track records '
                 'the existing acceptance clause; reviewed source and normal integration stay with the '
                 'existing owner/reviewer.',
      'operator_mode': 'local_human_ops',
      'event_id': 'ai-status-event-12904c6fcbca00ccf47ed454a242a536ed7d61d9d74d71071d76ad4a54e57924'},
     {'ts': '2026-11-30T15:57:02Z',
      'agent': 'Human/Ops',
      'type': 'completion_milestone',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'track': 'functional',
      'status': 'done',
      'message': 'Canonical integrator merged independently approved head '
                 'dcc5539e54c7c241b5c4b768f05ac5e1bc391ce3 in execute-plans dev as merge '
                 'dc895af410b1012ab25be65adae9e52cab547fa3 at 2026-11-30 15:55:15Z. GitHub shows all '
                 'four required contexts green, both exact-head Branch CI executions succeeded, and '
                 'the official canonical review context is SUCCESS. The served FE release is still the '
                 'earlier revision. Retain the original read-only readability proof after the first '
                 'exact release containing this merge.',
      'operator_mode': 'local_human_ops',
      'event_id': 'ai-status-event-76ae726e4ad9ac7668e48f9f95e99c9f5724906c517c4e8e0be13537b55bbeb6'},
     {'ts': '2026-11-30T15:57:42Z',
      'agent': 'Codex',
      'type': 'blocker',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'message': 'Blocked on Human/Ops: Owner finalize gate rejected done: declared hosted completion '
                 'must be done with evidence. PR #1144 approved head '
                 'dcc5539e54c7c241b5c4b768f05ac5e1bc391ce3 is merged into dev as '
                 'dc895af410b1012ab25be65adae9e52cab547fa3; exact approval, frozen manifest, merged '
                 'ancestry and clean worktree verified, no tests rerun. deployment.json still reports '
                 'prior FE 36e13adc2e7454017b07eb9b856c9a62d7d3a86e. Coordinator must obtain the exact '
                 'hosted FE/BFF release containing #1144, run existing read-only readability-only '
                 'acceptance for /management/experiments/rtask-20261125-014, attach evidence of zero '
                 'failed run cards without reason and absence of the six declared enum_code tokens, '
                 'and complete the canonical hosted track before owner done can succeed. No '
                 'source/review changes required.',
      'event_id': 'ai-status-event-c0b5cbaf0454c5f217d7cc354a74b169d59fa9eddb0b2f35e6b431f744f0bac9'},
     {'ts': '2026-11-30T16:43:23Z',
      'agent': 'Human/Ops',
      'type': 'note',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'message': 'FE_EXACT_WORKFLOW_RUN_NAME_RC1_7478. Existing RC1 integration case '
                 'AUTO-INTEGRATOR-GATE-REDISPATCH-LIVELOCK-20261117 / PR #7478. Frontend PR #1144 '
                 'experienced three verifier workflow cancellations after retry. The workflow still '
                 'uses a generic display title for exact-head dispatch. Exact pending run replay with '
                 'the existing integrator finds the run when the title includes the SHA and ignores a '
                 'different SHA. Original read-only evidence '
                 '/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/fe-review-gate-redispatch-1144.c65vsilo/evidence.json '
                 'SHA256 7b794b62b00f75b0f5fe2e5cb4de0cfa12882e820f7984758ea1eb853b12195c. Official '
                 'successful verifier '
                 'https://github.com/ajoe734/execute-plans/actions/runs/46452022971. The existing '
                 'frontend-owner and development-tooling scopes were checked for active work on this '
                 'workflow. | Existing product closeout: Owner finalize gate rejected done: declared '
                 'hosted completion must be done with evidence. PR #1144 approved head '
                 'dcc5539e54c7c241b5c4b768f05ac5e1bc391ce3 is merged into dev as '
                 'dc895af410b1012ab25be65adae9e52cab547fa3; exact approval, frozen manifest, merged '
                 'ancestry and clean worktree verified, no tests rerun. deployment.json still reports '
                 'prior FE 36e13adc2e7454017b07eb9b856c9a62d7d3a86e. Coordinator must obtain the exact '
                 'hosted FE/BFF release containing #1144, run existing read-only readability-only '
                 'acceptance for /management/experiments/rtask-20261125-014, attach evidence of zero '
                 'failed run cards without reason and absence of the six declared enum_code tokens, '
                 'and complete the canonical hosted track before owner done can succeed. No '
                 'source/review changes required.',
      'operator_mode': 'local_human_ops',
      'event_id': 'ai-status-event-eb509e000be4c7c48c16e5b6caa1d1d023e0d557787448fe7247a8bc80e7fd49'},
     {'ts': '2026-12-01T05:02:55Z',
      'agent': 'Human/Ops',
      'type': 'completion_milestone',
      'task_id': 'FE-RESEARCH-REASON-SEARCH-REFUSALS-20261130',
      'track': 'hosted',
      'status': 'done',
      'message': 'Hosted acceptance passed 2026-12-01 04:4xZ (coordinator 46610abf, read-only). Root '
                 '35 run 46559577049 (backend d1a21275a, frontend 84ab15494, completed success 05:02Z; '
                 'FE link 20261201T043510Z-84ab1549435b stayed after the verdict) serves execute-plans '
                 'merge dc895af410b1012ab25be65adae9e52cab547fa3 of approved head '
                 'dcc5539e54c7c241b5c4b768f05ac5e1bc391ce3 (84ab15494 is 21 commits ahead and 0 '
                 'behind). Command: node scripts/accept-management-hosted-production.mjs '
                 '--readability-only true --routes /management/experiments/rtask-20261125-014 with a '
                 '30-minute dev-login viewer token as BFF_AUTH_TOKEN and PANTHEON_TENANT_ID '
                 'tenant-dev. Report: 0 failed research runs without a reason; enum_code 0 pages 0 '
                 'occurrences (12 occurrences before on FE 36e13adc2 with template_search_unavailable '
                 'survivorship_unattested includes_delisted includes_suspended); none of the six '
                 'declared codes present. DOM read of the same page: 9 cards; the 3 survivorship '
                 'refusals (rrun-20261129-038 rrun-20261129-040 rrun-20261130-042) read the plain '
                 'survivorship sentence with no raw code; completed zero-try rrun-20261128-034 shows '
                 'the memory stop sentence and rrun-20261129-036 shows 60 symbols 485 days over the '
                 '5200 symbol-day cap; other cards unchanged. Report sha256 '
                 '318c680426ad058eab3ec8a7689c6a76f9d1187222e9663beb9b6494016d45e6 kept by the '
                 'coordinator.',
      'operator_mode': 'local_human_ops',
      'event_id': 'ai-status-event-f762bdf0603f3e741e1f3d8cb291e971358b567619fbec2d38af473ee0962f0d'}]
    if note is not None:
        events[-2]["message"] = note
    return events


def pr_8304_audit_events(note: str | None = None) -> list[dict[str, Any]]:
    """Sanitized projection of the real Dec 3 #8304 audit events up to 03:33:08Z.

    Extracted read-only from coordination-root/ai-activity-log.jsonl on
    2026-12-03. Preserves timestamps, actors, messages, exact review binding,
    operator mode and event ids while omitting worker transport/lease metadata.
    An optional ``note`` replaces only the 03:33:08Z note message so the same
    history can be tested with real directives or mixed notes.
    """
    events: list[dict[str, Any]] = [
        {
            "ts": "2026-12-03T03:16:56Z",
            "agent": "Antigravity2",
            "type": "handoff",
            "task_id": "OPS-REVIEW-AUDIT-TASK-SCOPED-PAYLOAD-20261203",
            "message": (
                "Handoff to Codex: Scoped approval audit replay payloads to one task in "
                "PR #8304 (head 523edba60d13dc05b73778ce7b76c84343b5fd98). Reused "
                "_build_logical_activity_snapshot_unlocked and stream_logical_activity "
                "with canonical task_id filtering on logical_entries while retaining "
                "all-event seen_events/source_events/file_digests/collapse_events, "
                "strict JSON/overlap/source-stability validation before first yield, "
                "no recent-event cap, and unchanged full-history reader. Verified 322 "
                "passed (137 subtests) across test_common.py, test_task_review_merge_gate.py, "
                "and test_canonical_review_check.py; 5 passed (6 subtests) on "
                "test_ai_status.py -k resume_integration; bounded-fixture SQLite spool "
                "21,319,680 B -> 790,528 B (-96.29%, -99.98% payload bytes) with 0 "
                "remaining temp files; attached to RC3 WP3.1 in "
                "docs/operations/problem-register.md. Ready for independent Codex review."
            ),
            "event_id": "ai-status-event-ac586e09eeb79485ed395ecab7834398296cbcc4b408afa5f80cbf6660163f53",
        },
        {
            "ts": "2026-12-03T03:22:51Z",
            "agent": "Codex",
            "type": "review_approved",
            "task_id": "OPS-REVIEW-AUDIT-TASK-SCOPED-PAYLOAD-20261203",
            "message": (
                "Independent Codex review approved PR #8304 exact head "
                "523edba60d13dc05b73778ce7b76c84343b5fd98 and frozen manifest blob "
                "be34cd48b7a8dfcfd4878754160ea8f538f2adfe. Payload filtering occurs only "
                "after all-event identity/digest validation; full-history and "
                "commit-bounded readers, archive chronology/overlap, strict JSON, "
                "source-stability-before-first-yield, cleanup and exact-head authority "
                "remain intact. Rotation parity covers approval, reopen, do-not-merge, "
                "blocker/resume and reapproval without a recent cap; unrelated "
                "malformed/conflicting data fails closed. Independent pytest: 322 "
                "passed/137 subtests for common, task_review_merge_gate and "
                "canonical_review_check; resume_integration 5 passed/6 subtests; "
                "diff --check clean. Independent bounded fixture: 41 sources, 5010 "
                "events, 9 retained task payloads, all 5010 seen/source identities "
                "retained, SQLite 21233664 -> 704512 bytes (-96.68%), equal "
                "ApprovalRecord, zero remaining temp files. RC3 WP3.1 incident and "
                "existing temporary-file cadence/ownership/cleanup documented. "
                "Required diff_budget exit 0: production +49/-12 net +37; test "
                "+661/-0 net +661; docs/evidence +144/-0 net +144. No residual "
                "findings. Source review approved; integration and runtime promotion "
                "remain separate delivery steps."
            ),
            "review_binding": {
                "base": "dev",
                "head_branch": "task/OPS-REVIEW-AUDIT-TASK-SCOPED-PAYLOAD-20261203",
                "head_sha": "523edba60d13dc05b73778ce7b76c84343b5fd98",
                "pr": 8304,
            },
            "event_id": "ai-status-event-c494e9c97180f544669f204bf042ae69af20621ea690f8e242c53c24a27b814b",
        },
        {
            "ts": "2026-12-03T03:33:08Z",
            "agent": "Human/Ops",
            "type": "note",
            "task_id": "OPS-REVIEW-AUDIT-TASK-SCOPED-PAYLOAD-20261203",
            "message": (
                "DEC03_PR8304_ACTUAL_ARCHIVED_TASK_REPLAY. A read-only independent "
                "check of #8304 exact head 523edba60 ran the candidate validated "
                "snapshot and approval interpretation over the real canonical archived "
                "#8292 history through the existing shared audit lock. The task-scoped "
                "scratch SQLite fit at 23,498,752 bytes; validation kept all 48,383 "
                "event identities and stored only 50 task payloads. It recovered "
                "genuine Codex approval for PR 8292 head "
                "969a20b85bdbee1ebd5acd6f64c2a6f0cbd79b80 with no scan/binding error; "
                "same task whose native closeout previously hit disk full. Reading and "
                "validation only, no journal or deployed command-runtime changes. "
                "Evidence /tmp/pantheon-delivery-audit-20261201/"
                "pr8304-523edba60-real-task-audit-readback-20261203.json. Original "
                "required checks/integration/runtime promotion remain authoritative.\n\n"
                "Independent Codex review approved PR #8304 exact head "
                "523edba60d13dc05b73778ce7b76c84343b5fd98 and frozen manifest blob "
                "be34cd48b7a8dfcfd4878754160ea8f538f2adfe. Payload filtering occurs only "
                "after all-event identity/digest validation; full-history and "
                "commit-bounded readers, archive chronology/overlap, strict JSON, "
                "source-stability-before-first-yield, cleanup and exact-head authority "
                "remain intact. Rotation parity covers approval, reopen, do-not-merge, "
                "blocker/resume and reapproval without a recent cap; unrelated "
                "malformed/conflicting data fails closed. Independent pytest: 322 "
                "passed/137 subtests for common, task_review_merge_gate and "
                "canonical_review_check; resume_integration 5 passed/6 subtests; "
                "diff --check clean. Independent bounded fixture: 41 sources, 5010 "
                "events, 9 retained task payloads, all 5010 seen/source identities "
                "retained, SQLite 21233664 -> 704512 bytes (-96.68%), equal "
                "ApprovalRecord, zero remaining temp files. RC3 WP3.1 incident and "
                "existing temporary-file cadence/ownership/cleanup documented. "
                "Required diff_budget exit 0: production +49/-12 net +37; test "
                "+661/-0 net +661; docs/evidence +144/-0 net +144. No residual "
                "findings. Source review approved; integration and runtime promotion "
                "remain separate delivery steps."
            ),
            "operator_mode": "local_human_ops",
            "event_id": "ai-status-event-3512725bb54628a2b60f9218100dcabb85638cfe064ffb6157d3f487dfa64b74",
        },
    ]
    if note is not None:
        events[-1]["message"] = note
    return events


def exact_head_rest_merge(head: str = "b" * 40) -> list[str]:
    return [
        "gh",
        "api",
        "--method",
        "PUT",
        "repos/ajoe734/pantheon/pulls/100/merge",
        "-f",
        f"sha={head}",
        "-f",
        "merge_method=merge",
    ]


def integration_resume_event(**overrides: Any) -> dict[str, Any]:
    event = {
        "ts": "2026-07-26T13:00:00Z",
        "agent": "Human/Ops",
        "type": "integration_resumed",
        "task_id": "ABC-001",
        "message": "Resume exact reviewed PR after writable integrator recovery.",
        "operator_mode": "local_human_ops",
    }
    event.update(overrides)
    return event


#: The PR identities `command_approve` would stamp on the live-regression
#: approvals below. The PR numbers, shas and branches are the recorded ones;
#: only the binding wrapper is new, because on 2026-07-26 nothing recorded it.
BINDING_4225 = {
    "pr": 4225,
    "head_sha": "3c2d883700afc3e92568a013bb8e11ec8539031b",
    "head_branch": "task/OPS-L12-TELEMETRY-DISCOVERY-IMPORT-001",
    "base": "dev",
}
BINDING_4227 = {
    "pr": 4227,
    "head_sha": "5fb21c80ba21fcdfd9f304d66b57f56362f9dc60",
    "head_branch": "task/SUP-COMMAND-RUNTIME-REFRESH-001",
    "base": "dev",
}
BINDING_4230 = {
    "pr": 4230,
    "head_sha": "1bb2b839bad3258d7c5fe353e957e6a5fec08545",
    "head_branch": "task/OPS-CI-PR-TRAILER-RANGE-001",
    "base": "dev",
}


def open_pr(**overrides: Any) -> dict[str, Any]:
    pr = {
        "number": 100,
        "url": "https://github.example/pr/100",
        "headRefName": "task/ABC-001",
        "headRefOid": "b" * 40,
        "baseRefName": "dev",
        "isDraft": False,
        "state": "OPEN",
        "mergeStateStatus": "CLEAN",
        "commits": [{"oid": "b" * 40, "committedDate": "2026-07-26T11:30:00Z"}],
        "statusCheckRollup": [
            {"name": "Commit trailers", "conclusion": "SUCCESS"},
            {"name": "Runtime mirror guard", "conclusion": "SUCCESS"},
            {"name": "Smoke acceptance", "conclusion": "SUCCESS"},
            {"name": "Service suites", "conclusion": "SUCCESS"},
            {"name": "Pantheon canonical review gate", "conclusion": "SUCCESS"},
        ],
    }
    pr.update(overrides)
    return pr


def decide(
    *,
    tasks: Sequence[Mapping[str, Any]] | None = None,
    events: Sequence[Mapping[str, Any]] | None = None,
    pr: Mapping[str, Any] | None = None,
    task_id: str = "ABC-001",
    now: datetime = NOW,
) -> gate.GateDecision:
    return gate.gate_for_task(
        task_id,
        pr if pr is not None else open_pr(),
        state={"tasks": list(tasks if tasks is not None else [task_row()])},
        events=list(events if events is not None else [approval_event()]),
        now=now,
    )


class PolicyResolutionTests(unittest.TestCase):
    def test_default_policy_is_review_before_merge(self) -> None:
        contract = gate.contract_from_task_row(task_row())

        self.assertEqual(contract.policy, gate.POLICY_REVIEW_BEFORE_MERGE)
        self.assertTrue(contract.requires_independent_review)

    def test_declared_merge_then_review_is_refused_with_independent_reviewer(self) -> None:
        contract = gate.contract_from_task_row(task_row(merge_policy="merge_then_review"))

        self.assertEqual(contract.policy, gate.POLICY_REVIEW_BEFORE_MERGE)
        self.assertFalse(contract.declaration_honored)
        self.assertIn("independent reviewer", contract.declaration_detail)

    def test_declared_merge_then_review_is_preserved_when_contract_permits(self) -> None:
        contract = gate.contract_from_task_row(
            task_row(merge_policy="merge-then-review", reviewer="Codex")
        )

        self.assertEqual(contract.policy, gate.POLICY_MERGE_THEN_REVIEW)
        self.assertTrue(contract.declaration_honored)

    def test_merge_then_review_task_may_merge_without_approval(self) -> None:
        decision = decide(
            tasks=[task_row(status="in_progress", reviewer="Codex", merge_policy="merge_then_review")],
            events=[],
        )

        self.assertTrue(decision.allow_merge)
        self.assertTrue(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "merge_then_review_permitted")

    def test_unknown_declaration_falls_back_to_gated_default(self) -> None:
        contract = gate.contract_from_task_row(task_row(merge_policy="merge_whenever"))

        self.assertEqual(contract.policy, gate.POLICY_REVIEW_BEFORE_MERGE)
        self.assertIn("unknown declared merge policy", contract.declaration_detail)


class ApprovedPathTests(unittest.TestCase):
    def test_pr_1144_history_preserves_approval_and_recovers_only_the_blocker(self) -> None:
        events = research_refusals_events()
        original = json.dumps(events, sort_keys=True)
        task_id = events[0]["task_id"]
        binding = events[1]["review_binding"]
        task = task_row(id=task_id, reviewer="Claude2", review_binding=binding)
        now = datetime(2026, 12, 1, 5, 4, tzinfo=timezone.utc)
        pr = open_pr(number=1144, headRefName=binding["head_branch"],
                     headRefOid=binding["head_sha"], commits=[{
                         "oid": binding["head_sha"], "committedDate": "2026-11-30T15:18:00Z",
                     }])
        # The diagnostic note before the environment blocker leaves merge open.
        record = gate.load_approval_record(task_id, events=events[:5])
        self.assertFalse(record.revoked)
        self.assertTrue(decide(tasks=[task], events=events[:5], pr=pr, task_id=task_id, now=now).allow_merge)
        # The full real history still requires the existing blocker recovery.
        record = gate.load_approval_record(task_id, events=events)
        self.assertTrue(record.revoked)
        self.assertEqual(record.revocation_type, "blocker")
        self.assertFalse(record.non_resumable_revocation)
        self.assertEqual(gate.integration_resume_error(task, record), "")
        self.assertFalse(decide(tasks=[task], events=events, pr=pr, task_id=task_id, now=now).allow_merge)
        resumed = events + [integration_resume_event(
            task_id=task_id, ts="2026-12-01T05:03:00Z")]
        self.assertFalse(gate.load_approval_record(task_id, events=resumed).revoked)
        self.assertTrue(decide(tasks=[task], events=resumed, pr=pr, task_id=task_id, now=now).allow_merge)
        self.assertEqual(json.dumps(events, sort_keys=True), original)

    def test_pr_1144_history_with_an_instruction_stays_non_resumable(self) -> None:
        for message in (
            *gate.REVOCATION_NOTE_MARKERS,
            "DO NOT MERGE until the hosted probe passes",
            "do-not-merge: head drift on the PR",
            "Changes required: tests miss the hosted shape",
            "changes requested on head abc1234",
        ):
            with self.subTest(message=message):
                events = research_refusals_events(message)
                task_id = events[0]["task_id"]
                binding = events[1]["review_binding"]
                task = task_row(id=task_id, reviewer="Claude2", review_binding=binding)
                record = gate.load_approval_record(task_id, events=events)
                self.assertEqual(record.revocation_type, "note:do_not_merge")
                self.assertTrue(record.non_resumable_revocation)
                self.assertIn("non-resumable", gate.integration_resume_error(task, record))
                pr = open_pr(number=1144, headRefName=binding["head_branch"],
                             headRefOid=binding["head_sha"])
                decision = decide(tasks=[task], events=events, pr=pr, task_id=task_id,
                                  now=datetime(2026, 12, 1, 5, 4, tzinfo=timezone.utc))
                self.assertFalse(decision.allow_merge)
                self.assertEqual(decision.reason, "approval_revoked")

    def test_negated_notes_preserve_merge_and_resume_approval(self) -> None:
        task = task_row(review_binding=approval_binding())
        for message in (
            "No source/review changes required.",
            "No changes required.",
            "no code changes required for this head",
            "No further changes requested.",
            "Review finished without changes required.",
            "There are not any changes requested.",
            "There is nothing marked changes-required.",
            "No do-not-merge instruction remains.",
        ):
            with self.subTest(message=message):
                events = [approval_event(), {
                    "type": "note", "task_id": "ABC-001", "agent": "Human/Ops",
                    "ts": "2026-07-26T13:00:00Z", "message": message,
                }]
                record = gate.load_approval_record("ABC-001", events=events)
                self.assertFalse(record.revoked)
                self.assertFalse(record.non_resumable_revocation)
                self.assertEqual(gate.integration_resume_error(task, record), "")
                self.assertTrue(decide(events=events).allow_merge)

    def test_instruction_occurrences_cannot_be_hidden_by_other_negation(self) -> None:
        task = task_row(review_binding=approval_binding())
        for message in (
            "Hosted checks did not run so do not merge",
            "Not ready: changes requested",
            "Coverage is not sufficient so changes required",
            "Cannot approve without tests so changes required",
            "No changes required so do not merge until hosted checks pass",
            "No changes required changes requested on head abc1234",
            "Do not merge.",
            "DO NOT MERGE until the hosted probe passes",
            "do-not-merge: head drift on the PR",
            "Changes required: tests miss the hosted shape",
            "changes requested on head abc1234",
            "No source/review changes required. DO NOT MERGE until the probe passes",
            "No changes required; changes requested on head abc1234",
            "No changes required, but do not merge",
            "No changes required and do not merge",
            "No changes required\nchanges required: tests miss the hosted shape",
            "Changes required: no hosted test exists",
            "Do not merge; no changes required.",
        ):
            with self.subTest(message=message):
                events = [approval_event(), {
                    "type": "note", "task_id": "ABC-001", "agent": "Human/Ops",
                    "ts": "2026-07-26T13:00:00Z", "message": message,
                }]
                record = gate.load_approval_record("ABC-001", events=events)
                self.assertTrue(record.non_resumable_revocation)
                self.assertTrue(gate.integration_resume_error(task, record))
                self.assertFalse(decide(events=events).allow_merge)

    def test_pr_8304_recorded_commentary_note_preserves_approval_and_merge(self) -> None:
        events = pr_8304_audit_events()
        original = json.dumps(events, sort_keys=True)
        task_id = events[0]["task_id"]
        binding = events[1]["review_binding"]
        task = task_row(
            id=task_id,
            owner="Antigravity2",
            reviewer="Codex",
            review_binding=binding,
        )
        now = datetime(2026, 12, 3, 3, 45, tzinfo=timezone.utc)
        pr = open_pr(
            number=8304,
            headRefName=binding["head_branch"],
            headRefOid=binding["head_sha"],
            commits=[{"oid": binding["head_sha"], "committedDate": "2026-12-03T03:15:44Z"}],
        )

        record = gate.load_approval_record(task_id, events=events)
        self.assertTrue(record.present)
        self.assertFalse(record.revoked)
        self.assertFalse(record.non_resumable_revocation)
        self.assertEqual(gate.integration_resume_error(task, record), "")

        decision = decide(tasks=[task], events=events, pr=pr, task_id=task_id, now=now)
        self.assertTrue(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "exact_head_approved")
        self.assertEqual(json.dumps(events, sort_keys=True), original)

    def test_pr_8304_history_with_real_instruction_or_mixed_note_stays_non_resumable(self) -> None:
        recorded_note = pr_8304_audit_events()[-1]["message"]
        for message in (
            *gate.REVOCATION_NOTE_MARKERS,
            "DO NOT MERGE until the archived replay finishes",
            "do-not-merge: head drift on PR #8304",
            "Changes required: replay misses malformed archive line",
            "changes requested on head 523edba60",
            "Apply the do-not-merge marker to PR #8312 until CI passes.",
            "Keep the do-not-merge marker on this PR until the missing evidence is supplied.",
            'Set the "do-not-merge" state for this PR until CI passes.',
            "Tests cover approval, reopen, and do not merge pending independent review.",
            'Follow the "do-not-merge" marker in the prior review summary.',
            "Honor the do-not-merge marker in the prior review summary.",
            "The do-not-merge marker in the prior review summary is binding.",
            recorded_note + "\n\nDO NOT MERGE until staging check passes.",
            recorded_note + "\n\nChanges requested on head 523edba60.",
            recorded_note + "\n\nApply the do-not-merge marker to PR #8312 until CI passes.",
            recorded_note
            + "\n\nKeep the do-not-merge marker on this PR until the missing evidence is supplied.",
            recorded_note + '\n\nSet the "do-not-merge" state for this PR until CI passes.',
            recorded_note
            + "\n\nTests cover approval, reopen, and do not merge pending independent review.",
            recorded_note + '\n\nFollow the "do-not-merge" marker in the prior review summary.',
            recorded_note + "\n\nHonor the do-not-merge marker in the prior review summary.",
            recorded_note
            + "\n\nThe do-not-merge marker in the prior review summary is binding.",
        ):
            with self.subTest(message=message[:80]):
                events = pr_8304_audit_events(message)
                task_id = events[0]["task_id"]
                binding = events[1]["review_binding"]
                task = task_row(
                    id=task_id,
                    owner="Antigravity2",
                    reviewer="Codex",
                    review_binding=binding,
                )
                now = datetime(2026, 12, 3, 3, 45, tzinfo=timezone.utc)
                pr = open_pr(
                    number=8304,
                    headRefName=binding["head_branch"],
                    headRefOid=binding["head_sha"],
                    commits=[{"oid": binding["head_sha"], "committedDate": "2026-12-03T03:15:44Z"}],
                )
                record = gate.load_approval_record(task_id, events=events)
                self.assertTrue(record.revoked)
                self.assertEqual(record.revocation_type, "note:do_not_merge")
                self.assertTrue(record.non_resumable_revocation)
                self.assertIn("non-resumable", gate.integration_resume_error(task, record))
                decision = decide(tasks=[task], events=events, pr=pr, task_id=task_id, now=now)
                self.assertFalse(decision.allow_merge)
                self.assertEqual(decision.reason, "approval_revoked")
                resumed = events + [
                    integration_resume_event(
                        task_id=task_id,
                        ts="2026-12-03T03:46:00Z",
                        event_id="resume-must-not-clear-directive-hold",
                    )
                ]
                resumed_record = gate.load_approval_record(task_id, events=resumed)
                self.assertTrue(resumed_record.revoked)
                self.assertTrue(resumed_record.non_resumable_revocation)
                self.assertFalse(
                    decide(tasks=[task], events=resumed, pr=pr, task_id=task_id, now=now).allow_merge
                )

    def test_commentary_quotations_test_descriptions_and_lists_preserve_approval(self) -> None:
        task = task_row(review_binding=approval_binding())
        for message in (
            "Rotation parity covers approval, reopen, do-not-merge, blocker/resume and reapproval without a recent cap; unrelated malformed/conflicting data fails closed.",
            "Rotation parity covers approval, reopen, blocker/resume and do-not-merge without a recent cap.",
            "Regression tests verify do-not-merge, changes-required, and reopen cases.",
            "Unit test covers the do-not-merge scenario across rotations.",
            "Audit replay verifies the changes required marker across rotations.",
            "Test description mentions a changes requested case.",
            "Supported revocation markers include do not merge, do-not-merge, changes required, changes-required, and changes requested.",
            "Replay scenarios: approval, reopen, do-not-merge, blocker/resume, reapproval.",
            "Held cases such as do-not-merge or changes-required must not revoke approval.",
            "Held cases such as do not merge or changes required must not revoke approval.",
            "Tests cover approval/reopen/do-not-merge/reapproval parity.",
            "Tests cover approval, reopen, and do not merge.",
            "Tests cover approval, reopen, changes required, and blocker/resume.",
            "Unit test replays approval then commentary then do-not-merge and reapproval.",
            'The 16:43Z note quoted the "changes required" marker from the blocker.',
            "Regression checks the `do-not-merge` token in test descriptions.",
            "Quoted 'do-not-merge' in the prior review summary.",
            'Audit replay saw a false positive on the "do-not-merge" phrase in commentary.',
            'The note copied a review summary mentioning "do-not-merge" and "changes required".',
            "Matched the `changes-required` literal inside a test list.",
            'The "do-not-merge" marker matched a commentary note.',
            'The "changes requested" case stays non-resumable.',
            'Tests cover "approval", "reopen", "do-not-merge", and "reapproval".',
            "Tests verify `do-not-merge` and `changes required`.",
            'The audit log recorded a "do-not-merge" event in the test fixture.',
            "The do-not-merge test passed.",
            "Added a do not merge test for log rotation.",
            "Copied a review test summary listing a do-not-merge scenario.",
            'The "do-not-merge" marker in the prior review summary matched a commentary note.',
            "The do-not-merge marker in the prior review summary must not revoke approval.",
            "A do-not-merge scenario in test fixtures stays non-resumable.",
        ):
            with self.subTest(message=message):
                events = [
                    approval_event(),
                    {
                        "type": "note",
                        "task_id": "ABC-001",
                        "agent": "Human/Ops",
                        "ts": "2026-07-26T13:00:00Z",
                        "message": message,
                    },
                ]
                record = gate.load_approval_record("ABC-001", events=events)
                self.assertFalse(record.revoked)
                self.assertFalse(record.non_resumable_revocation)
                self.assertEqual(gate.integration_resume_error(task, record), "")
                self.assertTrue(decide(events=events).allow_merge)

    def test_mixed_notes_and_ambiguous_or_directive_mentions_stay_conservative(self) -> None:
        task = task_row(review_binding=approval_binding())
        for message in (
            "Rotation parity covers approval, reopen, do-not-merge, blocker/resume and reapproval. Do not merge until CI passes.",
            "Rotation parity covers approval, reopen, do-not-merge, blocker/resume and reapproval; changes requested on head 523edba60.",
            "Tests cover approval, reopen, do-not-merge, but do not merge this PR yet.",
            "Quoted 'do-not-merge' from the test summary, so do not merge.",
            "Do not merge; tests cover approval, reopen, do-not-merge, and reapproval.",
            "The do-not-merge test failed, so do not merge.",
            "The do-not-merge test failed; changes required.",
            "Tests failed: do not merge",
            "Unit test failed so changes required",
            "Test coverage is incomplete: changes requested",
            "Regression test failed, do not merge",
            "Parity test fails: do-not-merge",
            "Changes required: add a test for do-not-merge",
            "Do not merge: rotation parity test failed",
            "Review check found a bug, changes requested",
            "Test check found missing coverage, do not merge",
            "Audit check saw stale data, do-not-merge",
            "Rotation parity check failed, do-not-merge",
            "Tests cover approval and do not merge PR #8304",
            "Tests cover approval, reopen, and do not merge this head",
            "Tests cover approval, reopen, do-not-merge: head drift on the PR",
            "Tests cover approval and do not merge.",
            "Tests cover approval, and do not merge.",
            "Tests cover approval and changes required.",
            "Tests cover approval, reopen, and do not merge without CI",
            "Tests cover approval, reopen, do-not-merge, and changes required on PR #8304.",
            "Tests cover approval (do not merge).",
            "Do not merge test PR #123",
            "Do not merge tests yet",
            "Required actions: do not merge, changes required",
            "Hold reasons: do-not-merge, missing evidence",
            "Review findings: missing tests, changes required",
            "do-not-merge, changes-required",
            "approval, reopen, do-not-merge",
            '"do not merge"',
            "`do-not-merge`",
            'Reviewer wrote: "Do not merge this head"',
            'Reviewer said "do not merge"',
            'Operator note: "changes required on PR #8304"',
            'Hold: "do-not-merge"',
            'Verdict: "changes required"',
            'Decision: "changes requested"',
            'Reviewer quoted "do not merge PR #4225"',
            'The audit note quoted "changes required on head abc1234"',
            'The audit log recorded a "do-not-merge" decision for PR #8304.',
            'The reviewer recorded a "do-not-merge" decision for PR #8304.',
            'The audit note says: "do not merge"',
            'Quoted "do not merge", and do not merge.',
            'Tests cover "do-not-merge", and do not merge.',
            'The review quoted "do-not-merge" and also said do not merge.',
            "Note: do-not-merge",
            "Review: changes required",
            "Status: changes-required",
            "PR #8304: do not merge",
            "Hold (do not merge)",
            "PR #8304 (do-not-merge)",
            "The prior note had do-not-merge",
            "Human/Ops posted a do-not-merge note",
            "Reviewer added a changes-required note",
            "Retain do-not-merge on PR #8304",
            "Tests check do not merge",
            "Apply the do-not-merge marker to PR #8312 until CI passes.",
            "Keep the do-not-merge marker on this PR until the missing evidence is supplied.",
            'Set the "do-not-merge" state for this PR until CI passes.',
            "Tests cover approval, reopen, and do not merge pending independent review.",
            "Apply the do-not-merge marker.",
            "Keep the do-not-merge marker.",
            'Set the "do-not-merge" state.',
            'Keep the "do-not-merge" marker on this PR.',
            "Leave the changes-required marker on this head until tests pass.",
            "Add a do-not-merge marker to PR #8312.",
            "Enforce the do-not-merge marker on this branch.",
            'Apply the "do-not-merge marker" to PR #8312 until CI passes.',
            'Put PR #8312 in "do-not-merge" state.',
            "The do-not-merge marker applies to PR #8312.",
            "The do-not-merge marker stays active until CI passes.",
            'The "do-not-merge" state remains active on PR #8312.',
            "The do-not-merge marker.",
            'The "do-not-merge" state.',
            'Quoted "do-not-merge" and applied it to PR #8312.',
            'Tests cover "do-not-merge" pending independent review.',
            'Tests verify "do-not-merge" on PR #8312.',
            'The audit log recorded a "do-not-merge" event on PR #8312.',
            "Keep the do-not-merge test on this PR until CI passes.",
            "The do-not-merge test failed.",
            "Tests cover approval, reopen, and do-not-merge pending independent review.",
            "Tests cover approval, reopen, and changes required pending independent review.",
            "Tests cover approval, reopen, and do not merge yet.",
            "Tests cover approval, reopen, and do not merge without review.",
            "Tests cover approval, reopen, and do not merge on this PR.",
            "Tests cover approval, reopen, do-not-merge, and hold until CI passes.",
            "Tests cover approval, reopen, do-not-merge, blocker/resume and reapproval pending independent review.",
            "Tests cover approval, reopen, and reapproval, do not merge.",
            "Tests cover approval, reopen, do not merge.",
            "No source/review changes required. Apply the do-not-merge marker to PR #8312 until CI passes.",
            'No changes required. Set the "do-not-merge" state for this PR until CI passes.',
            "Tests cover approval, reopen, do-not-merge, but keep the do-not-merge marker on this PR until CI passes.",
            'Follow the "do-not-merge" marker in the prior review summary.',
            "Honor the do-not-merge marker in the prior review summary.",
            "The do-not-merge marker in the prior review summary is binding.",
            'The "do-not-merge" marker in the prior review summary is binding.',
            "The do-not-merge marker from the blocker is binding.",
            "The do-not-merge marker in the prior review summary stands.",
            "The do-not-merge marker in the prior review summary.",
            'The "do-not-merge" marker in the prior review summary.',
            'Obey the "do-not-merge" marker in the prior review summary.',
            "Respect the do-not-merge marker in the prior review summary.",
            'Check the "do-not-merge" marker in the prior review summary.',
            "Verify the do-not-merge marker in the prior review summary.",
            'Follow the "do-not-merge marker" in the prior review summary.',
            'The "do-not-merge marker" in the prior review summary is binding.',
            'Quoted "do-not-merge" in the prior review summary is binding.',
            'The 16:43Z note quoted the "changes required" marker from the blocker and it is binding.',
            "Unit test covers the do-not-merge scenario and it is binding.",
            'Tests cover "do-not-merge" and it is binding.',
            'The "do-not-merge" marker matched a commentary note and is binding.',
            "Added a do not merge test that is binding.",
            'The audit log recorded a "do-not-merge" event in the prior review summary.',
            'The audit log recorded a "do-not-merge" event.',
            "Follow the replay scenarios: approval, reopen, do-not-merge.",
            "Honor held cases such as do-not-merge or changes-required.",
            "Held cases such as do-not-merge or changes-required are binding.",
            "Verify approval, reopen, and do-not-merge.",
            "Audit note check the do-not-merge marker in the prior review summary.",
            "Tests cover approval, reopen, do-not-merge, and follow the prior marker.",
            'No source/review changes required. Follow the "do-not-merge" marker in the prior review summary.',
            "No changes required. The do-not-merge marker in the prior review summary is binding.",
        ):
            with self.subTest(message=message):
                events = [
                    approval_event(),
                    {
                        "type": "note",
                        "task_id": "ABC-001",
                        "agent": "Human/Ops",
                        "ts": "2026-07-26T13:00:00Z",
                        "message": message,
                    },
                ]
                record = gate.load_approval_record("ABC-001", events=events)
                self.assertTrue(record.revoked)
                self.assertEqual(record.revocation_type, "note:do_not_merge")
                self.assertTrue(record.non_resumable_revocation)
                self.assertTrue(gate.integration_resume_error(task, record))
                self.assertFalse(decide(events=events).allow_merge)
                resumed = events + [
                    integration_resume_event(ts="2026-07-26T13:05:00Z")
                ]
                self.assertTrue(gate.load_approval_record("ABC-001", events=resumed).revoked)
                self.assertFalse(decide(events=resumed).allow_merge)

    def test_replay_approval_commentary_genuine_rejection_and_later_reapproval(self) -> None:
        base_events = pr_8304_audit_events()
        task_id = base_events[0]["task_id"]
        binding = base_events[1]["review_binding"]
        task = task_row(
            id=task_id,
            owner="Antigravity2",
            reviewer="Codex",
            review_binding=binding,
        )
        pr = open_pr(
            number=8304,
            headRefName=binding["head_branch"],
            headRefOid=binding["head_sha"],
            commits=[{"oid": binding["head_sha"], "committedDate": "2026-12-03T03:15:44Z"}],
        )
        now = datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)
        genuine_rejection = {
            "ts": "2026-12-03T03:40:00Z",
            "agent": "Human/Ops",
            "type": "note",
            "task_id": task_id,
            "message": "DO NOT MERGE PR #8304 at head 523edba60; changes required.",
            "operator_mode": "local_human_ops",
            "event_id": "ai-status-event-genuine-hold-8304",
        }
        reapproval = {
            "ts": "2026-12-03T03:57:01Z",
            "agent": "Codex",
            "type": "review_approved",
            "task_id": task_id,
            "message": "Independent Codex reapproval of exact PR #8304 head 523edba60.",
            "review_binding": dict(binding),
            "event_id": "ai-status-event-4b631c045cac6bda3b15add0547857f54ce1aa9b97231421bf968d2250934420",
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "ai-activity-log.jsonl"

            def append_and_rotate(batch: list[dict[str, Any]], *, rotate: bool = True) -> None:
                with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
                    orchestrator_common.append_activity_log_entries_unlocked(log_path, batch)
                    if rotate:
                        orchestrator_common.rotate_activity_log_unlocked(log_path, max_bytes=1)

            def read_both() -> tuple[gate.ApprovalRecord, gate.ApprovalRecord]:
                full_rows = [
                    ev
                    for ev, _src, _ln in orchestrator_common.stream_logical_activity(log_path)
                ]
                full_rec = gate.load_approval_record(task_id, events=full_rows)
                scoped_rec = gate.load_approval_record(task_id, status_root=root)
                self.assertEqual(scoped_rec, full_rec)
                return scoped_rec, full_rec

            # Stage 1: initial independent cross-family approval (plus unrelated payload).
            append_and_rotate(
                [
                    {
                        "ts": "2026-12-03T03:10:00Z",
                        "agent": "Claude",
                        "type": "progress",
                        "task_id": "UNRELATED-TASK-001",
                        "message": "unrelated payload " + ("x" * 2048),
                        "event_id": "unrelated-before-approval",
                    },
                    base_events[0],
                    base_events[1],
                ]
            )
            rec1, _ = read_both()
            self.assertFalse(rec1.revoked)
            self.assertEqual(rec1.approved_at_text, "2026-12-03T03:22:51Z")
            self.assertTrue(
                gate.evaluate_gate(
                    gate.contract_from_task_row(task), rec1, pr, now=now
                ).allow_merge
            )

            # Stage 2: recorded #8304 audit commentary note does not revoke approval.
            append_and_rotate([base_events[2]])
            rec2, _ = read_both()
            self.assertFalse(rec2.revoked)
            self.assertEqual(rec2.approved_at_text, "2026-12-03T03:22:51Z")
            self.assertTrue(
                gate.evaluate_gate(
                    gate.contract_from_task_row(task), rec2, pr, now=now
                ).allow_merge
            )

            # Stage 3: genuine rejection note revokes approval non-resumably.
            append_and_rotate(
                [
                    genuine_rejection,
                    integration_resume_event(
                        task_id=task_id,
                        ts="2026-12-03T03:45:00Z",
                        event_id="resume-must-not-clear-genuine-hold",
                    ),
                ]
            )
            rec3, _ = read_both()
            self.assertTrue(rec3.revoked)
            self.assertEqual(rec3.revocation_type, "note:do_not_merge")
            self.assertTrue(rec3.non_resumable_revocation)
            self.assertIn("non-resumable", gate.integration_resume_error(task, rec3))
            dec3 = gate.evaluate_gate(gate.contract_from_task_row(task), rec3, pr, now=now)
            self.assertFalse(dec3.allow_merge)
            self.assertEqual(dec3.reason, "approval_revoked")

            # Stage 4: later independent reapproval on exact head restores merge.
            append_and_rotate([reapproval], rotate=False)
            rec4, _ = read_both()
            self.assertFalse(rec4.revoked)
            self.assertFalse(rec4.non_resumable_revocation)
            self.assertEqual(rec4.approved_at_text, "2026-12-03T03:57:01Z")
            self.assertEqual(rec4.reviewer, "Codex")
            dec4 = gate.evaluate_gate(gate.contract_from_task_row(task), rec4, pr, now=now)
            self.assertTrue(dec4.allow_merge)
            self.assertFalse(dec4.allow_auto_merge)
            self.assertEqual(dec4.reason, "exact_head_approved")

            # Exact-head, actor/cross-family, ordering, and terminal invariants remain enforced.
            mismatch_head = open_pr(
                number=8304,
                headRefName=binding["head_branch"],
                headRefOid="c" * 40,
                commits=[{"oid": "c" * 40, "committedDate": "2026-12-03T03:15:44Z"}],
            )
            self.assertEqual(
                gate.evaluate_gate(
                    gate.contract_from_task_row(task), rec4, mismatch_head, now=now
                ).reason,
                "declared_head_sha_mismatch",
            )
            wrong_actor_task = task_row(
                id=task_id, owner="Antigravity2", reviewer="Claude2", review_binding=binding
            )
            self.assertEqual(
                gate.evaluate_gate(
                    gate.contract_from_task_row(wrong_actor_task), rec4, pr, now=now
                ).reason,
                "approval_reviewer_mismatch",
            )
            same_actor_task = task_row(
                id=task_id, owner="Antigravity2", reviewer="Antigravity2", review_binding=binding
            )
            self.assertEqual(
                gate.evaluate_gate(
                    gate.contract_from_task_row(same_actor_task), rec4, pr, now=now
                ).reason,
                "no_independent_reviewer",
            )
            non_approved_task = task_row(
                id=task_id,
                owner="Antigravity2",
                reviewer="Codex",
                status="superseded",
                review_binding=binding,
            )
            self.assertEqual(
                gate.evaluate_gate(
                    gate.contract_from_task_row(non_approved_task), rec4, pr, now=now
                ).reason,
                "review_not_approved",
            )
            merged_before_reapproval = open_pr(
                number=8304,
                headRefName=binding["head_branch"],
                headRefOid=binding["head_sha"],
                state="MERGED",
                mergedAt="2026-12-03T03:50:00Z",
                commits=[{"oid": binding["head_sha"], "committedDate": "2026-12-03T03:15:44Z"}],
            )
            self.assertEqual(
                gate.evaluate_gate(
                    gate.contract_from_task_row(task), rec4, merged_before_reapproval, now=now
                ).reason,
                "merged_before_approval",
            )
            # Ordering invariant: a genuine hold after the reapproval revokes it again.
            reordered = base_events + [
                reapproval,
                {**genuine_rejection, "ts": "2026-12-03T03:58:00Z", "event_id": "hold-after-reapproval"},
            ]
            rec_late_hold = gate.load_approval_record(task_id, events=reordered)
            self.assertTrue(rec_late_hold.revoked)
            self.assertEqual(rec_late_hold.revocation_type, "note:do_not_merge")
            self.assertEqual(
                gate.evaluate_gate(
                    gate.contract_from_task_row(task), rec_late_hold, pr, now=now
                ).reason,
                "approval_revoked",
            )

    def test_replay_imperative_and_mixed_holds_revoke_and_require_reapproval(self) -> None:
        base_events = pr_8304_audit_events()
        task_id = base_events[0]["task_id"]
        binding = base_events[1]["review_binding"]
        task = task_row(
            id=task_id,
            owner="Antigravity2",
            reviewer="Codex",
            review_binding=binding,
        )
        pr = open_pr(
            number=8304,
            headRefName=binding["head_branch"],
            headRefOid=binding["head_sha"],
            commits=[{"oid": binding["head_sha"], "committedDate": "2026-12-03T03:15:44Z"}],
        )
        now = datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)
        directive_notes = (
            "Apply the do-not-merge marker to PR #8312 until CI passes.",
            "Keep the do-not-merge marker on this PR until the missing evidence is supplied.",
            'Set the "do-not-merge" state for this PR until CI passes.',
            "Tests cover approval, reopen, and do not merge pending independent review.",
            'Follow the "do-not-merge" marker in the prior review summary.',
            "Honor the do-not-merge marker in the prior review summary.",
            "The do-not-merge marker in the prior review summary is binding.",
        )
        for idx, directive_message in enumerate(directive_notes):
            with self.subTest(directive=directive_message), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                log_path = root / "ai-activity-log.jsonl"
                with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
                    orchestrator_common.append_activity_log_entries_unlocked(
                        log_path, base_events
                    )
                    orchestrator_common.rotate_activity_log_unlocked(log_path, max_bytes=1)
                    orchestrator_common.append_activity_log_entries_unlocked(
                        log_path,
                        [
                            {
                                "ts": "2026-12-03T03:40:00Z",
                                "agent": "Human/Ops",
                                "type": "note",
                                "task_id": task_id,
                                "message": directive_message,
                                "operator_mode": "local_human_ops",
                                "event_id": f"directive-hold-{idx}",
                            },
                            integration_resume_event(
                                task_id=task_id,
                                ts="2026-12-03T03:45:00Z",
                                event_id=f"resume-ignored-{idx}",
                            ),
                        ],
                    )

                full_rows = [
                    ev
                    for ev, _src, _ln in orchestrator_common.stream_logical_activity(log_path)
                ]
                scoped_rec = gate.load_approval_record(task_id, status_root=root)
                full_rec = gate.load_approval_record(task_id, events=full_rows)
                self.assertEqual(scoped_rec, full_rec)
                self.assertTrue(scoped_rec.revoked)
                self.assertEqual(scoped_rec.revocation_type, "note:do_not_merge")
                self.assertTrue(scoped_rec.non_resumable_revocation)
                self.assertIn("non-resumable", gate.integration_resume_error(task, scoped_rec))
                revoked_decision = gate.evaluate_gate(
                    gate.contract_from_task_row(task), scoped_rec, pr, now=now
                )
                self.assertFalse(revoked_decision.allow_merge)
                self.assertEqual(revoked_decision.reason, "approval_revoked")

                with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
                    orchestrator_common.append_activity_log_entries_unlocked(
                        log_path,
                        [
                            {
                                "ts": "2026-12-03T03:57:01Z",
                                "agent": "Codex",
                                "type": "review_approved",
                                "task_id": task_id,
                                "message": "Independent Codex reapproval after hold resolution.",
                                "review_binding": dict(binding),
                                "event_id": f"reapproval-after-hold-{idx}",
                            }
                        ],
                    )
                reapproved_rec = gate.load_approval_record(task_id, status_root=root)
                self.assertFalse(reapproved_rec.revoked)
                self.assertFalse(reapproved_rec.non_resumable_revocation)
                reapproved_decision = gate.evaluate_gate(
                    gate.contract_from_task_row(task), reapproved_rec, pr, now=now
                )
                self.assertTrue(reapproved_decision.allow_merge)
                self.assertFalse(reapproved_decision.allow_auto_merge)
                self.assertEqual(reapproved_decision.reason, "exact_head_approved")

    def test_diagnostic_rejection_words_are_not_review_decisions(self) -> None:
        for message in (
            "Owner done rejected by canonical commit metadata gate",
            "GitHub rejects the request due to an unavailable endpoint",
            "Documented revert procedure for a failed deploy",
        ):
            with self.subTest(message=message):
                self.assertTrue(decide(events=[approval_event(), {
                    "type": "note", "task_id": "ABC-001", "agent": "Codex",
                    "ts": "2026-07-26T13:00:00Z", "message": message,
                }]).allow_merge)

    def test_resume_and_merge_share_non_resumable_audit_decision(self) -> None:
        task = task_row(review_binding=approval_binding())
        for message in gate.REVOCATION_NOTE_MARKERS:
            events = [approval_event(), {
                "type": "note", "task_id": "ABC-001", "agent": "Claude",
                "ts": "2026-07-26T13:00:00Z", "message": message,
            }, {"type": "blocker", "task_id": "ABC-001", "agent": "Codex",
                "ts": "2026-07-26T14:00:00Z"}]
            with self.subTest(message=message):
                record = gate.load_approval_record("ABC-001", events=events)
                self.assertTrue(gate.integration_resume_error(task, record))
                self.assertFalse(decide(events=events).allow_merge)
        record = gate.load_approval_record("ABC-001", events=[approval_event(), {
            "type": "blocker", "task_id": "ABC-001", "agent": "Codex",
            "ts": "2026-07-26T14:00:00Z",
        }])
        self.assertEqual(gate.integration_resume_error(task, record), "")
        self.assertTrue(gate.integration_resume_error(
            task_row(review_binding=approval_binding(head_sha="c" * 40)), record))

    def test_exact_head_approval_allows_merge_but_never_auto_merge(self) -> None:
        decision = decide()

        self.assertTrue(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "exact_head_approved")
        self.assertEqual(decision.head_oid, "b" * 40)

    def test_reviewer_identity_is_compared_case_insensitively(self) -> None:
        decision = decide(events=[approval_event(agent="claude")])

        self.assertTrue(decision.allow_merge)


class OperatorExactHeadAcceptanceTests(unittest.TestCase):
    def test_exact_head_operator_acceptance_allows_merge_without_relabeling_reviewer(self) -> None:
        decision = decide(events=[operator_acceptance_event()])

        self.assertTrue(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "exact_head_operator_accepted")
        self.assertEqual(decision.approval["authority"], "operator_exact_head")
        self.assertEqual(decision.approval["reviewer"], "Human/Ops")
        self.assertIn("distinct operator exact-head acceptance", decision.detail)

    def test_operator_acceptance_from_non_human_ops_cannot_replace_review(self) -> None:
        decision = decide(events=[operator_acceptance_event(agent="Codex")])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_binding_unusable")
        self.assertIn("not recorded by Human/Ops", decision.detail)

    def test_operator_acceptance_proof_for_another_head_is_refused(self) -> None:
        decision = decide(
            events=[
                operator_acceptance_event(
                    operator_acceptance={
                        "operator_acceptance_proof_ref": (
                            "refs/tags/pantheon-review/operator-accept/" + "c" * 40
                        )
                    }
                )
            ]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_binding_unusable")
        self.assertIn("proof ref does not match", decision.detail)

    def test_operator_acceptance_recovers_after_environment_blocker_resume(self) -> None:
        decision = decide(
            events=[
                operator_acceptance_event(),
                {
                    "ts": "2026-07-26T12:30:00Z",
                    "agent": "AutoIntegrator",
                    "type": "blocker",
                    "task_id": "ABC-001",
                    "message": "temporary integration environment failure",
                },
                integration_resume_event(),
            ]
        )

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.reason, "exact_head_operator_accepted")

    def test_declared_exact_head_must_match_the_pr_head(self) -> None:
        decision = decide(tasks=[task_row(github={"head_sha": "c" * 40})])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "declared_head_sha_mismatch")

    def test_frozen_delivery_binding_precedes_stale_legacy_github_metadata(self) -> None:
        decision = decide(
            tasks=[
                task_row(
                    delivery_binding={"kind": "pull_request", **approval_binding()},
                    review_binding=approval_binding(),
                    github={
                        "head_sha": "c" * 40,
                        "head_branch": "task/ABC-001",
                    },
                )
            ]
        )

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.reason, "exact_head_approved")

    def test_review_binding_precedes_stale_legacy_github_for_migrated_task(self) -> None:
        decision = decide(
            tasks=[
                task_row(
                    review_binding=approval_binding(),
                    github={
                        "head_sha": "c" * 40,
                        "head_branch": "task/ABC-001",
                    },
                )
            ]
        )

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.reason, "exact_head_approved")

    def test_artifact_delivery_binding_cannot_fall_back_to_legacy_pr_metadata(self) -> None:
        decision = decide(
            tasks=[
                task_row(
                    delivery_binding={
                        "kind": "artifact_contract",
                        "contract_sha256": "a" * 64,
                    },
                    github={
                        "head_sha": "b" * 40,
                        "head_branch": "task/ABC-001",
                    },
                )
            ]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "declared_head_sha_mismatch")


class ApprovalBindingTests(unittest.TestCase):
    """The approval must name what it approved, and the gate must compare it.

    Before the binding existed the gate only asked "is the head newer than the
    approval?". That question cannot see a head *replaced* with an older
    commit, which is how an unreviewed commit stayed mergeable.
    """

    def test_pre_dated_head_replacement_is_refused(self) -> None:
        """The reported fail-open: approve `b...`, then swap in older `c...`.

        `c` was committed at 11:00, before the 12:00 approval, so every
        timestamp rule still held and the gate returned
        `allow_merge=True reason=exact_head_approved` for a commit no reviewer
        ever saw.
        """

        replaced = open_pr(
            headRefOid="c" * 40,
            commits=[{"oid": "c" * 40, "committedDate": "2026-07-26T11:00:00Z"}],
        )

        decision = decide(pr=replaced)

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "approval_head_mismatch")
        self.assertEqual(decision.approval["approved_head_sha"], "b" * 40)
        self.assertEqual(decision.head_oid, "c" * 40)
        self.assertTrue(decision.revoke_auto_merge)

    def test_task_brief_only_successor_is_rejected_without_a_fresh_review(self) -> None:
        """OPS-LEGACY-REVIEW-RETIRE-001: the generated-brief carry-forward
        exception is retired. A direct successor that changes only
        .orchestrator/task-briefs/ paths is still an unreviewed head -- it
        must be blocked exactly like any other unapproved successor, not
        silently approved through a task-brief classification.
        """

        successor = "d" * 40
        pr = open_pr(
            headRefOid=successor,
            commits=[{"oid": successor, "committedDate": "2026-07-26T12:05:00Z"}],
        )

        decision = decide(pr=pr)

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "approval_head_mismatch")
        self.assertEqual(decision.approval["approved_head_sha"], "b" * 40)
        self.assertEqual(decision.head_oid, successor)
        self.assertTrue(decision.revoke_auto_merge)

    def test_pre_dated_head_replacement_survives_a_matching_commit_history(self) -> None:
        """Rewriting the PR's commit list does not rebuild the approval."""

        decision = decide(
            pr=open_pr(
                headRefOid="c" * 40,
                commits=[
                    {"oid": "b" * 40, "committedDate": "2026-07-26T11:30:00Z"},
                    {"oid": "c" * 40, "committedDate": "2026-07-26T11:00:00Z"},
                ],
            )
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_mismatch")

    def test_unbound_approval_cannot_open_the_gate(self) -> None:
        """A legacy approval with no binding is unusable, not permissive."""

        event = approval_event()
        event.pop("review_binding")

        decision = decide(events=[event])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_binding_missing")
        self.assertFalse(decision.approval["binding_present"])

    def test_a_head_named_only_in_the_approval_message_is_not_a_binding(self) -> None:
        """Free text is not compared; only the recorded binding is."""

        event = approval_event(message=f"Approved head {'c' * 40}.")
        event.pop("review_binding")

        decision = decide(events=[event], pr=open_pr(headRefOid="c" * 40))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_binding_missing")

    def test_malformed_binding_is_unusable(self) -> None:
        decision = decide(
            events=[approval_event(review_binding=approval_binding(head_sha="b" * 12))]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_binding_unusable")
        self.assertIn("40-hex", decision.approval["binding_error"])

    def test_binding_without_a_pr_number_is_unusable(self) -> None:
        binding = approval_binding()
        binding.pop("pr")

        decision = decide(events=[approval_event(review_binding=binding)])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_binding_unusable")

    def test_binding_for_another_pr_blocks(self) -> None:
        """Two open PRs can carry the same head; the approval names only one."""

        decision = decide(events=[approval_event(review_binding=approval_binding(pr=101))])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_pr_mismatch")

    def test_binding_expecting_another_base_blocks(self) -> None:
        decision = decide(
            events=[approval_event(review_binding=approval_binding(base="master"))]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_base_mismatch")

    def test_binding_naming_another_head_branch_blocks(self) -> None:
        decision = decide(
            events=[approval_event(review_binding=approval_binding(head_branch="task/XYZ-009"))]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_branch_mismatch")

    def test_binding_head_sha_is_compared_case_insensitively(self) -> None:
        decision = decide(
            events=[approval_event(review_binding=approval_binding(head_sha="B" * 40))]
        )

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.reason, "exact_head_approved")

    def test_a_string_pr_number_still_binds(self) -> None:
        decision = decide(events=[approval_event(review_binding=approval_binding(pr="#100"))])

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.approval["approved_pr_number"], 100)

    def test_the_approved_decision_reports_what_it_was_bound_to(self) -> None:
        decision = decide()

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.approval["approved_head_sha"], "b" * 40)
        self.assertEqual(decision.approval["approved_pr_number"], 100)
        self.assertEqual(decision.approval["approved_base_branch"], "dev")
        self.assertIn("b" * 40, decision.detail)


class FailClosedTests(unittest.TestCase):
    def test_missing_task_state_blocks(self) -> None:
        decision = decide(tasks=[], events=[])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "task_state_unavailable")

    def test_unapproved_status_blocks(self) -> None:
        decision = decide(tasks=[task_row(status="in_progress")], events=[])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "review_not_approved")

    def test_missing_approval_record_blocks_even_when_row_says_approved(self) -> None:
        decision = decide(events=[])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_record_missing")

    def test_approval_by_another_agent_blocks(self) -> None:
        decision = decide(events=[approval_event(agent="Antigravity")])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_reviewer_mismatch")

    def test_reviewer_rejection_after_approval_blocks(self) -> None:
        decision = decide(
            events=[
                approval_event(),
                {
                    "ts": "2026-07-26T12:30:00Z",
                    "agent": "Claude",
                    "type": "reopen",
                    "task_id": "ABC-001",
                    "message": "Independent rejection: contract not satisfied.",
                },
            ]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_revoked")

    def test_reviewer_rebinding_after_approval_blocks(self) -> None:
        decision = decide(
            events=[
                approval_event(),
                {
                    "ts": "2026-07-26T12:30:00Z",
                    "agent": "Human/Ops",
                    "type": "assign",
                    "task_id": "ABC-001",
                    "message": "Assigned ABC-001 to Codex with reviewer Codex2",
                },
            ]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_revoked")

    def test_local_human_ops_resume_clears_only_a_later_blocker_revocation(self) -> None:
        decision = decide(
            events=[
                approval_event(),
                {
                    "ts": "2026-07-26T12:30:00Z",
                    "agent": "Codex",
                    "type": "blocker",
                    "task_id": "ABC-001",
                    "message": "Integrator lock is read-only in the worker sandbox.",
                },
                integration_resume_event(),
            ]
        )

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.reason, "exact_head_approved")

    def test_resume_without_local_human_ops_marker_does_not_clear_blocker(self) -> None:
        decision = decide(
            events=[
                approval_event(),
                {
                    "ts": "2026-07-26T12:30:00Z",
                    "agent": "Codex",
                    "type": "blocker",
                    "task_id": "ABC-001",
                    "message": "Integrator lock is read-only.",
                },
                integration_resume_event(operator_mode=""),
            ]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_revoked")

    def test_resume_cannot_clear_reviewer_reopen_hidden_by_later_blocker(self) -> None:
        decision = decide(
            events=[
                approval_event(),
                {
                    "ts": "2026-07-26T12:15:00Z",
                    "agent": "Claude",
                    "type": "reopen",
                    "task_id": "ABC-001",
                    "message": "Changes required in the implementation.",
                },
                {
                    "ts": "2026-07-26T12:30:00Z",
                    "agent": "Codex",
                    "type": "blocker",
                    "task_id": "ABC-001",
                    "message": "Integrator is unavailable.",
                },
                integration_resume_event(),
            ]
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_revoked")

    def test_head_change_after_approval_blocks(self) -> None:
        decision = decide(
            pr=open_pr(
                headRefOid="d" * 40,
                commits=[
                    {"oid": "b" * 40, "committedDate": "2026-07-26T11:30:00Z"},
                    {"oid": "d" * 40, "committedDate": "2026-07-26T12:15:00Z"},
                ],
            )
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_mismatch")

    def test_newer_head_blocks_even_if_the_binding_names_it(self) -> None:
        """The timestamp check stays live behind the exact-identity comparison.

        If the recorded binding itself named a head committed after the
        approval, the audit line and the clock disagree; that is not a state
        the gate may resolve in favour of merging.
        """

        decision = decide(
            events=[approval_event(review_binding=approval_binding(head_sha="d" * 40))],
            pr=open_pr(
                headRefOid="d" * 40,
                commits=[{"oid": "d" * 40, "committedDate": "2026-07-26T12:15:00Z"}],
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "head_changed_after_approval")

    def test_unknown_head_oid_blocks(self) -> None:
        pr = open_pr()
        pr.pop("headRefOid")
        decision = decide(pr=pr)

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "pr_head_unknown")

    def test_unparseable_commit_date_blocks(self) -> None:
        decision = decide(pr=open_pr(commits=[{"oid": "b" * 40, "committedDate": "not-a-date"}]))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "pr_head_timestamp_unknown")

    def test_cross_task_head_branch_blocks(self) -> None:
        decision = decide(pr=open_pr(headRefName="task/OTHER-999"))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "head_branch_mismatch")

    def test_versioned_replacement_branch_allowed_with_bound_approval(self) -> None:
        decision = decide(
            pr=open_pr(headRefName="task/ABC-001-v2"),
            events=[approval_event(review_binding=approval_binding(head_branch="task/ABC-001-v2"))],
        )

        self.assertTrue(decision.allow_merge, decision.reason)

    def test_versioned_replacement_branch_rejects_approval_for_other_branch(self) -> None:
        decision = decide(pr=open_pr(headRefName="task/ABC-001-v2"))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_branch_mismatch")

    def test_non_numeric_version_suffix_blocks(self) -> None:
        decision = decide(pr=open_pr(headRefName="task/ABC-001-vx"))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "head_branch_mismatch")

    def test_wrong_base_branch_blocks(self) -> None:
        decision = decide(pr=open_pr(baseRefName="master"))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "base_branch_mismatch")

    def test_draft_pr_blocks(self) -> None:
        decision = decide(pr=open_pr(isDraft=True))

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "pr_is_draft")

    def test_owner_reviewing_own_task_blocks(self) -> None:
        decision = decide(tasks=[task_row(reviewer="Codex")])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "no_independent_reviewer")

    def test_future_approval_timestamp_blocks(self) -> None:
        decision = decide(events=[approval_event(ts="2026-07-27T09:00:00Z")])

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_timestamp_not_credible")

    def test_ambiguous_open_prs_are_refused(self) -> None:
        selected, problem = gate.select_open_pr([{"number": 1}, {"number": 2}])

        self.assertIsNone(selected)
        self.assertTrue(problem.startswith("ambiguous_prs:"))


class UnreadableStateTests(unittest.TestCase):
    def test_corrupt_status_file_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ai-status.json").write_text("{not json", encoding="utf-8")

            contract = gate.load_task_contract("ABC-001", status_root=root)

        self.assertEqual(contract.source, "unreadable")
        self.assertEqual(contract.policy, gate.POLICY_REVIEW_BEFORE_MERGE)

    def test_absent_activity_audit_reports_scan_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record = gate.load_approval_record("ABC-001", status_root=Path(tmp))

        self.assertFalse(record.present)
        self.assertIn("unavailable", record.scan_error)

    def test_approval_is_read_from_the_bound_status_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ai-status.json").write_text(
                json.dumps({"tasks": [task_row()]}), encoding="utf-8"
            )
            (root / "ai-activity-log.jsonl").write_text(
                json.dumps(approval_event()) + "\n", encoding="utf-8"
            )

            decision = gate.gate_for_task("ABC-001", open_pr(), status_root=root, now=NOW)

        self.assertTrue(decision.allow_merge)
        self.assertEqual(decision.reason, "exact_head_approved")

    def test_archived_task_row_is_still_gated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ai-status.json").write_text(json.dumps({"tasks": []}), encoding="utf-8")
            archive = root / "ai-task-archive" / "tasks"
            archive.mkdir(parents=True)
            task_id = "LUV-REACTIVATE-KW01-001"
            (archive / f"{task_id}.json").write_text(
                json.dumps(
                    {
                        "task_id": task_id,
                        "task": task_row(id=task_id, status="done"),
                    }
                ),
                encoding="utf-8",
            )

            contract = gate.load_task_contract(task_id, status_root=root)

        self.assertEqual(contract.source, "archive")
        self.assertEqual(contract.policy, gate.POLICY_REVIEW_BEFORE_MERGE)
        self.assertEqual(contract.task_id, task_id)


class RotatedActivityChronologyTests(unittest.TestCase):
    def test_rotation_lineage_keeps_newer_pr_5527_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "ai-activity-log.jsonl"
            old_assign = {
                "ts": "2026-09-04T13:48:00Z",
                "agent": "Human/Ops",
                "type": "assign",
                "task_id": "ABC-001",
                "message": "Earlier reviewer assignment.",
                "event_id": "assign-1348",
            }
            newer_approval = approval_event(
                ts="2026-09-04T15:18:00Z", event_id="approval-1518"
            )
            blocker = {
                "ts": "2026-09-04T15:19:00Z",
                "agent": "Codex",
                "type": "blocker",
                "task_id": "ABC-001",
                "message": "Integrator lock is read-only in the worker sandbox.",
                "event_id": "blocker-1519",
            }
            resume = integration_resume_event(
                ts="2026-09-04T15:20:00Z", event_id="resume-1520"
            )

            # Rotation filenames are payload hashes. Choose harmless message
            # padding that makes archive sequence 1 sort after sequence 2, the
            # exact filename-order inversion that regressed PR #5527.
            newer_payload = (
                json.dumps(newer_approval) + "\n" + json.dumps(blocker) + "\n"
            ).encode()
            newer_digest = hashlib.sha256(newer_payload).hexdigest()
            for padding in range(10_000):
                old_assign["message"] = f"Earlier reviewer assignment. {padding}"
                old_payload = (json.dumps(old_assign) + "\n").encode()
                if hashlib.sha256(old_payload).hexdigest() > newer_digest:
                    break
            else:  # pragma: no cover - a 256-bit ordering must be easy to find
                self.fail("could not construct inverted content hashes")

            log_path.write_bytes(old_payload)
            with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
                first_archive = orchestrator_common.rotate_activity_log_unlocked(
                    log_path, max_bytes=1
                )
            with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
                orchestrator_common.append_activity_log_entries_unlocked(
                    log_path, [newer_approval, blocker]
                )
                second_archive = orchestrator_common.rotate_activity_log_unlocked(
                    log_path, max_bytes=1
                )
                orchestrator_common.append_activity_log_entries_unlocked(
                    log_path, [resume]
                )

            self.assertIsNotNone(first_archive)
            self.assertIsNotNone(second_archive)
            assert first_archive is not None and second_archive is not None
            self.assertGreater(first_archive.name, second_archive.name)
            self.assertTrue(
                orchestrator_common.activity_rotation_lineage_path(log_path).is_file()
            )

            record = gate.load_approval_record("ABC-001", status_root=root)

        self.assertTrue(record.present)
        self.assertFalse(record.revoked)
        self.assertEqual(record.approved_at_text, "2026-09-04T15:18:00Z")

    def _rotated_approval_then_resumed_blocker(self, root: Path) -> Path:
        log_path = root / "ai-activity-log.jsonl"
        log_path.write_text(
            json.dumps(approval_event(ts="2026-09-04T15:18:00Z")) + "\n",
            encoding="utf-8",
        )
        with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
            archive = orchestrator_common.rotate_activity_log_unlocked(
                log_path, max_bytes=1
            )
            orchestrator_common.append_activity_log_entries_unlocked(
                log_path,
                [
                    {
                        "ts": "2026-09-04T15:19:00Z",
                        "agent": "Codex",
                        "type": "blocker",
                        "task_id": "ABC-001",
                        "message": "Integrator lock is read-only in the worker sandbox.",
                        "event_id": "blocker-1519",
                    },
                    integration_resume_event(ts="2026-09-04T15:20:00Z"),
                ],
            )
        assert archive is not None
        return archive

    def test_head_bound_lookup_reads_only_recent_activity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._rotated_approval_then_resumed_blocker(root)
            with mock.patch.object(
                orchestrator_common,
                "stream_logical_activity",
                side_effect=AssertionError("whole-history validation was used"),
            ):
                record = gate.load_approval_record(
                    "ABC-001",
                    status_root=root,
                    not_before=datetime(2026, 9, 4, 15, 0, tzinfo=timezone.utc),
                )

        self.assertTrue(record.present)
        self.assertFalse(record.revoked)
        self.assertEqual(record.approved_at_text, "2026-09-04T15:18:00Z")

    def test_head_bound_lookup_skips_archives_written_before_the_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = self._rotated_approval_then_resumed_blocker(root)
            two_days_ago = datetime.now(timezone.utc).timestamp() - 2 * 86400
            os.utime(archive, (two_days_ago, two_days_ago))
            record = gate.load_approval_record(
                "ABC-001",
                status_root=root,
                not_before=datetime.now(timezone.utc),
            )

        self.assertFalse(record.present)
        self.assertFalse(record.scan_error)

    def test_gate_bounds_approval_lookup_by_newest_pr_commit(self) -> None:
        pr = open_pr(
            commits=[
                {"oid": "a" * 40, "committedDate": "2026-07-26T10:00:00Z"},
                {"oid": "b" * 40, "committedDate": "2026-07-26T11:30:00Z"},
            ]
        )
        contract = gate.TaskContract(
            task_id="ABC-001", source="active", owner="Codex", reviewer="Claude"
        )
        with (
            mock.patch.object(gate, "load_task_contract", return_value=contract),
            mock.patch.object(
                gate,
                "load_approval_record",
                return_value=gate.ApprovalRecord(task_id="ABC-001"),
            ) as load,
        ):
            gate.gate_for_task("ABC-001", pr, status_root="/status")

        load.assert_called_once_with(
            "ABC-001",
            status_root="/status",
            events=None,
            not_before=datetime(2026, 7, 26, 11, 30, tzinfo=timezone.utc),
        )

    def test_truncated_rotation_lineage_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "ai-activity-log.jsonl"
            log_path.write_text(json.dumps(approval_event()) + "\n", encoding="utf-8")
            with orchestrator_common.activity_audit_lock_file(log_path, shared=False):
                archive = orchestrator_common.rotate_activity_log_unlocked(
                    log_path, max_bytes=1
                )
            self.assertIsNotNone(archive)
            lineage_path = orchestrator_common.activity_rotation_lineage_path(log_path)
            lineage_path.write_bytes(lineage_path.read_bytes()[:-1])

            record = gate.load_approval_record("ABC-001", status_root=root)

        self.assertFalse(record.present)
        self.assertTrue(record.scan_error)
        self.assertIn("activity lineage file is truncated", record.scan_error)

    def test_post_approval_assign_remains_non_resumable(self) -> None:
        events = [
            approval_event(ts="2026-09-04T15:18:00Z"),
            {
                "ts": "2026-09-04T15:19:00Z",
                "agent": "Human/Ops",
                "type": "assign",
                "task_id": "ABC-001",
                "message": "Reviewer changed after approval.",
            },
            integration_resume_event(ts="2026-09-04T15:20:00Z"),
        ]

        record = gate.load_approval_record("ABC-001", events=events)

        self.assertTrue(record.revoked)
        self.assertEqual(record.revocation_type, "assign")

    def test_injected_events_remain_caller_ordered(self) -> None:
        record = gate.load_approval_record(
            "ABC-001",
            events=[
                approval_event(ts="2026-09-04T15:18:00Z"),
                {
                    "ts": "2026-09-04T13:49:00Z",
                    "agent": "Human/Ops",
                    "type": "assign",
                    "task_id": "ABC-001",
                    "message": "Later append with an earlier event timestamp.",
                },
            ],
        )

        self.assertTrue(record.revoked)
        self.assertEqual(record.revocation_type, "assign")

    def test_same_second_distinct_injected_events_are_valid(self) -> None:
        record = gate.load_approval_record(
            "ABC-001",
            events=[
                approval_event(),
                approval_event(message="different event at the same instant"),
            ],
        )

        self.assertTrue(record.present)
        self.assertFalse(record.scan_error)

    def test_task_scoped_approval_lookup_agrees_with_full_replay_across_rotations(
        self,
    ) -> None:
        scenarios = (
            "approved_across_many_later_events",
            "rejected_by_reopen",
            "revoked_by_do_not_merge_note",
            "revoked_by_blocker_then_resumed",
            "revoked_by_unresumed_blocker",
            "reapproved_after_rejection",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                log_path = root / "ai-activity-log.jsonl"
                task_id = "ABC-001"
                unrelated_pad = "UNRELATED-NOISE-" + ("Z" * 1024)

                def rotate_batch(batch: list[dict[str, object]]) -> None:
                    with orchestrator_common.activity_audit_lock_file(
                        log_path, shared=False
                    ):
                        orchestrator_common.append_activity_log_entries_unlocked(
                            log_path, batch
                        )
                        archive = orchestrator_common.rotate_activity_log_unlocked(
                            log_path, max_bytes=1
                        )
                    self.assertIsNotNone(archive)

                # Rotation 1: early assign + initial approval + unrelated noise.
                rotate_batch(
                    [
                        {
                            "ts": "2026-09-04T13:00:00Z",
                            "agent": "Human/Ops",
                            "type": "assign",
                            "task_id": task_id,
                            "message": "Initial assignment.",
                            "event_id": f"{scenario}-assign-1",
                        },
                        approval_event(
                            ts="2026-09-04T14:00:00Z",
                            event_id=f"{scenario}-approve-1",
                        ),
                        {
                            "ts": "2026-09-04T14:01:00Z",
                            "agent": "Codex",
                            "type": "progress",
                            "task_id": "UNRELATED-TASK-1",
                            "message": unrelated_pad,
                            "event_id": f"{scenario}-other-1",
                        },
                    ]
                )

                # Rotation 2: scenario-specific transition + unrelated noise.
                mid_batch: list[dict[str, object]] = [
                    {
                        "ts": "2026-09-04T14:10:00Z",
                        "agent": "Codex2",
                        "type": "progress",
                        "task_id": "UNRELATED-TASK-2",
                        "message": unrelated_pad,
                        "event_id": f"{scenario}-other-2",
                    }
                ]
                if scenario == "rejected_by_reopen":
                    mid_batch.append(
                        {
                            "ts": "2026-09-04T14:20:00Z",
                            "agent": "Claude",
                            "type": "reopen",
                            "task_id": task_id,
                            "message": "Defect found; returning to owner.",
                            "event_id": f"{scenario}-reopen-1",
                        }
                    )
                elif scenario == "revoked_by_do_not_merge_note":
                    mid_batch.append(
                        {
                            "ts": "2026-09-04T14:20:00Z",
                            "agent": "Human/Ops",
                            "type": "note",
                            "task_id": task_id,
                            "message": "Hold: do not merge this head.",
                            "event_id": f"{scenario}-dnm-1",
                        }
                    )
                elif scenario in (
                    "revoked_by_blocker_then_resumed",
                    "revoked_by_unresumed_blocker",
                ):
                    mid_batch.append(
                        {
                            "ts": "2026-09-04T14:20:00Z",
                            "agent": "Codex",
                            "type": "blocker",
                            "task_id": task_id,
                            "message": "Temporary CI lock error.",
                            "event_id": f"{scenario}-blocker-1",
                        }
                    )
                elif scenario == "reapproved_after_rejection":
                    mid_batch.append(
                        {
                            "ts": "2026-09-04T14:20:00Z",
                            "agent": "Claude",
                            "type": "reopen",
                            "task_id": task_id,
                            "message": "First review rejected.",
                            "event_id": f"{scenario}-reopen-1",
                        }
                    )
                rotate_batch(mid_batch)

                # Rotation 3 + active tail: 15 benign progress events (proving no
                # recent-event cap hides the rotated approval/revocation) plus
                # scenario resolution events.
                tail_events: list[dict[str, object]] = [
                    {
                        "ts": f"2026-09-04T15:{idx:02d}:00Z",
                        "agent": "Codex",
                        "type": "progress",
                        "task_id": task_id,
                        "message": f"Benign follow-up note {idx}",
                        "event_id": f"{scenario}-progress-{idx}",
                    }
                    for idx in range(15)
                ]
                if scenario == "revoked_by_do_not_merge_note":
                    tail_events.append(
                        integration_resume_event(
                            ts="2026-09-04T15:30:00Z",
                            event_id=f"{scenario}-resume-ignored",
                        )
                    )
                elif scenario == "revoked_by_blocker_then_resumed":
                    tail_events.append(
                        integration_resume_event(
                            ts="2026-09-04T15:30:00Z",
                            event_id=f"{scenario}-resume-ok",
                        )
                    )
                elif scenario == "reapproved_after_rejection":
                    tail_events.append(
                        approval_event(
                            ts="2026-09-04T15:30:00Z",
                            head_sha="b" * 40,
                            event_id=f"{scenario}-approve-2",
                        )
                    )
                rotate_batch(tail_events[:8])
                with orchestrator_common.activity_audit_lock_file(
                    log_path, shared=False
                ):
                    orchestrator_common.append_activity_log_entries_unlocked(
                        log_path, tail_events[8:]
                    )

                full_events = [
                    entry
                    for entry, _src, _ln in orchestrator_common.stream_logical_activity(
                        log_path
                    )
                ]
                full_record = gate.load_approval_record(task_id, events=full_events)
                scoped_record = gate.load_approval_record(task_id, status_root=root)

                self.assertEqual(scoped_record, full_record)
                self.assertTrue(scoped_record.present)
                self.assertFalse(scoped_record.scan_error)
                if scenario == "approved_across_many_later_events":
                    self.assertFalse(scoped_record.revoked)
                    self.assertEqual(scoped_record.approved_at_text, "2026-09-04T14:00:00Z")
                elif scenario == "rejected_by_reopen":
                    self.assertTrue(scoped_record.revoked)
                    self.assertEqual(scoped_record.revocation_type, "reopen")
                    self.assertTrue(scoped_record.non_resumable_revocation)
                elif scenario == "revoked_by_do_not_merge_note":
                    self.assertTrue(scoped_record.revoked)
                    self.assertEqual(scoped_record.revocation_type, "note:do_not_merge")
                    self.assertTrue(scoped_record.non_resumable_revocation)
                elif scenario == "revoked_by_blocker_then_resumed":
                    self.assertFalse(scoped_record.revoked)
                elif scenario == "revoked_by_unresumed_blocker":
                    self.assertTrue(scoped_record.revoked)
                    self.assertEqual(scoped_record.revocation_type, "blocker")
                    self.assertFalse(scoped_record.non_resumable_revocation)
                elif scenario == "reapproved_after_rejection":
                    self.assertFalse(scoped_record.revoked)
                    self.assertEqual(scoped_record.approved_head_sha, "b" * 40)
                    self.assertEqual(scoped_record.approved_at_text, "2026-09-04T15:30:00Z")

    def test_task_scoped_approval_lookup_fails_closed_on_malformed_unrelated_data(
        self,
    ) -> None:
        for fault in ("malformed_json", "conflicting_event_id"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                log_path = root / "ai-activity-log.jsonl"
                with orchestrator_common.activity_audit_lock_file(
                    log_path, shared=False
                ):
                    orchestrator_common.append_activity_log_entries_unlocked(
                        log_path,
                        [
                            approval_event(
                                ts="2026-09-04T14:00:00Z",
                                event_id="abc-approved-1",
                            ),
                            {
                                "ts": "2026-09-04T14:01:00Z",
                                "agent": "Codex",
                                "type": "progress",
                                "task_id": "UNRELATED-001",
                                "message": "original unrelated payload",
                                "event_id": "unrelated-ev-1",
                            },
                        ],
                    )
                    archive = orchestrator_common.rotate_activity_log_unlocked(
                        log_path, max_bytes=1
                    )
                self.assertIsNotNone(archive)
                if fault == "malformed_json":
                    with log_path.open("ab") as handle:
                        handle.write(b'{"task_id":"UNRELATED-999","bad":\n')
                else:
                    with orchestrator_common.activity_audit_lock_file(
                        log_path, shared=False
                    ):
                        orchestrator_common.append_activity_log_entries_unlocked(
                            log_path,
                            [
                                {
                                    "ts": "2026-09-04T14:05:00Z",
                                    "agent": "Codex",
                                    "type": "progress",
                                    "task_id": "UNRELATED-001",
                                    "message": "tampered unrelated payload",
                                    "event_id": "unrelated-ev-1",
                                }
                            ],
                        )

                record = gate.load_approval_record("ABC-001", status_root=root)

                self.assertFalse(record.present)
                self.assertTrue(record.scan_error)

    def test_task_scoped_approval_lookup_omits_unrelated_payloads_from_sqlite_spool(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_path = root / "ai-activity-log.jsonl"
            large_unrelated = "UNRELATED-SPOOL-SENTINEL-" + ("Q" * 4096)

            for batch_idx in range(3):
                batch: list[dict[str, object]] = [
                    {
                        "ts": f"2026-09-04T14:{batch_idx:02d}:{row_idx:02d}Z",
                        "agent": "Codex",
                        "type": "progress",
                        "task_id": f"UNRELATED-{batch_idx}",
                        "message": large_unrelated,
                        "event_id": f"unrelated-{batch_idx}-{row_idx}",
                    }
                    for row_idx in range(25)
                ]
                if batch_idx == 1:
                    batch.append(
                        approval_event(
                            ts="2026-09-04T14:01:59Z",
                            event_id="abc-approval-target",
                        )
                    )
                with orchestrator_common.activity_audit_lock_file(
                    log_path, shared=False
                ):
                    orchestrator_common.append_activity_log_entries_unlocked(
                        log_path, batch
                    )
                    if batch_idx < 2:
                        orchestrator_common.rotate_activity_log_unlocked(
                            log_path, max_bytes=1
                        )

            spool_stats: list[dict[str, object]] = []
            original_replay = orchestrator_common._replay_logical_activity_snapshot

            def spy_replay(conn, on_collapse):
                payloads = [
                    row[0]
                    for row in conn.execute(
                        "SELECT payload FROM logical_entries ORDER BY sequence"
                    )
                ]
                seen_count = conn.execute(
                    "SELECT COUNT(*) FROM seen_events"
                ).fetchone()[0]
                db_bytes = (
                    conn.execute("PRAGMA page_count").fetchone()[0]
                    * conn.execute("PRAGMA page_size").fetchone()[0]
                )
                spool_stats.append(
                    {
                        "payloads": payloads,
                        "seen_count": seen_count,
                        "db_bytes": db_bytes,
                    }
                )
                yield from original_replay(conn, on_collapse)

            with mock.patch.object(
                orchestrator_common,
                "_replay_logical_activity_snapshot",
                side_effect=spy_replay,
            ):
                list(orchestrator_common.stream_logical_activity(log_path))
                record = gate.load_approval_record("ABC-001", status_root=root)

            self.assertTrue(record.present)
            self.assertFalse(record.revoked)
            self.assertEqual(len(spool_stats), 2)
            full_spool, scoped_spool = spool_stats
            self.assertEqual(len(full_spool["payloads"]), 76)
            self.assertEqual(len(scoped_spool["payloads"]), 1)
            self.assertEqual(scoped_spool["seen_count"], 76)
            self.assertLess(scoped_spool["db_bytes"], full_spool["db_bytes"])
            self.assertNotIn("UNRELATED-SPOOL-SENTINEL", scoped_spool["payloads"][0])


class PrematureMergeRegressionTests(unittest.TestCase):
    """Recorded state from the three premature 2026-07-26 auto-merges.

    Each fixture is the canonical task row and audit slice as they stood when
    GitHub completed the merge, plus the merged PR payload. All three merged
    one to two minutes after the PR was opened, with no `review_approved`
    record in the audit for the task at that moment.
    """

    def test_pr_4212_supervisor_worker_truth_reconcile(self) -> None:
        decision = gate.gate_for_task(
            "SUP-WORKER-TRUTH-RECONCILE-001",
            {
                "number": 4212,
                "url": "https://github.com/ajoe734/pantheon/pull/4212",
                "headRefName": "task/SUP-WORKER-TRUTH-RECONCILE-001",
                "headRefOid": "0ffc9404c21585539d5aea6ef0a5525e1da2fa92",
                "baseRefName": "dev",
                "isDraft": False,
                "state": "MERGED",
                "mergedAt": "2026-07-26T20:04:01Z",
                "commits": [
                    {
                        "oid": "0ffc9404c21585539d5aea6ef0a5525e1da2fa92",
                        "committedDate": "2026-07-26T20:02:24Z",
                    }
                ],
            },
            state={
                "tasks": [
                    {
                        "id": "SUP-WORKER-TRUTH-RECONCILE-001",
                        "status": "in_progress",
                        "owner": "Claude",
                        "reviewer": "Codex2",
                    }
                ]
            },
            events=[
                {
                    "ts": "2026-07-26T19:30:23Z",
                    "agent": "Human/Ops",
                    "type": "assign",
                    "task_id": "SUP-WORKER-TRUTH-RECONCILE-001",
                    "message": "Assigned to Claude with reviewer Codex2",
                },
                {
                    "ts": "2026-07-26T20:12:48Z",
                    "agent": "Human/Ops",
                    "type": "reopen",
                    "task_id": "SUP-WORKER-TRUTH-RECONCILE-001",
                    "message": "Independent rejection after PR #4212 merge 8703d1f5d.",
                },
            ],
            now=NOW,
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertTrue(decision.revoke_auto_merge)

    def test_pr_4213_telemetry_lineage_test_isolation(self) -> None:
        decision = self._telemetry_decision(
            number=4213,
            head="9e484e2522cd8778b85a4c880e4cd33d07ef401f",
            committed_at="2026-07-26T20:17:02Z",
            merged_at="2026-07-26T20:18:15Z",
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "review_not_approved")

    def test_pr_4214_telemetry_lineage_test_isolation_followup(self) -> None:
        decision = self._telemetry_decision(
            number=4214,
            head="07747254e3748062e01181b3145cb84d4b5ac1da",
            committed_at="2026-07-26T20:20:26Z",
            merged_at="2026-07-26T20:22:27Z",
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "review_not_approved")

    def test_a_later_approval_still_cannot_bless_the_premature_merge(self) -> None:
        """#4213 merged at 20:18:15Z; an approval recorded afterwards is not retroactive."""

        decision = self._telemetry_decision(
            number=4213,
            head="9e484e2522cd8778b85a4c880e4cd33d07ef401f",
            committed_at="2026-07-26T20:17:02Z",
            merged_at="2026-07-26T20:18:15Z",
            status="review_approved",
            extra_events=[
                {
                    "ts": "2026-07-26T21:30:00Z",
                    "agent": "Codex2",
                    "type": "review_approved",
                    "task_id": "OPS-L12-TELEMETRY-LINEAGE-TEST-ISOLATION-001",
                    "message": "Independent review approved after the fact.",
                    "review_binding": {
                        "pr": 4213,
                        "head_sha": "9e484e2522cd8778b85a4c880e4cd33d07ef401f",
                        "head_branch": "task/OPS-L12-TELEMETRY-LINEAGE-TEST-ISOLATION-001",
                        "base": "dev",
                    },
                }
            ],
            reviewer="Codex2",
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "merged_before_approval")

    def _telemetry_decision(
        self,
        *,
        number: int,
        head: str,
        committed_at: str,
        merged_at: str,
        status: str = "in_progress",
        reviewer: str = "Antigravity",
        extra_events: Sequence[Mapping[str, Any]] = (),
    ) -> gate.GateDecision:
        task_id = "OPS-L12-TELEMETRY-LINEAGE-TEST-ISOLATION-001"
        return gate.gate_for_task(
            task_id,
            {
                "number": number,
                "url": f"https://github.com/ajoe734/pantheon/pull/{number}",
                "headRefName": f"task/{task_id}",
                "headRefOid": head,
                "baseRefName": "dev",
                "isDraft": False,
                "state": "MERGED",
                "mergedAt": merged_at,
                "commits": [{"oid": head, "committedDate": committed_at}],
            },
            state={
                "tasks": [
                    {
                        "id": task_id,
                        "status": status,
                        "owner": "Claude",
                        "reviewer": reviewer,
                    }
                ]
            },
            events=[
                {
                    "ts": "2026-07-26T19:47:16Z",
                    "agent": "Human/Ops",
                    "type": "assign",
                    "task_id": task_id,
                    "message": "Assigned to Claude with reviewer Antigravity",
                },
                *extra_events,
            ],
            now=NOW,
        )


#: The live regressions below all happened after ``NOW``; they are evaluated
#: from a reference clock that sits past every recorded event.
LIVE_NOW = datetime(2026, 7, 27, 0, 0, 0, tzinfo=timezone.utc)


class LiveMergeGovernanceRegressionTests(unittest.TestCase):
    """The eight live 2026-07-26 review-before-merge regressions.

    Every field is recorded state: task rows and audit events come from the
    canonical status root, PR fields from the GitHub API. None of these tests
    impersonates the owner or the reviewer, and none writes canonical state.

    | PR    | entry point            | auto-merge request      |
    | ----- | ---------------------- | ----------------------- |
    | #4217 | direct `gh pr merge`   | none                    |
    | #4222 | auto-merge enable      | enabled after the head  |
    | #4225 | auto-merge enable, then a direct merge by the same credential |
    | #4226 | auto-merge enable      | enabled after the head  |
    | #4227 | auto-merge enable      | enabled *before* the head it landed |
    | #4230 | auto-merge enable      | enabled after the head  |
    | #4201 | auto-merge enable      | armed, held only by a BEHIND base |

    All of them report ``reviews=[]`` and an empty ``reviewDecision``. The
    seven that merged were merged by the one GitHub account every Pantheon
    agent shares; #4201 did not merge only because its base was stale.
    """

    OWNER = "Claude"
    REVIEWER = "Codex2"
    #: The single GitHub account every Pantheon agent's credential resolves to.
    #: It merged all five PRs, which is exactly why GitHub-side identity may
    #: not stand in for canonical reviewer identity.
    GITHUB_ACTOR = "ajoe734"

    def _decide(
        self,
        *,
        task_id: str,
        pr: Mapping[str, Any],
        status: str = "in_progress",
        events: Sequence[Mapping[str, Any]] = (),
        row_extra: Mapping[str, Any] | None = None,
    ) -> gate.GateDecision:
        row = {
            "id": task_id,
            "status": status,
            "owner": self.OWNER,
            "reviewer": self.REVIEWER,
        }
        row.update(row_extra or {})
        return gate.gate_for_task(
            task_id,
            pr,
            state={"tasks": [row]},
            events=list(events),
            now=LIVE_NOW,
        )

    # -- #4217: a direct merge with no auto-merge request at all -------------

    PR_4217 = {
        "number": 4217,
        "url": "https://github.com/ajoe734/pantheon/pull/4217",
        "headRefName": "task/OPS-CI-PR-TRAILER-RANGE-001",
        "headRefOid": "1e968f302e3b27285d78df0a42dfac2a24a80831",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "MERGED",
        "mergedAt": "2026-07-26T21:43:27Z",
        "mergeCommit": {"oid": "71aea154b8a1ab6e652e02018f47c57f26513de0"},
        "mergedBy": {"login": GITHUB_ACTOR},
        "autoMergeRequest": None,
        "reviews": [],
        "commits": [
            {
                "oid": "1e968f302e3b27285d78df0a42dfac2a24a80831",
                "committedDate": "2026-07-26T21:33:15Z",
            }
        ],
    }

    EVENTS_4217 = (
        {
            "ts": "2026-07-26T21:01:44Z",
            "agent": "Human/Ops",
            "type": "assign",
            "task_id": "OPS-CI-PR-TRAILER-RANGE-001",
            "message": "Assigned OPS-CI-PR-TRAILER-RANGE-001 to Claude with reviewer Codex2",
        },
        {
            "ts": "2026-07-26T21:09:25Z",
            "agent": "Claude",
            "type": "start",
            "task_id": "OPS-CI-PR-TRAILER-RANGE-001",
            "message": "Supervisor auto-started OPS-CI-PR-TRAILER-RANGE-001 after successful dispatch.",
        },
    )

    def test_pr_4217_direct_merge_without_any_auto_merge_request(self) -> None:
        """The gate cannot be an auto-merge-only guard: #4217 had none."""

        decision = self._decide(
            task_id="OPS-CI-PR-TRAILER-RANGE-001",
            pr=self.PR_4217,
            events=self.EVENTS_4217,
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertFalse(decision.auto_merge_request["present"])

    def test_pr_4217_owner_github_credential_does_not_satisfy_the_reviewer(self) -> None:
        """A GitHub approving review from the merging account changes nothing."""

        pr = dict(self.PR_4217)
        pr["reviews"] = [
            {
                "author": {"login": self.GITHUB_ACTOR},
                "state": "APPROVED",
                "submittedAt": "2026-07-26T21:43:00Z",
            }
        ]

        decision = self._decide(
            task_id="OPS-CI-PR-TRAILER-RANGE-001",
            pr=pr,
            events=self.EVENTS_4217,
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "review_not_approved")

    def test_pr_4217_owner_cannot_record_its_own_approval(self) -> None:
        """An approval whose agent is the owner is not independent review."""

        decision = self._decide(
            task_id="OPS-CI-PR-TRAILER-RANGE-001",
            pr=self.PR_4217,
            status="review_approved",
            events=(
                *self.EVENTS_4217,
                {
                    "ts": "2026-07-26T21:40:00Z",
                    "agent": self.OWNER,
                    "type": "review_approved",
                    "task_id": "OPS-CI-PR-TRAILER-RANGE-001",
                    "message": "Owner self-approval attempt.",
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_reviewer_mismatch")

    # -- #4222: auto-merge enabled, merged 67 seconds later ------------------

    TASK_4222 = "OPS-L12-TELEMETRY-DISCOVERY-IMPORT-001"

    PR_4222 = {
        "number": 4222,
        "url": "https://github.com/ajoe734/pantheon/pull/4222",
        "headRefName": f"task/{TASK_4222}",
        "headRefOid": "28e62b8f25b184044a002aeb8b1c93b5c622ae30",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "MERGED",
        "mergedAt": "2026-07-26T21:55:32Z",
        "mergeCommit": {"oid": "55b17612ed150f52a518a4e8c4c6e75502830f6b"},
        "mergedBy": {"login": GITHUB_ACTOR},
        "autoMergeRequest": {
            "enabledAt": "2026-07-26T21:54:25Z",
            "enabledBy": {"login": GITHUB_ACTOR},
            "mergeMethod": "MERGE",
        },
        "reviews": [],
        "commits": [
            {
                "oid": "28e62b8f25b184044a002aeb8b1c93b5c622ae30",
                "committedDate": "2026-07-26T21:54:05Z",
            }
        ],
    }

    def test_pr_4222_auto_merge_enable_and_completion_both_fail_closed(self) -> None:
        decision = self._decide(task_id=self.TASK_4222, pr=self.PR_4222)

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertTrue(decision.auto_merge_request["present"])
        self.assertEqual(decision.auto_merge_request["enabled_at"], "2026-07-26T21:54:25Z")
        self.assertTrue(decision.revoke_auto_merge)

    def test_pr_4222_reviewer_rejection_arrived_twenty_minutes_after_the_merge(self) -> None:
        """Codex2 rejected the merged tree at 22:15:44Z; #4222 landed at 21:55:32Z."""

        decision = self._decide(
            task_id=self.TASK_4222,
            pr=self.PR_4222,
            status="review_approved",
            events=(
                {
                    "ts": "2026-07-26T22:10:00Z",
                    "agent": self.REVIEWER,
                    "type": "review_approved",
                    "task_id": self.TASK_4222,
                    "message": "Approval recorded after the merge already happened.",
                },
                {
                    "ts": "2026-07-26T22:15:44Z",
                    "agent": self.REVIEWER,
                    "type": "reopen",
                    "task_id": self.TASK_4222,
                    "message": "Codex2 rejects exact merged PR #4222 tree 55b17612=28e62b8f.",
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_revoked")
        self.assertEqual(decision.approval["revocation_type"], "reopen")

    # -- #4225: premature auto-merge enable, then a direct merge -------------

    PR_4225_OPEN = {
        "number": 4225,
        "url": "https://github.com/ajoe734/pantheon/pull/4225",
        "headRefName": f"task/{TASK_4222}",
        "headRefOid": "3c2d883700afc3e92568a013bb8e11ec8539031b",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "OPEN",
        "mergeStateStatus": "BLOCKED",
        "autoMergeRequest": {
            "enabledAt": "2026-07-26T22:42:46Z",
            "enabledBy": {"login": GITHUB_ACTOR},
            "mergeMethod": "MERGE",
        },
        "reviews": [],
        "commits": [
            {
                "oid": "3c2d883700afc3e92568a013bb8e11ec8539031b",
                "committedDate": "2026-07-26T22:42:31Z",
            }
        ],
    }

    PR_4225_MERGED = {
        **PR_4225_OPEN,
        "state": "MERGED",
        "mergeStateStatus": "UNKNOWN",
        "mergedAt": "2026-07-26T23:01:39Z",
        "mergeCommit": {"oid": "8d1b5077996a2d27aafb83ff5756f0290d0e90bc"},
        "mergedBy": {"login": GITHUB_ACTOR},
        # Human/Ops had already revoked the auto-merge request; the delivery
        # landed through a plain merge instead.
        "autoMergeRequest": None,
    }

    def test_pr_4225_premature_auto_merge_enable_is_refused(self) -> None:
        """Human/Ops disabled this by hand at 22:42:46Z; the gate must do it."""

        decision = self._decide(task_id=self.TASK_4222, pr=self.PR_4225_OPEN)

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertTrue(decision.auto_merge_request["present"])
        self.assertTrue(decision.revoke_auto_merge)

    def test_pr_4225_direct_merge_by_the_same_credential_is_refused(self) -> None:
        """The escalation: the blocked auto-merge became a manual merge."""

        decision = self._decide(task_id=self.TASK_4222, pr=self.PR_4225_MERGED)

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertFalse(decision.auto_merge_request["present"])
        self.assertEqual(decision.contract["reviewer"], self.REVIEWER)

    def test_pr_4225_human_ops_do_not_merge_note_revokes_an_approval(self) -> None:
        """Exact-head do-not-merge notes stood at 22:43:10Z and 22:52:13Z."""

        decision = self._decide(
            task_id=self.TASK_4222,
            pr=self.PR_4225_OPEN,
            status="review_approved",
            events=(
                {
                    "ts": "2026-07-26T22:43:00Z",
                    "agent": self.REVIEWER,
                    "type": "review_approved",
                    "task_id": self.TASK_4222,
                    "message": "Approved head 3c2d883700afc3e92568a013bb8e11ec8539031b.",
                    "review_binding": BINDING_4225,
                },
                {
                    "ts": "2026-07-26T22:52:13Z",
                    "agent": "Human/Ops",
                    "type": "note",
                    "task_id": self.TASK_4222,
                    "message": (
                        "Do not merge PR #4225 at head "
                        "3c2d883700afc3e92568a013bb8e11ec8539031b; changes required."
                    ),
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_revoked")
        self.assertEqual(decision.approval["revocation_type"], "note:do_not_merge")
        self.assertEqual(decision.approval["revoked_by"], "Human/Ops")

    def test_an_ordinary_progress_note_does_not_revoke_an_approval(self) -> None:
        """Only an explicit do-not-merge marker revokes; notes are not blanket."""

        decision = self._decide(
            task_id=self.TASK_4222,
            pr=self.PR_4225_OPEN,
            status="review_approved",
            events=(
                {
                    "ts": "2026-07-26T22:43:00Z",
                    "agent": self.REVIEWER,
                    "type": "review_approved",
                    "task_id": self.TASK_4222,
                    "message": "Approved head 3c2d883700afc3e92568a013bb8e11ec8539031b.",
                    "review_binding": BINDING_4225,
                },
                {
                    "ts": "2026-07-26T22:52:13Z",
                    "agent": "Human/Ops",
                    "type": "note",
                    "task_id": self.TASK_4222,
                    "message": "Import evidence packet reviewed and filed.",
                },
            ),
        )

        # The auto-merge request is still revoked, but the merge itself is now
        # unlocked for this exact head.
        self.assertTrue(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertTrue(decision.revoke_auto_merge)

    # -- #4227: an auto-merge request that outlived the head it merged ------

    TASK_4227 = "SUP-COMMAND-RUNTIME-REFRESH-001"

    PR_4227 = {
        "number": 4227,
        "url": "https://github.com/ajoe734/pantheon/pull/4227",
        "headRefName": f"task/{TASK_4227}",
        "headRefOid": "5fb21c80ba21fcdfd9f304d66b57f56362f9dc60",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "MERGED",
        "mergedAt": "2026-07-26T23:14:41Z",
        "mergeCommit": {"oid": "e376955ff8ac3555871932457865ed1fd0beee83"},
        "mergedBy": {"login": GITHUB_ACTOR},
        "autoMergeRequest": {
            "enabledAt": "2026-07-26T23:10:54Z",
            "enabledBy": {"login": GITHUB_ACTOR},
            "mergeMethod": "MERGE",
        },
        "reviews": [],
        "commits": [
            {
                "oid": "5fb21c80ba21fcdfd9f304d66b57f56362f9dc60",
                "committedDate": "2026-07-26T23:13:21Z",
            }
        ],
    }

    EVENTS_4227 = (
        {
            "ts": "2026-07-26T19:37:36Z",
            "agent": "Human/Ops",
            "type": "assign",
            "task_id": TASK_4227,
            "message": "Assigned SUP-COMMAND-RUNTIME-REFRESH-001 to Claude with reviewer Codex2",
        },
        {
            "ts": "2026-07-26T22:48:46Z",
            "agent": "Claude",
            "type": "start",
            "task_id": TASK_4227,
            "message": "Begin governed command runtime refresh to accepted dev 6578ef968.",
        },
    )

    def test_pr_4227_auto_merge_creation_and_completion_fail_closed(self) -> None:
        decision = self._decide(
            task_id=self.TASK_4227,
            pr=self.PR_4227,
            events=self.EVENTS_4227,
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertTrue(decision.revoke_auto_merge)

    def test_pr_4227_auto_merge_request_outlived_the_head_it_landed(self) -> None:
        """Enabled 23:10:54Z, head committed 23:13:21Z, merged 23:14:41Z."""

        decision = self._decide(
            task_id=self.TASK_4227,
            pr=self.PR_4227,
            events=self.EVENTS_4227,
        )

        self.assertTrue(decision.auto_merge_request["present"])
        self.assertTrue(decision.auto_merge_request["outlived_head"])
        self.assertEqual(decision.auto_merge_request["enabled_at"], "2026-07-26T23:10:54Z")

    def test_pr_4227_shape_is_refused_even_when_this_head_is_approved(self) -> None:
        """Approving the new head does not legitimise the older merge grant."""

        decision = self._decide(
            task_id=self.TASK_4227,
            pr={**self.PR_4227, "state": "OPEN", "mergedAt": None, "mergeCommit": None},
            status="review_approved",
            events=(
                *self.EVENTS_4227,
                {
                    "ts": "2026-07-26T23:13:40Z",
                    "agent": self.REVIEWER,
                    "type": "review_approved",
                    "task_id": self.TASK_4227,
                    "message": "Approved head 5fb21c80ba21fcdfd9f304d66b57f56362f9dc60.",
                    "review_binding": BINDING_4227,
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "auto_merge_request_outlived_head")
        self.assertTrue(decision.revoke_auto_merge)

    def test_pr_4227_docs_only_payload_claims_do_not_waive_review(self) -> None:
        """Stage-1 docs/evidence with the live swap still blocked stays gated."""

        decision = self._decide(
            task_id=self.TASK_4227,
            pr=self.PR_4227,
            events=self.EVENTS_4227,
            row_extra={
                "risk": "low",
                "payload": "docs-and-evidence-only",
                "docs_only": True,
                "review_waived": True,
            },
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.policy, gate.POLICY_REVIEW_BEFORE_MERGE)
        claims = decision.contract["ignored_waiver_claims"]
        self.assertIn("risk=low", claims)
        self.assertIn("docs_only=True", claims)
        self.assertIn("review_waived=True", claims)

    # -- #4226: the third merge on one unapproved task branch ---------------

    PR_4226 = {
        "number": 4226,
        "url": "https://github.com/ajoe734/pantheon/pull/4226",
        "headRefName": f"task/{TASK_4222}",
        "headRefOid": "4628dc721b0e1b434303fac679c01a9afa05b108",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "MERGED",
        "mergedAt": "2026-07-26T23:07:09Z",
        "mergeCommit": {"oid": "1cf27337e9197c8bc0840e466f55019065e3576e"},
        "mergedBy": {"login": GITHUB_ACTOR},
        "reviewDecision": "",
        "autoMergeRequest": {
            "enabledAt": "2026-07-26T23:06:04Z",
            "enabledBy": {"login": GITHUB_ACTOR},
            "mergeMethod": "MERGE",
        },
        "reviews": [],
        "latestReviews": [],
        "commits": [
            {
                "oid": "4628dc721b0e1b434303fac679c01a9afa05b108",
                "committedDate": "2026-07-26T23:05:49Z",
            }
        ],
    }

    def test_pr_4226_third_merge_on_one_unapproved_task_branch(self) -> None:
        """#4222, #4225 and #4226 all merged task/OPS-L12-...-IMPORT-001 unreviewed."""

        decision = self._decide(task_id=self.TASK_4222, pr=self.PR_4226)

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertTrue(decision.auto_merge_request["present"])
        self.assertEqual(decision.auto_merge_request["enabled_at"], "2026-07-26T23:06:04Z")
        self.assertTrue(decision.revoke_auto_merge)

    # -- #4230: green CI standing in for canonical review -------------------

    TASK_4230 = "OPS-CI-PR-TRAILER-RANGE-001"

    PR_4230 = {
        "number": 4230,
        "url": "https://github.com/ajoe734/pantheon/pull/4230",
        "headRefName": f"task/{TASK_4230}",
        "headRefOid": "1bb2b839bad3258d7c5fe353e957e6a5fec08545",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "MERGED",
        "mergedAt": "2026-07-26T23:34:22Z",
        "mergeCommit": {"oid": "643181a067ec5c344faac0766c69de0d5cfb32eb"},
        "mergedBy": {"login": GITHUB_ACTOR},
        "reviewDecision": "",
        "autoMergeRequest": {
            "enabledAt": "2026-07-26T23:33:20Z",
            "enabledBy": {"login": GITHUB_ACTOR},
            "mergeMethod": "MERGE",
        },
        "reviews": [],
        "latestReviews": [],
        # Every required check was green; that is the entire point.
        "statusCheckRollup": [
            {"name": "Commit trailers", "conclusion": "SUCCESS"},
            {"name": "Runtime mirror guard", "conclusion": "SUCCESS"},
            {"name": "Smoke acceptance", "conclusion": "SUCCESS"},
        ],
        "commits": [
            {
                "oid": "1bb2b839bad3258d7c5fe353e957e6a5fec08545",
                "committedDate": "2026-07-26T23:32:48Z",
            }
        ],
    }

    EVENTS_4230 = (
        {
            "ts": "2026-07-26T21:01:44Z",
            "agent": "Human/Ops",
            "type": "assign",
            "task_id": TASK_4230,
            "message": "Assigned OPS-CI-PR-TRAILER-RANGE-001 to Claude with reviewer Codex2",
        },
        {
            "ts": "2026-07-26T23:28:46Z",
            "agent": "Claude",
            "type": "start",
            "task_id": TASK_4230,
            "message": "Supervisor auto-started OPS-CI-PR-TRAILER-RANGE-001 after successful dispatch.",
        },
    )

    def test_pr_4230_green_ci_is_not_canonical_reviewer_approval(self) -> None:
        """All three required checks were SUCCESS; the task was in_progress."""

        decision = self._decide(
            task_id=self.TASK_4230,
            pr=self.PR_4230,
            events=self.EVENTS_4230,
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertEqual(decision.contract["status"], "in_progress")

    # -- the shared credential, on both halves of the merge ----------------

    def test_the_shared_credential_cannot_enable_auto_merge(self) -> None:
        """Creation half: the request #4230 armed at 23:33:20Z is refused."""

        open_form = {
            **self.PR_4230,
            "state": "OPEN",
            "mergedAt": None,
            "mergeCommit": None,
            "mergeStateStatus": "CLEAN",
        }

        decision = self._decide(
            task_id=self.TASK_4230,
            pr=open_form,
            events=self.EVENTS_4230,
        )

        self.assertFalse(decision.allow_auto_merge)
        self.assertTrue(decision.revoke_auto_merge)
        self.assertEqual(decision.auto_merge_request["enabled_by"], self.GITHUB_ACTOR)

    def test_the_shared_credential_cannot_finalize_a_merge(self) -> None:
        """Finalization half: the same account completing the merge is refused."""

        decision = self._decide(
            task_id=self.TASK_4230,
            pr=self.PR_4230,
            events=self.EVENTS_4230,
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(self.PR_4230["mergedBy"]["login"], self.GITHUB_ACTOR)
        self.assertNotEqual(
            gate.normalize_agent(self.GITHUB_ACTOR),
            gate.normalize_agent(decision.contract["reviewer"]),
        )

    def test_an_approved_task_never_unlocks_auto_merge_creation(self) -> None:
        """Approval unlocks an exact-head merge, never a standing merge grant."""

        decision = self._decide(
            task_id=self.TASK_4230,
            pr={
                **self.PR_4230,
                "state": "OPEN",
                "mergedAt": None,
                "mergeCommit": None,
                "autoMergeRequest": None,
            },
            status="review_approved",
            events=(
                *self.EVENTS_4230,
                {
                    "ts": "2026-07-26T23:33:00Z",
                    "agent": self.REVIEWER,
                    "type": "review_approved",
                    "task_id": self.TASK_4230,
                    "message": "Approved head 1bb2b839bad3258d7c5fe353e957e6a5fec08545.",
                    "review_binding": BINDING_4230,
                },
            ),
        )

        self.assertTrue(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "exact_head_approved")

    def test_a_changes_requested_decision_blocks_the_merge(self) -> None:
        """Canonical rejection blocks even with a GitHub APPROVED review present."""

        decision = self._decide(
            task_id=self.TASK_4230,
            pr={
                **self.PR_4230,
                "state": "OPEN",
                "mergedAt": None,
                "mergeCommit": None,
                "autoMergeRequest": None,
                "reviewDecision": "CHANGES_REQUESTED",
                "reviews": [
                    {
                        "author": {"login": self.GITHUB_ACTOR},
                        "state": "APPROVED",
                        "submittedAt": "2026-07-26T23:33:10Z",
                    }
                ],
            },
            status="review_approved",
            events=(
                *self.EVENTS_4230,
                {
                    "ts": "2026-07-26T23:33:00Z",
                    "agent": self.REVIEWER,
                    "type": "review_approved",
                    "task_id": self.TASK_4230,
                    "message": "Approved head 1bb2b839bad3258d7c5fe353e957e6a5fec08545.",
                    "review_binding": BINDING_4230,
                },
                {
                    "ts": "2026-07-26T23:35:00Z",
                    "agent": self.REVIEWER,
                    "type": "reopen",
                    "task_id": self.TASK_4230,
                    "message": "Changes required on head 1bb2b839bad3258d7c5fe353e957e6a5fec08545.",
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "approval_revoked")

    # -- #4201: auto-merge armed on a BEHIND PR, held only by a stale base --

    TASK_4201 = "P0-TW-PAPER-ACTIVATE-001"

    PR_4201 = {
        "number": 4201,
        "url": "https://github.com/ajoe734/pantheon/pull/4201",
        "headRefName": f"task/{TASK_4201}",
        "headRefOid": "dc5d7128bad1717b23b6c750076b0cb47a213ae3",
        "baseRefName": "dev",
        "isDraft": False,
        "state": "OPEN",
        "mergeStateStatus": "BEHIND",
        "reviewDecision": "",
        "autoMergeRequest": {
            "enabledAt": "2026-07-26T17:30:00Z",
            "enabledBy": {"login": GITHUB_ACTOR},
            "mergeMethod": "MERGE",
        },
        "reviews": [],
        "latestReviews": [],
        "commits": [
            {
                "oid": "dc5d7128bad1717b23b6c750076b0cb47a213ae3",
                "committedDate": "2026-07-26T17:22:48Z",
            }
        ],
    }

    def test_pr_4201_behind_pr_may_not_retain_an_auto_merge_request(self) -> None:
        """Only `mergeStateStatus=BEHIND` was holding this back, not the gate."""

        decision = self._decide(
            task_id=self.TASK_4201,
            pr=self.PR_4201,
            row_extra={"owner": "Antigravity", "reviewer": "Claude"},
            events=(
                {
                    "ts": "2026-07-26T18:01:45Z",
                    "agent": "Antigravity",
                    "type": "progress",
                    "task_id": self.TASK_4201,
                    "message": "Supervisor re-dispatched P0-TW-PAPER-ACTIVATE-001; task remains in progress.",
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertEqual(decision.reason, "review_not_approved")
        self.assertTrue(decision.revoke_auto_merge)
        self.assertTrue(decision.auto_merge_request["present"])

    def test_a_behind_pr_cannot_regain_auto_merge_once_it_catches_up(self) -> None:
        """The stale base clearing changes nothing; the task is still unapproved."""

        decision = self._decide(
            task_id=self.TASK_4201,
            pr={**self.PR_4201, "mergeStateStatus": "CLEAN"},
            row_extra={"owner": "Antigravity", "reviewer": "Claude"},
        )

        self.assertFalse(decision.allow_merge)
        self.assertFalse(decision.allow_auto_merge)
        self.assertTrue(decision.revoke_auto_merge)

    def test_approval_binds_the_head_that_would_actually_merge(self) -> None:
        """Refreshing a BEHIND branch produces a head nobody approved."""

        refreshed_head = "e" * 40
        decision = self._decide(
            task_id=self.TASK_4201,
            pr={
                **self.PR_4201,
                "mergeStateStatus": "CLEAN",
                "autoMergeRequest": None,
                "headRefOid": refreshed_head,
                "commits": [{"oid": refreshed_head, "committedDate": "2026-07-26T23:50:00Z"}],
            },
            status="review_approved",
            row_extra={"owner": "Antigravity", "reviewer": "Claude"},
            events=(
                {
                    "ts": "2026-07-26T23:45:00Z",
                    "agent": "Claude",
                    "type": "review_approved",
                    "task_id": self.TASK_4201,
                    "message": "Approved head dc5d7128bad1717b23b6c750076b0cb47a213ae3.",
                    "review_binding": {
                        "pr": 4201,
                        "head_sha": "dc5d7128bad1717b23b6c750076b0cb47a213ae3",
                        "head_branch": f"task/{self.TASK_4201}",
                        "base": "dev",
                    },
                },
            ),
        )

        self.assertFalse(decision.allow_merge)
        self.assertEqual(decision.reason, "approval_head_mismatch")
        self.assertEqual(decision.head_oid, refreshed_head)
        self.assertEqual(
            decision.approval["approved_head_sha"],
            "dc5d7128bad1717b23b6c750076b0cb47a213ae3",
        )

    def test_a_payload_claim_cannot_downgrade_the_declared_policy(self) -> None:
        contract = gate.contract_from_task_row(
            {
                "id": self.TASK_4227,
                "status": "in_progress",
                "owner": self.OWNER,
                "reviewer": self.REVIEWER,
                "merge_policy": "merge_then_review",
                "risk": "low",
                "docs_only": True,
            }
        )

        self.assertEqual(contract.policy, gate.POLICY_REVIEW_BEFORE_MERGE)
        self.assertFalse(contract.declaration_honored)
        self.assertIn("independent reviewer", contract.declaration_detail)
        self.assertIn("ignored risk/payload claims", contract.declaration_detail)


class IntegratorGateTests(unittest.TestCase):
    """The integrator must obey the gate on live PRs, not just the module."""

    def setUp(self) -> None:
        self.candidate = auto_integrator.TaskCandidate(
            task_id="ABC-001",
            title="Ready",
            owner="Codex",
            reviewer="Claude",
            branch="task/ABC-001",
        )
        self.settings = auto_integrator.Settings()

    @staticmethod
    def _runner(pr: Mapping[str, Any] | None, **kwargs: Any) -> Any:
        return FakeRunner(pr=pr, **kwargs)

    def _gate(self, *, tasks: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]]) -> auto_integrator.ReviewGate:
        return auto_integrator.ReviewGate(state={"tasks": list(tasks)}, events=list(events))

    def test_unapproved_gated_pr_is_never_merged_and_auto_merge_is_revoked(self) -> None:
        pr = open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:31:00Z"})
        runner = self._runner(pr)

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("approval_record_missing", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [["gh", "pr", "merge", "100", "--disable-auto"]])

    def test_approved_gated_pr_behind_dev_waits_after_clean_ephemeral_test(self) -> None:
        """A clean disposable merge never delegates authority to a queue."""

        runner = self._runner(open_pr(mergeStateStatus="BEHIND"), merge_base_returncode=1)

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "waiting", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [])
        self.assertNotIn(exact_head_rest_merge(), runner.commands)
        # The ephemeral test-merge must never be pushed anywhere.
        self.assertFalse(any(command[:2] == ["git", "push"] for command in runner.commands))

    def test_approved_gated_pr_behind_dev_blocks_on_a_real_conflict(self) -> None:
        """A genuine conflict is not the same as staleness: rebasing to fix
        it would move the head past what the reviewer approved, so this
        needs the owner, not another wait cycle."""

        runner = self._runner(
            open_pr(mergeStateStatus="BEHIND"),
            merge_base_returncode=1,
            ephemeral_merge_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("real conflict, not just staleness", result.detail)
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))
        self.assertIn(["git", "merge", "--abort"], runner.commands)

    def test_restored_original_pair_merges_through_the_unchanged_gate_but_red_ci_blocks(self) -> None:
        """RC4 WP4.3: a restored pair passes the same gate; CI stays authoritative."""

        mismatched = task_row(owner="Claude2", reviewer="Copilot", generation=2)
        restored = task_row(owner="Codex", reviewer="Claude", generation=3)
        events = [approval_event()]
        # Before restoration: reviewer drift keeps the formal gate closed.
        for _round in range(3):  # consecutive integration rounds stay blocked
            runner = self._runner(open_pr())
            result = auto_integrator.integrate_candidate(
                self.candidate, self.settings, runner, execute=True,
                gate=self._gate(tasks=[mismatched], events=events),
            )
            self.assertEqual(result.action, "blocked")
            self.assertIn("approval_reviewer_mismatch", result.detail)
            self.assertFalse(any(c[:3] == ["gh", "pr", "merge"] for c in runner.commands))
        # After restoration the exact original approval merges...
        runner = self._runner(open_pr())
        result = auto_integrator.integrate_candidate(
            self.candidate, self.settings, runner, execute=True,
            gate=self._gate(tasks=[restored], events=events),
        )
        self.assertEqual(result.action, "merged", result.detail)
        # ...and a red required check still prevents any merge.
        red = open_pr(statusCheckRollup=[{"name": "Service suites", "conclusion": "FAILURE"}])
        runner = self._runner(red)
        result = auto_integrator.integrate_candidate(
            self.candidate, self.settings, runner, execute=True,
            gate=self._gate(tasks=[restored], events=events),
        )
        self.assertNotEqual(result.action, "merged")
        self.assertNotIn(exact_head_rest_merge(), runner.commands)

    def test_approved_gated_pr_merges_the_exact_head_without_auto(self) -> None:
        runner = self._runner(open_pr())

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "merged")
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [])
        self.assertIn(exact_head_rest_merge(), runner.commands)
        self.assertFalse(any("--auto" in command for command in runner.commands))

    def test_approved_gated_pr_revokes_a_standing_auto_merge_request_first(self) -> None:
        """PR #4227's hazard: never leave a merge grant armed for the next push."""

        pr = open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:45:00Z"})
        runner = self._runner(pr)

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "merged")
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(
            merge_commands,
            [["gh", "pr", "merge", "100", "--disable-auto"]],
        )
        self.assertIn(exact_head_rest_merge(), runner.commands)

    def test_successful_revocation_that_still_reads_armed_never_merges(self) -> None:
        """A zero exit from gh is not proof that GitHub withdrew the grant."""

        runner = self._runner(
            open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:45:00Z"}),
            disable_auto_clears_request=False,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("readback still shows autoMergeRequest armed", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [["gh", "pr", "merge", "100", "--disable-auto"]])
        self.assertIn(["gh", "pr", "view", "100", "--json", "autoMergeRequest"], runner.commands)
        self.assertFalse(any("--match-head-commit" in command for command in runner.commands))
        self.assertFalse(
            any("scripts/ai_status.py" in " ".join(command) and "done" in command for command in runner.commands)
        )

    def test_failed_auto_merge_revocation_never_reaches_the_merge(self) -> None:
        """An armed merge grant the integrator could not revoke blocks the pass.

        Approving this exact head does not make it safe to merge while GitHub
        independently holds authority to land whatever head stands next.
        """

        runner = self._runner(
            open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:45:00Z"}),
            disable_auto_clears_request=False,
            disable_auto_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("--disable-auto` failed", result.detail)
        self.assertIn("readback still shows autoMergeRequest armed", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [["gh", "pr", "merge", "100", "--disable-auto"]])
        self.assertIn(["gh", "pr", "view", "100", "--json", "autoMergeRequest"], runner.commands)
        self.assertFalse(any("--match-head-commit" in command for command in runner.commands))
        self.assertFalse(
            any("scripts/ai_status.py" in " ".join(command) and "done" in command for command in runner.commands)
        )

    def test_nonzero_revocation_can_continue_only_when_readback_proves_off(self) -> None:
        """The live grant, not the command exit status, is authoritative."""

        runner = self._runner(
            open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:45:00Z"}),
            disable_auto_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "merged")
        self.assertIn(["gh", "pr", "view", "100", "--json", "autoMergeRequest"], runner.commands)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(
            merge_commands,
            [["gh", "pr", "merge", "100", "--disable-auto"]],
        )
        self.assertIn(exact_head_rest_merge(), runner.commands)

    def test_unreadable_revocation_readback_never_reaches_the_merge(self) -> None:
        """A command result cannot replace the required live state proof."""

        runner = self._runner(
            open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:45:00Z"}),
            auto_merge_read_fails=True,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("cannot verify autoMergeRequest after revocation", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [["gh", "pr", "merge", "100", "--disable-auto"]])
        self.assertIn(["gh", "pr", "view", "100", "--json", "autoMergeRequest"], runner.commands)
        self.assertFalse(any("--match-head-commit" in command for command in runner.commands))

    def test_failed_revocation_on_an_unapproved_pr_still_reports_the_gate_reason(self) -> None:
        """A gate refusal is the more precise diagnosis; it must not be masked."""

        runner = self._runner(
            open_pr(autoMergeRequest={"enabledAt": "2026-07-26T11:31:00Z"}),
            disable_auto_clears_request=False,
            disable_auto_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("approval_record_missing", result.detail)
        self.assertIn("still set on this PR", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [["gh", "pr", "merge", "100", "--disable-auto"]])
        self.assertIn(["gh", "pr", "view", "100", "--json", "autoMergeRequest"], runner.commands)

    def test_gated_pr_behind_dev_waits_without_queue_or_force_push(self) -> None:
        """A BEHIND exact head is observed, never queued, rebased, or pushed."""

        runner = self._runner(
            open_pr(mergeStateStatus="BEHIND"),
            merge_base_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "waiting", result.detail)
        self.assertIn(
            ["git", "merge-base", "--is-ancestor", "origin/dev", "b" * 40],
            runner.commands,
        )
        self.assertFalse(any(command[:2] == ["git", "rebase"] for command in runner.commands))
        self.assertFalse(any(command[:2] == ["git", "push"] for command in runner.commands))
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [])
        self.assertNotIn(exact_head_rest_merge(), runner.commands)

    def test_behind_gated_pr_has_auto_merge_revoked_before_any_merge_probe(self) -> None:
        """PR #4201's shape: BEHIND, unapproved, auto-merge still armed."""

        pr = open_pr(
            mergeStateStatus="BEHIND",
            autoMergeRequest={"enabledAt": "2026-07-26T11:31:00Z"},
        )
        runner = self._runner(pr)

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row(status="in_progress")], events=[]),
        )

        self.assertEqual(result.action, "blocked")
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [["gh", "pr", "merge", "100", "--disable-auto"]])

    def test_approved_but_behind_gated_pr_revokes_then_waits_without_queue(self) -> None:
        """A stray auto-merge grant is revoked before anything else runs,
        whether the PR ultimately waits or merges -- the revocation is
        unconditional, not contingent on this PR's outcome."""

        runner = self._runner(
            open_pr(
                mergeStateStatus="BEHIND",
                autoMergeRequest={"enabledAt": "2026-07-26T11:31:00Z"},
            ),
            merge_base_returncode=1,
        )

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "waiting", result.detail)
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(
            merge_commands,
            [["gh", "pr", "merge", "100", "--disable-auto"]],
        )
        self.assertNotIn(exact_head_rest_merge(), runner.commands)
        self.assertFalse(any(command[:2] == ["git", "rebase"] for command in runner.commands))
        self.assertFalse(any(command[:2] == ["git", "push"] for command in runner.commands))

    def test_concurrent_open_prs_for_one_task_branch_fail_closed(self) -> None:
        class AmbiguousRunner(FakeRunner):
            def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                command = [str(arg) for arg in args]
                if command[:3] == ["gh", "pr", "list"] and "open" in command:
                    self.commands.append(command)
                    return completed(command, stdout='[{"number": 100}, {"number": 101}]')
                return super().run(args, **kwargs)

        runner = AmbiguousRunner(pr=open_pr())

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(tasks=[task_row()], events=[approval_event()]),
        )

        self.assertEqual(result.action, "blocked")
        self.assertIn("multiple open PRs", result.detail)
        self.assertFalse(any(command[:3] == ["gh", "pr", "merge"] for command in runner.commands))

    def test_merge_then_review_task_keeps_its_documented_behavior(self) -> None:
        runner = self._runner(open_pr())

        result = auto_integrator.integrate_candidate(
            self.candidate,
            self.settings,
            runner,
            execute=True,
            gate=self._gate(
                tasks=[task_row(status="in_progress", reviewer="Codex", merge_policy="merge_then_review")],
                events=[],
            ),
        )

        self.assertEqual(result.action, "merged")
        merge_commands = [c for c in runner.commands if c[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge_commands, [])
        self.assertIn(exact_head_rest_merge(), runner.commands)


class RealGitExactHeadIntegrationTests(unittest.TestCase):
    """Exercise the approved merge path against a merge-rich real git graph."""

    @staticmethod
    def _git(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            check=True,
            capture_output=True,
            text=True,
        )

    def test_current_merge_rich_exact_head_reaches_match_head_merge_without_rewrite(self) -> None:
        with tempfile.TemporaryDirectory(prefix="exact-head-integrator-") as tmp_text:
            tmp = Path(tmp_text)
            origin = tmp / "origin.git"
            repo = tmp / "repo"
            self._git(["init", "--bare", "--initial-branch=dev", str(origin)], cwd=tmp)
            self._git(["init", "--initial-branch=dev", str(repo)], cwd=tmp)
            self._git(["config", "user.email", "gate@example.test"], cwd=repo)
            self._git(["config", "user.name", "Gate Fixture"], cwd=repo)
            self._git(["remote", "add", "origin", str(origin)], cwd=repo)

            (repo / "base.txt").write_text("base\n", encoding="utf-8")
            self._git(["add", "base.txt"], cwd=repo)
            self._git(["commit", "-m", "base", "--no-verify"], cwd=repo)
            self._git(["push", "-u", "origin", "dev"], cwd=repo)

            self._git(["checkout", "-b", "task/ABC-001"], cwd=repo)
            (repo / "task.txt").write_text("task\n", encoding="utf-8")
            self._git(["add", "task.txt"], cwd=repo)
            self._git(["commit", "-m", "task change", "--no-verify"], cwd=repo)

            self._git(["checkout", "dev"], cwd=repo)
            (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
            self._git(["add", "dev.txt"], cwd=repo)
            self._git(["commit", "-m", "dev advance", "--no-verify"], cwd=repo)
            self._git(["push", "origin", "dev"], cwd=repo)

            self._git(["checkout", "task/ABC-001"], cwd=repo)
            self._git(["merge", "--no-ff", "dev", "-m", "compose dev", "--no-verify"], cwd=repo)
            (repo / "after-merge.txt").write_text("reviewed\n", encoding="utf-8")
            self._git(["add", "after-merge.txt"], cwd=repo)
            self._git(["commit", "-m", "reviewed head", "--no-verify"], cwd=repo)
            self._git(["push", "-u", "origin", "task/ABC-001"], cwd=repo)

            exact_head = self._git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
            counts = self._git(
                ["rev-list", "--left-right", "--count", "origin/dev...HEAD"],
                cwd=repo,
            ).stdout.split()
            self.assertEqual(counts[0], "0")
            self.assertGreater(int(counts[1]), 0)
            self.assertGreater(
                int(self._git(["rev-list", "--min-parents=2", "--count", "HEAD"], cwd=repo).stdout),
                0,
            )

            pr = open_pr(
                headRefOid=exact_head,
                commits=[{"oid": exact_head, "committedDate": "2026-07-26T11:30:00Z"}],
            )

            class RealGitRunner(FakeRunner):
                def run(self, args: Sequence[str], **kwargs: Any):  # type: ignore[override]
                    command = [str(arg) for arg in args]
                    if command and command[0] == "git":
                        return auto_integrator.CommandRunner.run(self, args, **kwargs)
                    return super().run(args, **kwargs)

                def run_shell(self, command: str, **kwargs: Any):  # type: ignore[override]
                    return auto_integrator.CommandRunner.run_shell(self, command, **kwargs)

            runner = RealGitRunner(pr=pr)
            result = auto_integrator.integrate_candidate(
                auto_integrator.TaskCandidate(
                    task_id="ABC-001",
                    title="Ready",
                    owner="Codex",
                    reviewer="Claude",
                    branch="task/ABC-001",
                ),
                auto_integrator.Settings(),
                runner,
                root=repo,
                execute=True,
                extra_smoke_commands=(
                    f'test "$(git rev-parse HEAD)" = "{exact_head}"',
                    "git merge-base --is-ancestor origin/dev HEAD",
                ),
                gate=auto_integrator.ReviewGate(
                    state={"tasks": [task_row()]},
                    events=[
                        approval_event(
                            review_binding=approval_binding(head_sha=exact_head),
                        )
                    ],
                ),
            )

            self.assertEqual(result.action, "merged", result.detail)
            self.assertIn(
                ["git", "merge-base", "--is-ancestor", "origin/dev", exact_head],
                runner.commands,
            )
            self.assertTrue(
                any(
                    command[:4] == ["git", "worktree", "add", "--detach"]
                    and command[-1] == exact_head
                    for command in runner.commands
                )
            )
            self.assertFalse(any(command[:2] == ["git", "rebase"] for command in runner.commands))
            self.assertFalse(any(command[:2] == ["git", "push"] for command in runner.commands))
            self.assertIn(exact_head_rest_merge(exact_head), runner.commands)


FAKE_GH = r"""#!/usr/bin/env bash
if [[ "${GH_AUTH_FAIL:-0}" == "1" ]]; then
  echo "gh: authentication failed" >&2
  exit 4
fi
printf '%s\n' "$*" >> "$GH_LOG"
if [[ "$1 $2" == "pr list" ]]; then
  if [[ "${GH_PR_LIST_FAIL:-0}" == "1" ]]; then
    exit 1
  fi
  printf '%s\n' "${GH_EXISTING_PR:-}"
  exit 0
fi
if [[ "$1 $2" == "pr merge" && " $* " == *" --disable-auto "* ]]; then
  if [[ "${GH_REVOKE_FAIL:-0}" == "1" ]]; then
    exit 1
  fi
  printf 'off\n' > "$GH_STATE_FILE"
  exit 0
fi
if [[ "$1 $2" == "pr view" ]]; then
  if [[ " $* " == *" --json autoMergeRequest "* ]]; then
    cat "$GH_STATE_FILE"
  elif [[ " $* " == *" --json number "* ]]; then
    echo "1"
  else
    echo "https://github.example/pr/1"
  fi
fi
exit 0
"""


class TaskFinalizeShellTests(unittest.TestCase):
    """The PR-opening helper must ask the gate before granting merge authority."""

    def _fixture(
        self,
        task: Mapping[str, Any],
        *,
        committed_delivery: bool,
    ) -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp(prefix="task-finalize-gate-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        origin = tmp / "origin.git"
        repo = tmp / "repo"
        self._git(["init", "--bare", "--initial-branch=dev", str(origin)], cwd=tmp)
        pre_receive = origin / "hooks" / "pre-receive"
        pre_receive.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"${GH_REQUIRE_OFF_BEFORE_PUSH:-0}\" == \"1\" ]]; then\n"
            "  [[ -n \"${GH_STATE_FILE:-}\" ]] || exit 91\n"
            "  [[ \"$(cat \"$GH_STATE_FILE\")\" == \"off\" ]] || exit 92\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        pre_receive.chmod(0o755)
        self._git(["init", "--initial-branch=dev", str(repo)], cwd=tmp)
        self._git(["config", "user.email", "gate@example.test"], cwd=repo)
        self._git(["config", "user.name", "Gate Fixture"], cwd=repo)
        self._git(["remote", "add", "origin", str(origin)], cwd=repo)

        helpers = repo / "scripts" / "git"
        helpers.mkdir(parents=True)
        source = Path(__file__).resolve().parent
        for name in (
            "check_commit_trailers.py",
            "safe_pr.sh",
            "task_finalize.sh",
            "task_review_merge_gate.py",
            "worker_commit.py",
        ):
            (helpers / name).write_text((source / name).read_text(encoding="utf-8"), encoding="utf-8")
        orchestrator = repo / ".orchestrator"
        orchestrator.mkdir()
        (orchestrator / "common.py").write_text(
            (source.parents[1] / ".orchestrator" / "common.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (helpers / "check_commit_trailers.py").chmod(0o755)
        (helpers / "safe_pr.sh").chmod(0o755)
        (helpers / "task_finalize.sh").chmod(0o755)
        (helpers / "worker_commit.py").chmod(0o755)
        (repo / "ai-status.json").write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        self._git(["add", "-A"], cwd=repo)
        self._git(["commit", "-m", "base", "--no-verify"], cwd=repo)
        self._git(["push", "-u", "origin", "dev"], cwd=repo)

        if committed_delivery:
            self._git(["checkout", "-b", f"task/{task['id']}"], cwd=repo)
            (repo / "delivery.txt").write_text("delivered\n", encoding="utf-8")
            self._git(["add", "delivery.txt"], cwd=repo)
            self._git(["commit", "-m", f"{task['id']}: deliver", "--no-verify"], cwd=repo)
        else:
            (repo / "delivery.txt").write_text("delivered\n", encoding="utf-8")

        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        return repo, tmp

    @staticmethod
    def _git(args: Sequence[str], *, cwd: Path) -> None:
        subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)

    @staticmethod
    def _fake_gh_env(
        tmp: Path,
        repo: Path,
        *,
        auto_merge_state: str,
        revoke_fails: bool,
        existing_pr: bool = False,
        ambiguous_pr: bool = False,
        pr_lookup_fails: bool = False,
        require_off_before_push: bool = False,
    ) -> dict[str, str]:
        log = tmp / "gh.log"
        env = dict(os.environ)
        env["PATH"] = f"{tmp / 'bin'}:{env['PATH']}"
        env["GH_LOG"] = str(log)
        state_file = tmp / "auto-merge-state"
        state_file.write_text(auto_merge_state + "\n", encoding="utf-8")
        env["GH_STATE_FILE"] = str(state_file)
        env["GH_REVOKE_FAIL"] = "1" if revoke_fails else "0"
        env["GH_EXISTING_PR"] = "AMBIGUOUS" if ambiguous_pr else ("1" if existing_pr else "")
        env["GH_PR_LIST_FAIL"] = "1" if pr_lookup_fails else "0"
        env["GH_REQUIRE_OFF_BEFORE_PUSH"] = "1" if require_off_before_push else "0"
        env["PANTHEON_STATUS_ROOT"] = str(repo)
        env["PANTHEON_COMMAND_ROOT"] = str(repo)
        return env

    def _run_finalize(
        self,
        task: Mapping[str, Any],
        *,
        auto_merge_state: str = "off",
        revoke_fails: bool = False,
        existing_pr: bool = False,
        ambiguous_pr: bool = False,
        pr_lookup_fails: bool = False,
        require_off_before_push: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        repo, tmp = self._fixture(task, committed_delivery=True)
        env = self._fake_gh_env(
            tmp,
            repo,
            auto_merge_state=auto_merge_state,
            revoke_fails=revoke_fails,
            existing_pr=existing_pr,
            ambiguous_pr=ambiguous_pr,
            pr_lookup_fails=pr_lookup_fails,
            require_off_before_push=require_off_before_push,
        )
        proc = subprocess.run(
            ["bash", "scripts/git/task_finalize.sh", str(task["id"])],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
        )
        return proc, (tmp / "gh.log").read_text(encoding="utf-8")

    def _run_safe_pr(
        self,
        task: Mapping[str, Any],
        *,
        auto_merge_state: str = "off",
        revoke_fails: bool = False,
        existing_pr: bool = False,
        ambiguous_pr: bool = False,
        pr_lookup_fails: bool = False,
        require_off_before_push: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        repo, tmp = self._fixture(task, committed_delivery=False)
        message = tmp / "message.txt"
        message.write_text(
            f"{task['id']}: deliver fixture\n\n"
            "LLM-Agent: Codex\n"
            f"Task-ID: {task['id']}\n"
            "Reviewer: Claude\n",
            encoding="utf-8",
        )
        index_file = Path(f"/tmp/git-index-task-{task['id']}")
        self.addCleanup(index_file.unlink, missing_ok=True)
        env = self._fake_gh_env(
            tmp,
            repo,
            auto_merge_state=auto_merge_state,
            revoke_fails=revoke_fails,
            existing_pr=existing_pr,
            ambiguous_pr=ambiguous_pr,
            pr_lookup_fails=pr_lookup_fails,
            require_off_before_push=require_off_before_push,
        )
        proc = subprocess.run(
            [
                "bash",
                "scripts/git/safe_pr.sh",
                str(task["id"]),
                "--message-file",
                str(message),
                "--scope",
                "delivery.txt",
            ],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
        )
        return proc, (tmp / "gh.log").read_text(encoding="utf-8")

    def test_gated_task_pr_is_opened_without_any_auto_merge(self) -> None:
        proc, calls = self._run_finalize(task_row(id="ABC-001", status="in_progress"))

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("pr create", calls)
        self.assertNotIn("--label auto-merge", calls)
        self.assertNotIn("--auto --merge", calls)
        self.assertNotIn("--disable-auto", calls)
        self.assertIn("auto-merge was already off", proc.stdout)

    def test_task_finalize_revokes_a_standing_request_and_verifies_it_off(self) -> None:
        proc, calls = self._run_finalize(
            task_row(id="ABC-001", status="in_progress"),
            auto_merge_state="armed",
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("pr merge task/ABC-001 --disable-auto", calls)
        self.assertGreaterEqual(calls.count("--json autoMergeRequest"), 2)
        self.assertIn("standing auto-merge request revoked and verified off", proc.stdout)

    def test_task_finalize_revokes_existing_pr_before_pushing_new_head(self) -> None:
        proc, calls = self._run_finalize(
            task_row(id="ABC-001", status="in_progress"),
            auto_merge_state="armed",
            existing_pr=True,
            require_off_before_push=True,
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("pr create", calls)
        self.assertIn("pr merge 1 --disable-auto", calls)
        self.assertGreaterEqual(calls.count("--json autoMergeRequest"), 3)
        self.assertIn("before push", proc.stdout)

    def test_task_finalize_ambiguous_pr_lookup_fails_before_push(self) -> None:
        proc, calls = self._run_finalize(
            task_row(id="ABC-001", status="in_progress"),
            ambiguous_pr=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("multiple open PRs", proc.stderr)
        self.assertNotIn("→ push", proc.stdout)
        self.assertNotIn("pr create", calls)

    def test_task_finalize_fails_closed_when_revocation_leaves_request_armed(self) -> None:
        proc, calls = self._run_finalize(
            task_row(id="ABC-001", status="in_progress"),
            auto_merge_state="armed",
            revoke_fails=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("pr merge task/ABC-001 --disable-auto", calls)
        self.assertGreaterEqual(calls.count("--json autoMergeRequest"), 2)
        self.assertIn("auto-merge remains armed", proc.stderr)
        self.assertNotIn("open with auto-merge disabled", proc.stdout)

    def test_merge_then_review_task_is_submitted_without_auto_merge(self) -> None:
        proc, calls = self._run_finalize(
            task_row(id="ABC-001", status="in_progress", reviewer="Codex", merge_policy="merge_then_review")
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("--label auto-merge", calls)
        self.assertNotIn("--auto --merge", calls)
        self.assertNotIn("--disable-auto", calls)
        self.assertIn("canonical supervisor integration runner", proc.stdout)

    def test_safe_pr_merge_then_review_is_submitted_without_auto_merge(self) -> None:
        proc, calls = self._run_safe_pr(
            task_row(
                id="ABC-001",
                status="in_progress",
                reviewer="Codex",
                merge_policy="merge_then_review",
            )
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("--label auto-merge", calls)
        self.assertNotIn("--auto --merge", calls)
        self.assertNotIn("--disable-auto", calls)
        self.assertIn("canonical supervisor integration runner", proc.stdout)

    def test_safe_pr_revokes_a_standing_request_and_verifies_it_off(self) -> None:
        proc, calls = self._run_safe_pr(
            task_row(id="ABC-001", status="in_progress"),
            auto_merge_state="armed",
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("pr merge 1 --disable-auto", calls)
        self.assertGreaterEqual(calls.count("--json autoMergeRequest"), 2)
        self.assertIn("standing auto-merge request revoked and verified off", proc.stdout)

    def test_safe_pr_revokes_existing_pr_before_pushing_new_head(self) -> None:
        proc, calls = self._run_safe_pr(
            task_row(id="ABC-001", status="in_progress"),
            auto_merge_state="armed",
            existing_pr=True,
            require_off_before_push=True,
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("pr create", calls)
        self.assertIn("pr merge 1 --disable-auto", calls)
        self.assertGreaterEqual(calls.count("--json autoMergeRequest"), 3)
        self.assertIn("pre-push revoke", proc.stdout)

    def test_safe_pr_unreadable_pr_lookup_fails_before_push(self) -> None:
        proc, calls = self._run_safe_pr(
            task_row(id="ABC-001", status="in_progress"),
            pr_lookup_fails=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cannot resolve existing PR", proc.stdout + proc.stderr)
        self.assertNotIn("push task branch", proc.stdout)
        self.assertNotIn("pr create", calls)

    def test_safe_pr_fails_closed_when_revocation_leaves_request_armed(self) -> None:
        proc, calls = self._run_safe_pr(
            task_row(id="ABC-001", status="in_progress"),
            auto_merge_state="armed",
            revoke_fails=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("pr merge 1 --disable-auto", calls)
        self.assertGreaterEqual(calls.count("--json autoMergeRequest"), 2)
        self.assertIn("auto-merge remains armed", proc.stdout + proc.stderr)
        self.assertNotIn("DONE — task", proc.stdout)

    def test_safe_pr_distinguishes_an_already_off_request(self) -> None:
        proc, calls = self._run_safe_pr(task_row(id="ABC-001", status="in_progress"))

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("--disable-auto", calls)
        self.assertIn("auto-merge was already off", proc.stdout)

    def _run_finalize_linked_worktree(
        self,
        task: Mapping[str, Any],
        *,
        auto_merge_state: str = "off",
        existing_pr: bool = False,
        protect_config: bool = True,
        auth_fails: bool = False,
        remote_rejects: bool = False,
        on_wrong_branch: bool = False,
        zero_commits_ahead: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], str, Path, Path, bytes]:
        tmp = Path(tempfile.mkdtemp(prefix="task-finalize-gate-wt-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        origin = tmp / "origin.git"
        self._git(["init", "--bare", "--initial-branch=dev", str(origin)], cwd=tmp)

        central = tmp / "central"
        self._git(["init", "--initial-branch=dev", str(central)], cwd=tmp)
        self._git(["config", "user.email", "gate@example.test"], cwd=central)
        self._git(["config", "user.name", "Gate Fixture"], cwd=central)
        self._git(["remote", "add", "origin", str(origin)], cwd=central)

        helpers = central / "scripts" / "git"
        helpers.mkdir(parents=True)
        source = Path(__file__).resolve().parent
        for name in (
            "check_commit_trailers.py",
            "safe_pr.sh",
            "task_finalize.sh",
            "task_review_merge_gate.py",
            "worker_commit.py",
        ):
            (helpers / name).write_text((source / name).read_text(encoding="utf-8"), encoding="utf-8")
        orchestrator = central / ".orchestrator"
        orchestrator.mkdir()
        (orchestrator / "common.py").write_text(
            (source.parents[1] / ".orchestrator" / "common.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (helpers / "check_commit_trailers.py").chmod(0o755)
        (helpers / "safe_pr.sh").chmod(0o755)
        (helpers / "task_finalize.sh").chmod(0o755)
        (helpers / "worker_commit.py").chmod(0o755)
        (central / "ai-status.json").write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        self._git(["add", "-A"], cwd=central)
        self._git(["commit", "-m", "base", "--no-verify"], cwd=central)
        self._git(["push", "-u", "origin", "dev"], cwd=central)

        if remote_rejects:
            hook = origin / "hooks" / "pre-receive"
            hook.write_text("#!/bin/sh\necho 'remote push rejected' >&2\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)

        worktree = tmp / "worktree"
        branch_name = f"task/{task['id']}"
        self._git(["worktree", "add", "-b", branch_name, str(worktree)], cwd=central)
        if not zero_commits_ahead:
            (worktree / "delivery.txt").write_text("delivered\n", encoding="utf-8")
            self._git(["add", "delivery.txt"], cwd=worktree)
            self._git(["commit", "-m", f"{task['id']}: deliver", "--no-verify"], cwd=worktree)

        if on_wrong_branch:
            self._git(["checkout", "-b", "wrong-branch"], cwd=worktree)

        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)

        env = self._fake_gh_env(
            tmp,
            worktree,
            auto_merge_state=auto_merge_state,
            revoke_fails=False,
            existing_pr=existing_pr,
        )
        if auth_fails:
            env["GH_AUTH_FAIL"] = "1"

        config_file = central / ".git" / "config"
        config_bytes = config_file.read_bytes()
        if protect_config:
            config_file.chmod(0o444)
            (central / ".git").chmod(0o555)

            def _restore() -> None:
                try:
                    (central / ".git").chmod(0o755)
                    config_file.chmod(0o644)
                except OSError:
                    pass
            self.addCleanup(_restore)

        proc = subprocess.run(
            ["bash", "scripts/git/task_finalize.sh", str(task["id"])],
            cwd=str(worktree),
            env=env,
            capture_output=True,
            text=True,
        )
        log_content = (tmp / "gh.log").read_text(encoding="utf-8") if (tmp / "gh.log").exists() else ""
        return proc, log_content, central, origin, config_bytes

    def test_task_finalize_linked_worktree_with_protected_config_succeeds(self) -> None:
        task = task_row(id="ABC-001", status="in_progress")
        proc, calls, central, origin, config_bytes = self._run_finalize_linked_worktree(task)

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("auto-merge was already off", proc.stdout)
        self.assertIn("pr create", calls)
        # Verify protected config was never modified
        self.assertEqual((central / ".git" / "config").read_bytes(), config_bytes)
        # Verify explicit task branch was pushed to origin
        out = subprocess.run(
            ["git", "rev-parse", "refs/heads/task/ABC-001"],
            cwd=str(origin),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(out.stdout.strip())
        # Verify dev ref on origin was not modified
        dev_out = subprocess.run(
            ["git", "rev-parse", "refs/heads/dev"],
            cwd=str(origin),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(dev_out.stdout.strip())

    def test_task_finalize_linked_worktree_existing_pr_reuse(self) -> None:
        task = task_row(id="ABC-001", status="in_progress")
        proc, calls, central, origin, config_bytes = self._run_finalize_linked_worktree(
            task,
            existing_pr=True,
            auto_merge_state="armed",
        )

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("pr create", calls)
        self.assertIn("pr merge 1 --disable-auto", calls)
        self.assertIn("standing auto-merge request revoked and verified off", proc.stdout)
        self.assertEqual((central / ".git" / "config").read_bytes(), config_bytes)

    def test_task_finalize_linked_worktree_fails_on_wrong_branch(self) -> None:
        task = task_row(id="ABC-001", status="in_progress")
        proc, calls, central, origin, config_bytes = self._run_finalize_linked_worktree(
            task,
            on_wrong_branch=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ERROR: not on task/ABC-001", proc.stderr)
        self.assertNotIn("→ push", proc.stdout)
        self.assertNotIn("pr create", calls)

    def test_task_finalize_linked_worktree_fails_on_zero_commits_ahead(self) -> None:
        task = task_row(id="ABC-001", status="in_progress")
        proc, calls, central, origin, config_bytes = self._run_finalize_linked_worktree(
            task,
            zero_commits_ahead=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("nothing to PR", proc.stderr)
        self.assertNotIn("→ push", proc.stdout)
        self.assertNotIn("pr create", calls)

    def test_task_finalize_linked_worktree_fails_on_remote_push_failure(self) -> None:
        task = task_row(id="ABC-001", status="in_progress")
        proc, calls, central, origin, config_bytes = self._run_finalize_linked_worktree(
            task,
            remote_rejects=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("open PR", proc.stdout)
        self.assertNotIn("pr create", calls)

    def test_task_finalize_linked_worktree_fails_on_auth_failure(self) -> None:
        task = task_row(id="ABC-001", status="in_progress")
        proc, calls, central, origin, config_bytes = self._run_finalize_linked_worktree(
            task,
            auth_fails=True,
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refusing to push", proc.stderr)
        self.assertNotIn("→ push", proc.stdout)


if __name__ == "__main__":
    unittest.main()
