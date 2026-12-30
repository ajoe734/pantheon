from __future__ import annotations

import json
from pathlib import Path

import pytest

from acceptance import finmind_schedule as fs

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = 100
SHA = "a" * 40
IMAGE = "sha256:" + "1" * 64
CALL_ID = f"{RUN_ID}-1798453920-1-2"  # 2026-12-28T10:32:00Z
LIMIT = 6442450944
SCRIPT = (ROOT / fs.CALLER_SCRIPT).read_text(encoding="utf-8")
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
        "gate_ranking_fingerprint_ms": 0.5,
        **{name: 1.5 for name in fs.PHASES},
        **over,
    }
    return "2026-12-28T10:40:00.123456789Z " + json.dumps(
        {k: v for k, v in event.items() if v is not None}
    )


def _harness() -> dict:
    memory = {"cgroup_memory_headroom_mb": 100.0, "cgroup_memory_max_mb": 6144.0, "cgroup_memory_current_mb": 6044.0}
    return {
        "measured_at": "2026-12-28T11:05:00Z",
        "memory_start": dict(memory),
        "memory_end": dict(memory),
        "profile_calls": [{"total_ms": 5, "memory": dict(memory)}],
    }


def _good() -> dict:
    files = {
        f"{cid}-refresh-outcome.json": {
            "call_id": CALL_ID,
            "connector_id": cid,
            "status": "completed",
            "reason": "refreshed",
        }
        for cid in fs.PROFILES
    }
    files["steady-restore-check.json"] = {
        "call_id": CALL_ID,
        "status": "healthy",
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
        "contains_fix": lambda sha: sha != "0" * 40,
        "script_at": lambda sha: SCRIPT,
        "log": "\n".join(_event(cid) for cid in fs.PROFILES),
        # The hosted source-ingest image has no revision label.
        "inspect": [
            {
                "Image": IMAGE,
                "Created": "2026-12-28T09:00:00.123456789Z",
                "Config": {
                    "Env": ["PORT=8097", "PANTHEON_ENV=dev"],
                    "Labels": {
                        "com.docker.compose.project": "pantheon",
                        "com.docker.compose.service": "source-ingest",
                    },
                },
            }
        ],
        "receipt": {
            "schema_version": "pantheon.deployment.backend_required_components_receipt.v1",
            "status": "passed",
            "deployment_environment": "dev",
            "deploy_source_sha": "b" * 40,
            "services": {
                "source-ingest": {"image_id": IMAGE, "image_revision": None, "matches_expected_image": True}
            },
        },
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
    report = fs.evaluate(**data)
    assert report["verdict"] != "pass"
    return report["handler_checks"]


def _log(**over):
    """Replace the monthly call and keep the other two good."""

    def mutate(data):
        data["log"] = "\n".join(
            [_event(fs.PROFILES[0], **over), *(_event(cid) for cid in fs.PROFILES[1:])]
        )

    return mutate


MONTHLY = f"{fs.PROFILES[0]}-refresh-outcome.json"


def test_complete_evidence_still_lacks_client_wall_time() -> None:
    report = fs.evaluate(**_good())
    assert (report["handler_checks"], report["verdict"]) == ("pass", "undeterminable"), report
    assert report["client_wall_time_observed"] is False
    assert report["timing_basis"] == "handler_total_ms_only"
    assert report["missing"] == ["client wall time of the schedule calls (only handler total_ms is recorded)"]
    assert report["profiles"][fs.PROFILES[0]]["calls"][0]["enqueue_ms"] == 1.5
    assert report["memory"]["peak_headroom_bytes"] == 2


def _memory(data) -> dict:
    return data["files"]["steady-restore-check.json"]["bounded_runtime"]


def _peak_at_limit(data, harness=None) -> None:
    _memory(data).update(memory_peak_bytes=LIMIT, memory_limit_bytes=LIMIT)
    data["harness"] = harness


def test_peak_at_limit_without_oom_warns_and_reports_measured_headroom() -> None:
    data = _good()
    _peak_at_limit(data, _harness())
    report = fs.evaluate(**data)
    assert report["handler_checks"] == "pass", report
    assert report["warnings"][0].startswith("peak_at_limit")
    assert report["memory"]["measured_headroom_mb_min"] == 100.0


def _replace_last(text: str, old: str, new: str) -> str:
    head, found, tail = text.rpartition(old)
    assert found
    return head + new + tail


def _script(changed: str):
    assert changed != SCRIPT
    return lambda d: d.update(script_at=lambda sha: changed)


@pytest.mark.parametrize(
    "mutate",
    [
        _log(total_ms=20000.1),
        _log(outcome="lock_timeout", lock_timed_out=True),
        lambda d: d["files"][MONTHLY].update(reason="active-universe/schedule failed: timed out"),
        lambda d: d["files"][MONTHLY].update(
            status="failed", log="", reason="failed to prepare bounded source refresh dataset x"
        ),
        _script(SCRIPT.replace("timeout: float = 30.0", "timeout: float = 60.0")),
        _script(_replace_last(SCRIPT, fs.SCHEDULE_URL_ARGUMENT, fs.SCHEDULE_URL_ARGUMENT + " timeout=60.0,")),
        _script(
            SCRIPT.replace(
                'timeout=30.0) as resp:\n        raw = resp.read().decode("utf-8")\n        schedule_resp',
                'timeout=60.0) as resp:\n        raw = resp.read().decode("utf-8")\n        schedule_resp',
            )
        ),
        lambda d: _memory(d).update(oom_killed=True),
    ],
    ids=[
        "over_20s",
        "lock_timeout",
        "caller_timeout_error",
        "failed_with_empty_log",
        "default_timeout_changed",
        "call_site_override",
        "cash_call_site_changed",
        "oom",
    ],
)
def test_observed_violations_fail(mutate) -> None:
    assert _verdict(mutate) == "fail"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(files={}),
        lambda d: d["files"].pop(MONTHLY),
        lambda d: d["files"][MONTHLY].update(status="skipped", reason="weekend"),
        lambda d: d["files"][MONTHLY].update(call_id="99-1798453920-1-2"),
        lambda d: d["files"][MONTHLY].update(call_id=f"{RUN_ID}-1798000000-1-2"),
        lambda d: d["files"][MONTHLY].update(connector_id=fs.PROFILES[1]),
        lambda d: d["run"].pop("run_attempt"),
        lambda d: d.update(contains_fix=lambda sha: sha != "b" * 40),
        lambda d: d["receipt"]["services"]["source-ingest"].update(image_id="sha256:" + "2" * 64),
        lambda d: d["receipt"]["services"]["source-ingest"].update(matches_expected_image=False),
        lambda d: d["receipt"].update(status="failed"),
        lambda d: d["receipt"].update(deployment_environment="staging"),
        lambda d: d.update(receipt=None),
        lambda d: d["inspect"][0]["Config"]["Labels"].update({"org.opencontainers.image.revision": "0" * 40}),
        lambda d: d["inspect"][0]["Config"]["Labels"].update({"com.docker.compose.project": "other"}),
        lambda d: d["inspect"][0]["Config"].update(Env=["PANTHEON_ENV=staging"]),
        lambda d: d["inspect"][0].update(Created="2026-12-28T10:50:00Z"),
        lambda d: d.update(inspect=None),
        lambda d: d.update(log=None),
        lambda d: d.update(log=None, harness=_harness()),
        lambda d: d.update(log=d["log"].replace("2026-12-28", "2026-12-27")),
        _log(enqueue=False),
        _log(total_ms=None),
        _log(total_ms=float("nan")),
        _log(total_ms=float("inf")),
        _log(enqueue_ms=None),
        _log(gate_ranking_fingerprint_ms=None),
        lambda d: d.update(script_at=lambda sha: SCRIPT.replace(fs.SCHEDULE_URL_ARGUMENT, "url,")),
        lambda d: d["plan"]["connector_updates"].pop(),
        lambda d: d["watermarks"].pop(),
        lambda d: d["watermarks"][0]["watermark"].update(updated_at="2026-12-27T10:45:00Z"),
        lambda d: d["files"]["steady-restore-check.json"].pop("bounded_runtime"),
        _peak_at_limit,
        lambda d: _peak_at_limit(d, {**_harness(), "measured_at": "2026-12-27T00:00:00Z"}),
        lambda d: _peak_at_limit(d, {**_harness(), "memory_end": {}}),
    ],
    ids=[
        "empty_sample",
        "one_profile_missing",
        "skipped",
        "other_run",
        "other_attempt_call",
        "wrong_connector",
        "no_attempt",
        "wrong_version_deploy",
        "other_image",
        "image_not_expected",
        "receipt_failed",
        "receipt_other_environment",
        "no_receipt",
        "wrong_version_label",
        "other_compose_project",
        "other_container_env",
        "call_before_container",
        "no_image",
        "no_call_timing",
        "offline_timing_only",
        "events_outside_window",
        "plan_only_call",
        "no_total",
        "nan_total",
        "infinite_total",
        "missing_phase",
        "no_fingerprint",
        "unknown_call_sites",
        "missing_coverage",
        "missing_cursor",
        "stale_cursor",
        "no_memory",
        "peak_at_limit_without_harness",
        "stale_harness",
        "unusable_harness",
    ],
)
def test_incomplete_or_mismatched_evidence_never_passes(mutate) -> None:
    assert _verdict(mutate) == "undeterminable"


def test_plan_only_call_does_not_taint_the_enqueue_call() -> None:
    def mutate(data):
        data["log"] += "\n" + _event(fs.PROFILES[0], enqueue=False, enqueued_count=0, total_ms=25000)

    assert _verdict(mutate) == "pass"


@pytest.mark.parametrize("sample", EMPTY_SAMPLES, ids=lambda s: str(s["run_id"]))
def test_pr_9316_empty_samples_are_not_passed(sample) -> None:
    report = fs.evaluate(
        run={
            "id": sample["run_id"],
            "run_attempt": 1,
            "path": fs.WORKFLOW,
            "status": "completed",
            "head_sha": sample["workflow_head_sha"],
            "run_started_at": sample["job_started_at"],
            "updated_at": sample["updated_at"],
        },
        files={},
        contains_fix=lambda sha: True,
        script_at=lambda sha: SCRIPT,
    )
    assert report["verdict"] == "undeterminable"


def test_caller_and_budget_constants_match_the_repository() -> None:
    assert fs.caller_timeouts(SCRIPT) == ([], [])
    router = (ROOT / "services/source_ingestion/routers/catalog_controller.py").read_text(encoding="utf-8")
    assert f"ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS: float = {fs.BUDGET_SECONDS}" in router
