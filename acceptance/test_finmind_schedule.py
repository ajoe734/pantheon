from __future__ import annotations

import json
from pathlib import Path

import pytest

from acceptance import finmind_schedule as fs

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = 100
SHA = "a" * 40
# The four runs PR #9316 read: none executed the fundamentals profiles.
EMPTY_SAMPLES = json.loads(
    (
        ROOT
        / "docs/deployment/evidence/FINMIND-GATE-SCHEDULE-UNDER-CALLER-TIMEOUT-20261225-HOSTED-READBACK/evidence.json"
    ).read_text(encoding="utf-8")
)["refresh_runs"]


def _event(cid: str, **over) -> str:
    event = {
        "event": "active_universe_schedule",
        "outcome": "ok",
        "connectors": [cid],
        "enqueue": True,
        "enqueued_count": 1,
        "lock_timed_out": False,
        "budget_seconds": 20.0,
        **{name: 1.5 for name in fs.PHASES},
        **over,
    }
    return "2026-12-28T10:40:00.123456789Z " + json.dumps(
        {k: v for k, v in event.items() if v is not None}
    )


def _good() -> dict:
    files = {
        f"{cid}-refresh-outcome.json": {"call_id": f"{RUN_ID}-1", "status": "completed", "reason": "refreshed"}
        for cid in fs.PROFILES
    }
    files["steady-restore-check.json"] = {
        "call_id": f"{RUN_ID}-2",
        "status": "restored",
        "bounded_runtime": {"memory_peak_bytes": 4, "memory_limit_bytes": 6, "oom_killed": False},
    }
    return {
        "run": {
            "id": RUN_ID,
            "run_attempt": 1,
            "path": fs.WORKFLOW,
            "status": "completed",
            "head_sha": SHA,
            "run_started_at": "2026-12-28T10:30:00Z",
            "updated_at": "2026-12-28T11:00:00Z",
        },
        "files": files,
        "contains_fix": lambda sha: True,
        "script_at": lambda sha: fs.CALLER_SIGNATURE,
        "log": "\n".join(_event(cid) for cid in fs.PROFILES),
        "inspect": [
            {
                "Image": "sha256:" + "1" * 64,
                "Created": "2026-12-28T10:31:00Z",
                "Config": {"Labels": {"org.opencontainers.image.revision": "b" * 40}},
            }
        ],
        "plan": {
            "connector_updates": [
                {"connector_id": cid, "gate_coverage": {"status": "ok"}} for cid in fs.GATE_PROFILES
            ]
        },
        "watermarks": [
            {"watermark": {"connector_id": cid, "value": "c1", "updated_at": "2026-12-28T10:45:00Z"}}
            for cid in fs.GATE_PROFILES
        ],
    }


def _verdict(mutate) -> str:
    data = _good()  # fresh nested objects on every call
    mutate(data)
    return fs.evaluate(**data)["verdict"]


def _log(**over):
    """Replace the monthly call and keep the other two good."""

    def mutate(data):
        data["log"] = "\n".join(
            [_event(fs.PROFILES[0], **over), *(_event(cid) for cid in fs.PROFILES[1:])]
        )

    return mutate


MONTHLY = f"{fs.PROFILES[0]}-refresh-outcome.json"


def test_complete_same_run_evidence_passes_and_lists_phases() -> None:
    report = fs.evaluate(**_good())
    assert report["verdict"] == "pass", report
    assert report["profiles"][fs.PROFILES[0]]["calls"][0]["enqueue_ms"] == 1.5
    assert report["memory"]["headroom_bytes"] == 2


@pytest.mark.parametrize(
    "mutate",
    [
        _log(total_ms=20000.1),
        _log(outcome="lock_timeout", lock_timed_out=True),
        lambda d: d["files"][MONTHLY].update(reason="active-universe/schedule failed: timed out"),
        lambda d: d.update(script_at=lambda sha: "timeout: float = 60.0"),
        lambda d: d["files"]["steady-restore-check.json"]["bounded_runtime"].update(oom_killed=True),
    ],
    ids=["over_20s", "lock_timeout", "caller_timeout_error", "caller_timeout_changed", "oom"],
)
def test_observed_violations_fail(mutate) -> None:
    assert _verdict(mutate) == "fail"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(files={}),
        lambda d: d["files"].pop(MONTHLY),
        lambda d: d["files"][MONTHLY].update(status="skipped", reason="weekend"),
        lambda d: d["files"][MONTHLY].update(call_id="99-1"),
        lambda d: d.update(contains_fix=lambda sha: sha != "b" * 40),
        lambda d: d["inspect"][0].update(Created="2026-12-28T10:50:00Z"),
        lambda d: d.update(inspect=None),
        lambda d: d.update(log=None),
        lambda d: d.update(log=None, harness={"profile_calls": [{"total_ms": 5}]}),
        lambda d: d.update(log=d["log"].replace("2026-12-28", "2026-12-27")),
        _log(total_ms=None),
        _log(enqueue_ms=None),
        lambda d: d["plan"]["connector_updates"].pop(),
        lambda d: d["watermarks"].pop(),
        lambda d: d["watermarks"][0]["watermark"].update(updated_at="2026-12-27T10:45:00Z"),
        lambda d: d["files"]["steady-restore-check.json"].pop("bounded_runtime"),
    ],
    ids=[
        "empty_sample",
        "one_profile_missing",
        "skipped",
        "other_run",
        "cross_version_image",
        "call_before_container",
        "no_image",
        "no_call_timing",
        "offline_timing_only",
        "events_outside_window",
        "no_total",
        "missing_phase",
        "missing_coverage",
        "missing_cursor",
        "stale_cursor",
        "no_memory",
    ],
)
def test_incomplete_or_mismatched_evidence_never_passes(mutate) -> None:
    assert _verdict(mutate) == "undeterminable"


@pytest.mark.parametrize("sample", EMPTY_SAMPLES, ids=lambda s: str(s["run_id"]))
def test_pr_9316_empty_samples_are_not_passed(sample) -> None:
    report = fs.evaluate(
        run={
            "id": sample["run_id"],
            "path": fs.WORKFLOW,
            "status": "completed",
            "head_sha": sample["workflow_head_sha"],
            "run_started_at": sample["job_started_at"],
            "updated_at": sample["updated_at"],
        },
        files={},
        contains_fix=lambda sha: True,
        script_at=lambda sha: fs.CALLER_SIGNATURE,
    )
    assert report["verdict"] == "undeterminable"


def test_caller_and_budget_constants_match_the_repository() -> None:
    assert fs.CALLER_SIGNATURE in (ROOT / fs.CALLER_SCRIPT).read_text(encoding="utf-8")
    router = (ROOT / "services/source_ingestion/routers/catalog_controller.py").read_text(encoding="utf-8")
    assert f"ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS: float = {fs.BUDGET_SECONDS}" in router
