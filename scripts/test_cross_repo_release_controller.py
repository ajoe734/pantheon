from __future__ import annotations

import json
import http.client
import re
import urllib.error
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.cross_repo_release_controller import (
    ControllerError,
    DEPLOY_WORKFLOW,
    GATE_WORKFLOW,
    ExpectedRun,
    ProofStateMachine,
    coordinate_release,
    create_candidate_record,
    derive_pair_id,
    restore_read_only_profile,
    validate_candidate_override,
    validate_run,
    verify_served_identity,
)


FRONTEND_SHA = "1" * 40
BACKEND_SHA = "a" * 40
CANDIDATE_ID = "c" * 64
MANIFEST_SHA = "d" * 64
CONTROLLER_RUN_ID = "12345"
ROOT = Path(__file__).resolve().parents[1]
NONPROD_WORKFLOW = (
    ROOT / ".github" / "workflows" / "nonprod-deploy.yml"
).read_text(encoding="utf-8")
COMPENSATION_SCRIPT = (
    ROOT / "scripts" / "compensate_cross_repo_release.sh"
).read_text(encoding="utf-8")
COMPENSATION_EVIDENCE = (
    ROOT / "scripts" / "dev_artifact_compensation_evidence.py"
).read_text(encoding="utf-8")


def _run(
    run_id: int,
    *,
    workflow: str,
    title: str,
    status: str = "completed",
    conclusion: str | None = "success",
    head_sha: str = FRONTEND_SHA,
    head_branch: str = "dev",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "path": f".github/workflows/{workflow}@refs/heads/dev",
        "head_repository": {"full_name": "ajoe734/execute-plans"},
        "repository": {"full_name": "ajoe734/execute-plans"},
        "event": "workflow_dispatch",
        "head_branch": head_branch,
        "head_sha": head_sha,
        "display_title": title,
        "status": status,
        "conclusion": conclusion,
        "html_url": f"https://github.test/runs/{run_id}",
    }


class FakeClient:
    def __init__(
        self,
        *,
        gate_conclusion: str = "success",
        deploy_conclusion: str = "success",
        ambiguous: bool = False,
        timeout_workflow: str | None = None,
        controller_sha: str = FRONTEND_SHA,
    ):
        self.dispatches: list[tuple[str, dict[str, str]]] = []
        self.dispatch_refs: list[tuple[str, str]] = []
        self.gate_conclusion = gate_conclusion
        self.deploy_conclusion = deploy_conclusion
        self.ambiguous = ambiguous
        self.timeout_workflow = timeout_workflow
        self.controller_sha = controller_sha

    def request(self, method: str, path: str) -> dict[str, Any]:
        # Existing dispatch scenarios have no reusable push run.
        assert method == "GET" and not self.dispatches
        if path.startswith("/repos/ajoe734/pantheon/actions/runs/"):
            return {
                "id": int(path.rsplit("/", 1)[1]),
                "path": ".github/workflows/nonprod-deploy.yml",
                "repository": {"full_name": "ajoe734/pantheon"},
                "event": "workflow_dispatch", "head_branch": "dev",
                "name": f"Dev release {BACKEND_SHA} + {FRONTEND_SHA}",
            }
        assert f"/workflows/{GATE_WORKFLOW}/runs?" in path
        return {"workflow_runs": [], "total_count": 0}

    def list_runs(
        self, workflow: str, *, branch: str = "dev", created: str | None = None,
    ) -> list[dict[str, Any]]:
        dispatched = [item for item in self.dispatches if item[0] == workflow]
        if not dispatched:
            return []
        if self.timeout_workflow == workflow:
            return []
        inputs = dispatched[-1][1]
        candidate_id = inputs.get("release_candidate_id", CANDIDATE_ID)
        title = (
            f"Release candidate {candidate_id}"
            if workflow == GATE_WORKFLOW
            else f"Deploy release candidate {candidate_id}"
        )
        head_sha = self.controller_sha
        head_branch = "dev"
        run = _run(
            101 if workflow == GATE_WORKFLOW else 202,
            workflow=workflow,
            title=title,
            status="in_progress",
            conclusion=None,
            head_sha=head_sha,
            head_branch=head_branch,
        )
        if self.ambiguous:
            return [run, {**run, "id": run["id"] + 1}]
        return [run]

    def dispatch(self, workflow: str, inputs: dict[str, str], *, ref: str = "dev") -> None:
        self.dispatches.append((workflow, inputs))
        self.dispatch_refs.append((workflow, ref))

    def failed_job_names(self, run_id: int) -> list[str]:
        assert run_id in {101, 202}
        return ["Gate 1 - npm run test"] if run_id == 101 else ["strict health harness"]

    def get_ref(self, ref: str) -> str:
        assert ref == "heads/dev" or ref in {"dev", "task/candidate"}
        return self.controller_sha

    def get_run(self, run_id: int) -> dict[str, Any]:
        if run_id == 101:
            gate_dispatches = [item for item in self.dispatches if item[0] == GATE_WORKFLOW]
            inputs = gate_dispatches[-1][1] if gate_dispatches else {}
            candidate_id = inputs.get("release_candidate_id", CANDIDATE_ID)
            head_sha = self.controller_sha
            head_branch = "dev"
            return _run(
                101,
                workflow=GATE_WORKFLOW,
                title=f"Release candidate {candidate_id}",
                conclusion=self.gate_conclusion,
                head_sha=head_sha,
                head_branch=head_branch,
            )
        deploy_dispatches = [item for item in self.dispatches if item[0] == DEPLOY_WORKFLOW]
        inputs = deploy_dispatches[-1][1] if deploy_dispatches else {}
        candidate_id = inputs.get("release_candidate_id", CANDIDATE_ID)
        head_sha = self.controller_sha
        head_branch = "dev"
        return _run(
            202,
            workflow=DEPLOY_WORKFLOW,
            title=f"Deploy release candidate {candidate_id}",
            conclusion=self.deploy_conclusion,
            head_sha=head_sha,
            head_branch=head_branch,
        )


PREV_FRONTEND_SHA = "2" * 40
PREV_PAIR_ID = "prev-pair-identity-12345"
SERVED_PAIR_ID = "execute-plans-canonical-pair-67890"


def _default_fetch_fn(url: str) -> dict[str, Any]:
    if "version" in url:
        return {"source_commit_sha": BACKEND_SHA}
    if "deployment.json" in url:
        return {
            "frontendSha": FRONTEND_SHA,
            "bffCommit": BACKEND_SHA,
            "pairId": SERVED_PAIR_ID,
        }
    return {}


def _coordinate(
    client: FakeClient,
    *,
    fetch_fn: Any = None,
    **overrides: Any,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "frontend_sha": FRONTEND_SHA,
        "backend_sha": BACKEND_SHA,
        "bff_base_url": "https://bff.test",
        "fe_base_url": "https://fe.test",
        "release_candidate_id": CANDIDATE_ID,
        "compatibility_manifest_sha256": MANIFEST_SHA,
        "controller_run_id": CONTROLLER_RUN_ID,
        "gate_timeout_seconds": 5,
        "deploy_timeout_seconds": 5,
        "poll_seconds": 0,
        "fetch_fn": fetch_fn or _default_fetch_fn,
        "sleep": lambda _: None,
    }
    kwargs.update(overrides)
    client.controller_sha = kwargs["frontend_sha"]
    return coordinate_release(
        client,  # type: ignore[arg-type]
        **kwargs,
    )


def test_coordinates_exact_gate_then_exact_deploy_on_dev() -> None:
    client = FakeClient()

    evidence = _coordinate(client)

    assert [workflow for workflow, _ in client.dispatches] == [
        GATE_WORKFLOW,
        DEPLOY_WORKFLOW,
    ]
    gate_inputs = client.dispatches[0][1]
    deploy_inputs = client.dispatches[1][1]
    assert gate_inputs == {
        "fe_sha": FRONTEND_SHA,
        "frontend_ref": "dev",
        "bff_sha": BACKEND_SHA,
        "bff_base_url": "https://bff.test",
        "release_candidate_id": CANDIDATE_ID,
        "compatibility_manifest_sha256": MANIFEST_SHA,
        "release_controller_run_id": CONTROLLER_RUN_ID,
        "soft_fail": "false",
    }
    # execute-plans derives its contract ref from bff_sha. Dispatching the
    # retired pantheon_contract_ref input makes GitHub reject the run with 422.
    assert "pantheon_contract_ref" not in gate_inputs
    assert deploy_inputs["gate_run_id"] == "101"
    assert deploy_inputs["candidate_sha"] == FRONTEND_SHA
    assert deploy_inputs["deployment_profile"] == "read-only"
    assert deploy_inputs["emergency_override"] == "false"
    assert evidence["compatibility_status"] == "compatible"
    assert evidence["backend"]["commit"] == BACKEND_SHA
    assert evidence["frontend"]["commit"] == FRONTEND_SHA
    assert evidence["integration_gate"]["run_id"] == "101"
    assert evidence["integration_gate"]["fallback_reason"] == "no dev push gate for frontend SHA"
    assert evidence["frontend_deploy"]["run_id"] == "202"
    assert evidence["outcome"] == "accepted"
    assert evidence["proof_state"] == "READ_ONLY_RESTORED"
    assert evidence["candidate"]["profile"] == "read-only"
    assert evidence["candidate"]["pair_id"] == SERVED_PAIR_ID
    assert evidence["served_verification"]["status"] == "verified"
    assert evidence["served_verification"]["observed_bff_sha"] == BACKEND_SHA
    assert evidence["served_verification"]["observed_fe_sha"] == FRONTEND_SHA
    assert evidence["served_verification"]["observed_pair_id"] == SERVED_PAIR_ID


def test_coordinates_candidate_ref_without_requiring_current_dev_tip() -> None:
    client = FakeClient()

    _coordinate(client, frontend_ref="task/candidate")

    assert client.dispatch_refs == [
        (GATE_WORKFLOW, "dev"),
        (DEPLOY_WORKFLOW, "dev"),
    ]
    assert client.dispatches[0][1]["frontend_ref"] == "task/candidate"
    assert client.dispatches[1][1]["frontend_ref"] == "task/candidate"


class PushClient(FakeClient):
    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.reads: list[str] = []
        self.root = super().request("GET", f"/repos/ajoe734/pantheon/actions/runs/{CONTROLLER_RUN_ID}")
        self.run = {**_run(303, workflow=GATE_WORKFLOW, title="push"), "event": "push", "run_attempt": 1}
        self.jobs = {1: [{"name": "integration-gate", "status": "completed", "conclusion": "success"}]}
        self.artifacts = [{
            "id": 404, "name": f"pantheon-fe-frontend-candidate-{FRONTEND_SHA}-attempt-1",
            "expired": False, "expires_at": "2099-01-01T00:00:00Z", "digest": "sha256:" + "e" * 64,
        }]
        self.fail_read = 0

    def request(self, method: str, path: str) -> dict[str, Any]:
        assert method == "GET" and not self.dispatches
        self.reads.append(path)
        if len(self.reads) == self.fail_read:
            raise ControllerError("private response body")
        if path == f"/repos/ajoe734/pantheon/actions/runs/{CONTROLLER_RUN_ID}":
            return self.root
        base = "/repos/ajoe734/execute-plans/actions"
        route, query = path.split("?")
        params = urllib.parse.parse_qs(query)
        if route == f"{base}/workflows/{GATE_WORKFLOW}/runs":
            assert params == {"event": ["push"], "branch": ["dev"], "head_sha": [FRONTEND_SHA],
                              "per_page": ["100"]}
            older = {**_run(302, workflow=GATE_WORKFLOW, title="older"), "event": "push", "run_attempt": 1}
            return {"total_count": 2, "workflow_runs": [older, self.run]}
        if route.endswith("/jobs"):
            attempt = int(route.split("/")[-2])
            assert route == f"{base}/runs/303/attempts/{attempt}/jobs"
            return {"total_count": len(self.jobs[attempt]), "jobs": self.jobs[attempt]}
        assert route == f"{base}/runs/303/artifacts"
        assert params["name"] == [f"pantheon-fe-frontend-candidate-{FRONTEND_SHA}-attempt-1"]
        return {"total_count": len(self.artifacts), "artifacts": self.artifacts}


@pytest.mark.parametrize("profile", ["read-only", "operator-live"])
def test_push_deploy_rebinds_unchanged_frontend_to_new_backend(profile: str) -> None:
    client = PushClient()

    def fetch(url: str) -> dict[str, Any]:
        data = _default_fetch_fn(url) if client.dispatches else _unchanged_fetch(url)
        return {**data, "profile": profile}

    evidence = _coordinate(client, fetch_fn=fetch, candidate_profile=profile,
                           predecessor_fe_sha=FRONTEND_SHA, predecessor_bff_sha=PREV_BFF_SHA)
    assert len(client.reads) == 4
    assert client.dispatch_refs == [(DEPLOY_WORKFLOW, "dev")]
    assert client.dispatches == [(DEPLOY_WORKFLOW, {
        "candidate_sha": FRONTEND_SHA, "frontend_ref": "dev", "gate_run_id": "303",
        "release_candidate_id": CANDIDATE_ID, "compatibility_manifest_sha256": MANIFEST_SHA,
        "release_controller_run_id": CONTROLLER_RUN_ID, "deployment_profile": profile,
        "proof_window_ack": "false", "emergency_override": "false", "rollback_drill": "false",
        "override_reason": "",
    })]
    assert evidence["integration_gate"] == {
        "source": "push", "fallback_reason": None, "run_id": "303", "conclusion": "success",
        "url": client.run["html_url"], "artifact_name": client.artifacts[0]["name"],
        "artifact_expires_at": client.artifacts[0]["expires_at"],
    }
    assert evidence["pre_dispatch_verification"]["served_manifest"]["bffCommit"] == PREV_BFF_SHA
    served = evidence["served_verification"]["served_manifest"]
    assert (served["frontendSha"], served["bffCommit"], served["pairId"]) == (
        FRONTEND_SHA, BACKEND_SHA, SERVED_PAIR_ID,
    )
    assert evidence["candidate"]["pair_id"] == SERVED_PAIR_ID


def _assert_dispatch(client: PushClient, reason: str, **kwargs: Any) -> None:
    gate = _coordinate(client, **kwargs)["integration_gate"]
    assert gate["source"] == "dispatch" and gate["run_id"] == "101"
    assert reason in gate["fallback_reason"]
    assert "private response" not in gate["fallback_reason"]
    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    assert client.dispatches[1][1]["gate_run_id"] == "101"


@pytest.mark.parametrize("field,value", [
    ("head_sha", PREV_FRONTEND_SHA), ("head_branch", "main"), ("event", "workflow_dispatch"),
    ("path", ".github/workflows/other.yml"), ("repository", {"full_name": "other/repo"}),
    ("head_repository", {"full_name": "other/repo"}), ("status", "in_progress"),
    ("conclusion", "failure"), ("run_attempt", 0),
])
def test_invalid_newest_push_never_reuses_older_green(field: str, value: Any) -> None:
    client = PushClient()
    client.run[field] = value
    _assert_dispatch(client, "invalid push run attempt" if field == "run_attempt" else field)
    assert len(client.reads) == 2


@pytest.mark.parametrize("case,reason", [
    ("missing", "missing"), ("duplicate", "multiple"), ("expired", "expired"),
    ("wrong_attempt", "missing"), ("no_digest", "digest"), ("invalid", "invalid expires_at"),
    ("naive", "invalid expires_at"), ("near", "within deploy timeout"), ("equal", "within deploy timeout"),
])
def test_push_artifact_fallback(case: str, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 15, tzinfo=UTC)

    monkeypatch.setattr("scripts.cross_repo_release_controller.datetime", Clock)
    client = PushClient()
    artifact = client.artifacts[0]
    if case == "missing":
        client.artifacts.clear()
    elif case == "duplicate":
        client.artifacts.append({**artifact, "id": 405})
    else:
        artifact.update({
            "expired": {"expired": True}, "wrong_attempt": {"name": artifact["name"] + "0"},
            "no_digest": {"digest": None}, "invalid": {"expires_at": "broken"},
            "naive": {"expires_at": "2099-01-01T00:00:00"},
            "near": {"expires_at": "2026-12-15T01:29:59Z"},
            "equal": {"expires_at": "2026-12-15T01:30:00Z"},
        }[case])
    _assert_dispatch(client, reason, deploy_timeout_seconds=5400)


def test_push_rerun_uses_last_producer_but_never_skips_a_failed_one() -> None:
    client = PushClient()
    client.run["run_attempt"] = 2
    client.jobs[2] = [{"name": "downstream"}]
    assert _coordinate(client)["integration_gate"]["source"] == "push"
    assert len(client.reads) == 5
    client = PushClient()
    client.run["run_attempt"] = 2
    client.jobs[2] = [{"name": "integration-gate", "status": "completed", "conclusion": "failure"}]
    _assert_dispatch(client, "attempt 2 lacks")


@pytest.mark.parametrize("index,stage", [(1, "controller"), (2, "push runs"),
                                         (3, "attempt 1 jobs"), (4, "push artifact")])
def test_lookup_error_falls_back(index: int, stage: str) -> None:
    client = PushClient()
    client.fail_read = index
    _assert_dispatch(client, f"{stage} lookup failed (ControllerError)")


def test_only_named_dev_release_with_admitted_profile_can_use_push() -> None:
    client = PushClient()
    client.root["name"] = f"Dev compensation drill {BACKEND_SHA} + {FRONTEND_SHA}"
    _assert_dispatch(client, "name mismatch")
    assert len(client.reads) == 1
    for kwargs, reason in [({"environment": "staging"}, "non-dev"),
                           ({"candidate_profile": "write-proof"}, "ineligible")]:
        client = PushClient()
        _assert_dispatch(client, reason, **kwargs)
        assert not client.reads


def test_push_run_cannot_pass_dispatched_run_validation() -> None:
    with pytest.raises(ControllerError, match="does not match exact"):
        validate_run(PushClient().run, ExpectedRun(GATE_WORKFLOW, "push", FRONTEND_SHA))


def test_push_candidate_can_precede_dev_tip_and_still_requires_served_pair() -> None:
    class AdvancedClient(PushClient):
        def get_ref(self, ref: str) -> str:
            self.controller_sha = "3" * 40
            return self.controller_sha

        def is_ancestor(self, base: str, head: str) -> bool:
            return base == FRONTEND_SHA and head == self.controller_sha

    client = AdvancedClient()
    evidence = _coordinate(client)
    assert evidence["integration_gate"]["source"] == "push"
    assert client.dispatches[0][1]["candidate_sha"] == FRONTEND_SHA
    client = AdvancedClient()
    with pytest.raises(ControllerError, match="FE manifest BFF"):
        _unchanged(client)
    assert client.dispatch_refs == [(DEPLOY_WORKFLOW, "dev")]


@pytest.mark.parametrize("key", ["workflow_runs", "jobs", "artifacts"])
def test_partial_lookup_never_proves_a_unique_push_candidate(key: str) -> None:
    class PartialClient(PushClient):
        def request(self, method: str, path: str) -> dict[str, Any]:
            page = super().request(method, path)
            if key in page:
                page["total_count"] += 1
            return page

    _assert_dispatch(PartialClient(), f"incomplete or malformed {key} page")


def test_push_deploy_failure_preserves_tolerance_and_rejection(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    client = PushClient(deploy_conclusion="failure")
    evidence = _unchanged(client, compatibility_manifest_path=path, compatibility_manifest_sha256=digest)
    assert evidence["outcome"] == "deployed_not_accepted"
    assert evidence["acceptance"]["gate_run_id"] == "303"
    assert evidence["acceptance"]["frontend_deploy_run_id"] == "202"
    assert evidence["served_verification"]["observed_pair_id"] == PREV_PAIR_ID
    client = PushClient(deploy_conclusion="failure")
    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(client, fetch_fn=_profile_fetch("read-only", served_fe=PREV_FRONTEND_SHA),
                    predecessor_fe_sha=PREV_FRONTEND_SHA, predecessor_bff_sha=PREV_BFF_SHA,
                    compatibility_manifest_path=path, compatibility_manifest_sha256=digest)
    assert client.dispatch_refs == [(DEPLOY_WORKFLOW, "dev")]


def test_predecessor_to_candidate_switching_and_served_binding() -> None:
    client = FakeClient()
    switched = False

    def dynamic_fetcher(url: str) -> dict[str, Any]:
        nonlocal switched
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            # Check if deploy has been dispatched yet
            if any(w == DEPLOY_WORKFLOW for w, _ in client.dispatches):
                switched = True
                return {
                    "frontendSha": FRONTEND_SHA,
                    "bffCommit": BACKEND_SHA,
                    "pairId": SERVED_PAIR_ID,
                }
            # Pre-dispatch: still on predecessor!
            return {
                "frontendSha": PREV_FRONTEND_SHA,
                "bffCommit": BACKEND_SHA,
                "pairId": PREV_PAIR_ID,
            }
        return {}

    evidence = _coordinate(client, fetch_fn=dynamic_fetcher)
    assert switched is True
    assert evidence["candidate"]["pair_id"] == SERVED_PAIR_ID
    assert evidence["candidate"]["execute_plans_sha"] == FRONTEND_SHA
    assert evidence["served_verification"]["observed_fe_sha"] == FRONTEND_SHA
    assert evidence["served_verification"]["observed_pair_id"] == SERVED_PAIR_ID
    assert evidence["outcome"] == "accepted"


def test_gate_failure_stops_before_frontend_deploy(tmp_path: Path) -> None:
    client = FakeClient(gate_conclusion="failure")
    candidate_out = tmp_path / "candidate.json"

    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(client, candidate_out=candidate_out)

    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW]
    # Check that candidate_out was restored to read-only even on failure
    import json
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_ambiguous_dispatch_fails_closed() -> None:
    client = FakeClient(ambiguous=True)

    with pytest.raises(ControllerError, match="multiple candidate runs"):
        _coordinate(client)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("frontend_sha", "main", "frontend SHA"),
        ("frontend_ref", "../candidate", "frontend ref"),
        ("backend_sha", "f" * 39, "backend SHA"),
        ("release_candidate_id", "0" * 63, "release candidate ID"),
        ("compatibility_manifest_sha256", "x" * 64, "compatibility manifest"),
        ("controller_run_id", "0", "controller run ID"),
        ("bff_base_url", "http://bff.test", "must use HTTPS"),
    ],
)
def test_invalid_or_branch_like_identity_is_rejected(
    field: str, value: str, message: str
) -> None:
    client = FakeClient()
    kwargs: dict[str, Any] = {field: value}

    with pytest.raises(ControllerError, match=message):
        _coordinate(client, **kwargs)

    assert client.dispatches == []


def test_canonical_pair_id_handling_in_create_candidate_record() -> None:
    # String pair ID (slug, digest, etc.) accepted
    record = create_candidate_record(
        pantheon_sha=BACKEND_SHA,
        execute_plans_sha=FRONTEND_SHA,
        pair_id="l12-mfc-r4-hosted-closeout-20260814-exact-pair",
    )
    assert record["pair_id"] == "l12-mfc-r4-hosted-closeout-20260814-exact-pair"

    # None pair ID accepted (to be bound post-switch)
    record_none = create_candidate_record(
        pantheon_sha=BACKEND_SHA,
        execute_plans_sha=FRONTEND_SHA,
    )
    assert record_none["pair_id"] is None

    # Derive from manifest helper
    manifest = {"pairId": "execute-plans-pair-xyz"}
    assert derive_pair_id(manifest=manifest) == "execute-plans-pair-xyz"
    assert derive_pair_id() is None

    # Invalid pair ID (e.g. invalid chars or empty) rejected
    with pytest.raises(ControllerError, match="must be a valid pair identifier"):
        create_candidate_record(
            pantheon_sha=BACKEND_SHA,
            execute_plans_sha=FRONTEND_SHA,
            pair_id="",
        )


def test_stale_override_rejection_in_coordinate_release_execution_path() -> None:
    client = FakeClient()

    # Invalid pair_id in coordinate_release fails closed before any dispatch
    with pytest.raises(ControllerError, match="must be a valid pair identifier"):
        _coordinate(client, pair_id="invalid pair with spaces!")
    assert client.dispatches == []


def test_pre_dispatch_bff_mismatch_fails_closed_and_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient()
    candidate_out = tmp_path / "candidate_bff_mismatch.json"

    def fake_bff_mismatch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": "9" * 40}
        return {}

    with pytest.raises(ControllerError, match="served identity mismatch fails closed: BFF served"):
        _coordinate(
            client,
            fetch_fn=fake_bff_mismatch,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
        )
    assert client.dispatches == []
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_post_switch_fe_mismatch_fails_closed_and_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient()
    candidate_out = tmp_path / "candidate_fe_mismatch.json"

    # FE never switches to candidate (still on predecessor after deploy)
    def fake_fe_mismatch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "frontendSha": PREV_FRONTEND_SHA,
                "bffCommit": BACKEND_SHA,
                "pairId": PREV_PAIR_ID,
            }
        return {}

    with pytest.raises(ControllerError, match="served identity mismatch fails closed: FE served"):
        _coordinate(
            client,
            fetch_fn=fake_fe_mismatch,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
        )
    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_post_switch_pair_mismatch_fails_closed_and_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient()
    candidate_out = tmp_path / "candidate_pair_mismatch.json"

    def fake_pair_mismatch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "frontendSha": FRONTEND_SHA,
                "bffCommit": BACKEND_SHA,
                "pairId": "conflicting-pair-identity",
            }
        return {}

    with pytest.raises(ControllerError, match="served identity mismatch fails closed: served pair ID"):
        _coordinate(
            client,
            pair_id="expected-pair-identity",
            fetch_fn=fake_pair_mismatch,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
        )
    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_post_switch_missing_pair_fails_closed_and_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient()
    candidate_out = tmp_path / "candidate_missing_pair.json"

    def fake_missing_pair(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "frontendSha": FRONTEND_SHA,
                "bffCommit": BACKEND_SHA,
                # Missing pairId and pair_id
            }
        return {}

    with pytest.raises(ControllerError, match="served deployment manifest lacks pair ID"):
        _coordinate(
            client,
            fetch_fn=fake_missing_pair,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
        )
    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_post_switch_missing_fe_sha_fails_closed_and_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient()
    candidate_out = tmp_path / "candidate_missing_fe.json"

    def fake_missing_fe(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "pairId": SERVED_PAIR_ID,
                # Missing frontendSha
            }
        return {}

    with pytest.raises(ControllerError, match="served frontend commit SHA must be one exact lowercase 40-character SHA"):
        _coordinate(
            client,
            fetch_fn=fake_missing_fe,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
        )
    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_served_verification_transport_exception_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient()
    candidate_out = tmp_path / "candidate_transport_error.json"

    def fake_transport_error(url: str) -> dict[str, Any]:
        raise RuntimeError("connection refused")

    with pytest.raises(ControllerError, match="served identity verification failed reaching BFF"):
        _coordinate(
            client,
            fetch_fn=fake_transport_error,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
        )
    assert client.dispatches == []
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_deploy_failure_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient(deploy_conclusion="failure")
    candidate_out = tmp_path / "candidate_deploy_fail.json"

    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(client, candidate_out=candidate_out, candidate_profile="write-proof")

    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_gate_timeout_restores_read_only(tmp_path: Path) -> None:
    client = FakeClient(timeout_workflow=GATE_WORKFLOW)
    candidate_out = tmp_path / "candidate_timeout.json"

    with pytest.raises(ControllerError, match="timed out discovering"):
        _coordinate(
            client,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
            gate_timeout_seconds=1,
        )

    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_cancellation_and_expiry_restoration(tmp_path: Path) -> None:
    client = FakeClient(timeout_workflow=GATE_WORKFLOW)
    candidate_out = tmp_path / "candidate_cancel.json"

    def predecessor_fetcher(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "frontendSha": PREV_FRONTEND_SHA,
                "bffCommit": BACKEND_SHA,
                "pairId": PREV_PAIR_ID,
            }
        return {}

    with pytest.raises(ControllerError, match="timed out discovering"):
        _coordinate(
            client,
            candidate_out=candidate_out,
            candidate_profile="write-proof",
            fetch_fn=predecessor_fetcher,
            gate_timeout_seconds=1,
        )

    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"
    assert "restored_at" in data


def test_adversarial_monkeypatch_served_verification_raises() -> None:
    client = FakeClient()

    def raise_probe(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("adversarial probe served verification failed")

    with pytest.raises(RuntimeError, match="adversarial probe served verification failed"):
        _coordinate(client, fetch_fn=raise_probe)
    assert client.dispatches == []


def test_adversarial_monkeypatch_restoration_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient()

    def raise_probe(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("adversarial probe restoration failed")

    monkeypatch.setattr(
        "scripts.cross_repo_release_controller.restore_read_only_profile",
        raise_probe,
    )

    with pytest.raises(RuntimeError, match="adversarial probe restoration failed"):
        _coordinate(client)


def test_read_only_restoration_on_all_terminal_outcomes(tmp_path: Path) -> None:
    # 1. Success outcome
    client_success = FakeClient()
    candidate_out_success = tmp_path / "candidate_success.json"
    evidence = _coordinate(client_success, candidate_out=candidate_out_success)
    assert evidence["candidate"]["profile"] == "read-only"
    assert "restored_at" in evidence["candidate"]
    data_success = json.loads(candidate_out_success.read_text(encoding="utf-8"))
    assert data_success["profile"] == "read-only"

    # 2. Failure outcome (gate failure)
    client_failure = FakeClient(gate_conclusion="failure")
    candidate_out_failure = tmp_path / "candidate_failure.json"
    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(client_failure, candidate_out=candidate_out_failure)
    data_failure = json.loads(candidate_out_failure.read_text(encoding="utf-8"))
    assert data_failure["profile"] == "read-only"
    assert "restored_at" in data_failure


def test_nonprod_workflow_seals_exact_dev_pair_before_any_switch() -> None:
    header = NONPROD_WORKFLOW[: NONPROD_WORKFLOW.index("permissions:")]
    deploy_job = NONPROD_WORKFLOW[
        NONPROD_WORKFLOW.index("  deploy-dev:") :
        NONPROD_WORKFLOW.index("  coordinate-dev-release:")
    ]

    assert '- "publish/v*"' not in header
    assert "frontend_sha:" in header
    assert (
        "github.event_name == 'workflow_dispatch' && inputs.environment == 'dev'"
        in deploy_job
    )
    assert 'GITHUB_REF}" != "refs/heads/dev"' in deploy_job
    assert "git merge-base --is-ancestor" in deploy_job
    assert "completed:success" in deploy_job
    assert "frontend_ref:" in deploy_job
    assert "refs/heads/${FRONTEND_REF}:refs/remotes/origin/${FRONTEND_REF}" in deploy_job
    assert "requested" in deploy_job and "ref_tip" in deploy_job
    generate = deploy_job.index(
        "Generate immutable exact-pair admission before any dev switch"
    )
    seal = deploy_job.index(
        "Seal exact-pair admission artifact before any dev switch"
    )
    switch = deploy_job.index("Deploy dev VM stack under lease")
    assert generate < seal < switch
    assert "agora_compat_manifest.py write" in deploy_job
    assert "--frontend-runtime-commit" in deploy_job
    assert "compatibility_status" not in deploy_job[generate:seal] or (
        "--compatibility-status accepted" in deploy_job[generate:seal]
    )
    assert "release_candidate_id" in deploy_job
    assert "compatibility_manifest_sha256" in deploy_job


def test_rejected_frontend_transaction_restores_and_proves_exact_pair() -> None:
    controller_job = NONPROD_WORKFLOW[
        NONPROD_WORKFLOW.index("  coordinate-dev-release:") :
    ]

    assert "needs:\n      - deploy-dev" in controller_job
    assert "cross_repo_release_controller.py" in controller_job
    assert "CROSS_REPO_RELEASE_TOKEN" in controller_job
    assert "continue-on-error: true" in controller_job
    assert "compensate_cross_repo_release.sh" in controller_job
    assert "steps.frontend_release.outcome != 'success'" in controller_job
    assert "previous_backend_sha" in controller_job
    assert "previous_frontend_sha" in controller_job
    assert "release-compensation.json" in controller_job
    assert "exit 75" in controller_job
    rollback_transport = controller_job[
        controller_job.index("- name: Prepare pinned direct SSH transport for rollback") :
        controller_job.index("- name: Compensate rejected release to exact hosted baseline")
    ]
    assert "steps.frontend_release.outcome != 'success'" in rollback_transport
    assert "DEV_DEPLOY_SSH_PRIVATE_KEY" in rollback_transport
    assert "DEV_DEPLOY_SSH_KNOWN_HOSTS" in rollback_transport
    assert 'transport="${GITHUB_WORKSPACE}/.target/scripts/dev_vm_ssh.sh"' in rollback_transport
    assert '"${transport}" prepare "${credentials_dir}"' in rollback_transport
    assert "! -L \"${key_file}\"" in rollback_transport
    assert "! -L \"${known_hosts_file}\"" in rollback_transport

    assert "--component bff" in COMPENSATION_SCRIPT
    assert "PANTHEON_ROLLBACK_BACKEND_SHA" in COMPENSATION_SCRIPT
    assert "PANTHEON_ROLLBACK_FRONTEND_SHA" in COMPENSATION_SCRIPT
    # The deploy script's post-up rollback must retain the exact baseline
    # requested by this compensation attempt. Without this env handoff, a
    # failed baseline readiness check falls back to the rejected candidate.
    assert (
        'PANTHEON_DEV_ROLLBACK_BACKEND_SHA="${PANTHEON_ROLLBACK_BACKEND_SHA}" \\\nPANTHEON_ENVIRONMENT_LEASE_TOKEN="${lease_token}"'
        in COMPENSATION_SCRIPT
    )
    # Source-SHA equality is not evidence that the three retained image IDs and
    # the exact frontend bytes survived a rejected candidate.  The v2 helper
    # consumes the immutable same-run Actions artifacts, performs either an
    # explicit image restore or a fully typed baseline verification, and emits
    # a bounded readback before the compensation outcome can be written.
    assert "dev_artifact_compensation_evidence.py" in COMPENSATION_SCRIPT
    assert "--provenance actions-download" in COMPENSATION_SCRIPT
    assert '"--artifact-${PANTHEON_DEV_ARTIFACT_OPERATION}"' in COMPENSATION_SCRIPT
    assert "--artifact-readback-out" in COMPENSATION_SCRIPT
    assert "pantheon.cross-repo-release-compensation.v2" in COMPENSATION_EVIDENCE
    assert "PANTHEON_ARTIFACT_READBACK_V1" not in COMPENSATION_SCRIPT
    assert "current_bff=" not in COMPENSATION_SCRIPT
    assert '"outcome": "compensated"' in COMPENSATION_EVIDENCE
    assert "docker-compose.yml" not in COMPENSATION_SCRIPT


def test_compensation_step_provides_every_var_the_script_requires() -> None:
    # OPS-COMPENSATE-RELEASE-GCP-PROJECT-ID-20260818: the compensation script
    # dies closed if any of its `required()` env vars is unset (see `for name
    # in ... do required "${name}"; done` below), but nothing previously
    # checked that the *calling* workflow step actually supplied all of them.
    # GCP_DEPLOY_PROJECT_ID silently fell out of the step's env block --
    # observed live as `compensate_cross_repo_release.sh` exiting 75 the one
    # time a real release rejection needed to trigger a rollback, well after
    # the step itself had long since been reviewed and merged. This asserts
    # the two never drift apart again, rather than re-diagnosing the same gap
    # by hand the next time it reopens.
    required_block = COMPENSATION_SCRIPT[
        COMPENSATION_SCRIPT.index("for name in \\") :
        COMPENSATION_SCRIPT.index("done\n", COMPENSATION_SCRIPT.index("for name in \\"))
    ]
    required_vars = re.findall(r"^\s*([A-Z][A-Z0-9_]*)\s*\\?\s*$", required_block, re.MULTILINE)
    assert "GCP_DEPLOY_PROJECT_ID" in required_vars
    for lease_var in (
        "PANTHEON_LEASE_CONTROLLER_SHA",
        "PANTHEON_LEASE_CLI_SHA256",
        "PANTHEON_LEASE_WRAPPER_SHA256",
    ):
        assert lease_var in required_vars

    # These are populated by the Actions runner itself for every step; a
    # workflow author never declares them explicitly.
    always_available = {
        "RUNNER_TEMP",
        "GITHUB_REPOSITORY",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_SERVER_URL",
    }

    # Slice the whole containing job, not just the compensation step's own
    # `env:` block: a step inherits its job's job-level env (e.g. DEV_BFF_URL
    # is only declared once, at job level, for every step in this job to
    # share) -- checking the step alone would falsely flag those as missing.
    job = NONPROD_WORKFLOW[
        NONPROD_WORKFLOW.index("  coordinate-dev-release:") :
    ]
    missing = [name for name in required_vars if name not in always_available and f"{name}:" not in job]
    assert missing == []


def test_candidate_derives_exact_current_fe_bff_pair_and_pair_id() -> None:
    candidate = create_candidate_record(
        pantheon_sha=BACKEND_SHA,
        execute_plans_sha=FRONTEND_SHA,
        pair_id="l12-mfc-r4-hosted-closeout-20260814-exact-pair",
        profile="write-proof",
        source_mode="reconcile-only",
    )
    assert candidate["pantheon_sha"] == BACKEND_SHA
    assert candidate["execute_plans_sha"] == FRONTEND_SHA
    assert candidate["pair_id"] == "l12-mfc-r4-hosted-closeout-20260814-exact-pair"
    assert candidate["profile"] == "write-proof"
    assert candidate["source_mode"] == "reconcile-only"
    assert "expires_at" in candidate
    assert len(candidate["candidate_id"]) == 64


def test_stale_task_pair_or_child_inputs_cannot_override_candidate() -> None:
    canonical_pair = "canonical-pair-identity-12345"
    candidate = create_candidate_record(
        pantheon_sha=BACKEND_SHA,
        execute_plans_sha=FRONTEND_SHA,
        candidate_id=CANDIDATE_ID,
        pair_id=canonical_pair,
    )

    # Valid matching inputs pass
    validate_candidate_override(
        candidate,
        {
            "frontend_sha": FRONTEND_SHA,
            "backend_sha": BACKEND_SHA,
            "candidate_id": CANDIDATE_ID,
            "pair_id": canonical_pair,
        },
    )

    # Stale / mismatched frontend SHA fails closed
    with pytest.raises(ControllerError, match="stale task pair or child inputs cannot override parent candidate"):
        validate_candidate_override(candidate, {"frontend_sha": "2" * 40})

    # Stale / mismatched backend SHA fails closed
    with pytest.raises(ControllerError, match="stale task pair or child inputs cannot override parent candidate"):
        validate_candidate_override(candidate, {"backend_sha": "b" * 40})

    # Stale / mismatched pair ID fails closed
    with pytest.raises(ControllerError, match="stale task pair or child inputs cannot override parent candidate"):
        validate_candidate_override(candidate, {"pair_id": "mismatched-pair-identity"})

    # Stale / mismatched candidate ID fails closed
    with pytest.raises(ControllerError, match="stale task pair or child inputs cannot override parent candidate"):
        validate_candidate_override(candidate, {"candidate_id": "1" * 64})


def test_no_operator_prompt_or_proof_window_ack_required() -> None:
    client = FakeClient()
    evidence = _coordinate(client)

    # Coordination proceeds automatically without operator prompt or proof_window_ack gate
    assert evidence["outcome"] == "accepted"
    assert "candidate" in evidence
    assert evidence["candidate"]["profile"] == "read-only"
    assert evidence["candidate"]["source_mode"] == "reconcile-only"


def test_served_mismatch_fails_closed() -> None:
    canonical_pair = "canonical-pair-identity-12345"
    candidate = create_candidate_record(
        pantheon_sha=BACKEND_SHA,
        execute_plans_sha=FRONTEND_SHA,
        candidate_id=CANDIDATE_ID,
        pair_id=canonical_pair,
    )

    def fake_matching_fetcher(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "frontendSha": FRONTEND_SHA,
                "pairId": canonical_pair,
            }
        return {}

    result = verify_served_identity(
        bff_base_url="https://bff.test",
        fe_base_url="https://fe.test",
        expected_candidate=candidate,
        fetch_fn=fake_matching_fetcher,
    )
    assert result["status"] == "verified"
    assert result["observed_bff_sha"] == BACKEND_SHA
    assert result["observed_fe_sha"] == FRONTEND_SHA
    assert result["observed_pair_id"] == canonical_pair

    # BFF mismatch fails closed
    def fake_bff_mismatch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": "9" * 40}
        return {}

    with pytest.raises(ControllerError, match="served identity mismatch fails closed"):
        verify_served_identity(
            bff_base_url="https://bff.test",
            expected_candidate=candidate,
            fetch_fn=fake_bff_mismatch,
        )

    # FE mismatch fails closed
    def fake_fe_mismatch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {"frontendSha": "9" * 40, "pairId": canonical_pair}
        return {}

    with pytest.raises(ControllerError, match="served identity mismatch fails closed"):
        verify_served_identity(
            bff_base_url="https://bff.test",
            fe_base_url="https://fe.test",
            expected_candidate=candidate,
            fetch_fn=fake_fe_mismatch,
        )


def test_read_only_restored_on_success_failure_cancellation_expiry() -> None:
    canonical_pair = "canonical-pair-identity-12345"
    candidate = create_candidate_record(
        pantheon_sha=BACKEND_SHA,
        execute_plans_sha=FRONTEND_SHA,
        candidate_id=CANDIDATE_ID,
        pair_id=canonical_pair,
        profile="write-proof",
    )
    assert candidate["profile"] == "write-proof"

    restored = restore_read_only_profile(candidate)
    assert restored["profile"] == "read-only"
    assert restored["candidate_id"] == candidate["candidate_id"]
    assert restored["pair_id"] == candidate["pair_id"]
    assert "restored_at" in restored

    # Idempotent call returns same profile
    restored_again = restore_read_only_profile(restored)
    assert restored_again["profile"] == "read-only"

    # With served manifest verification
    served_manifest = {
        "frontendSha": FRONTEND_SHA,
        "bffCommit": BACKEND_SHA,
        "pairId": canonical_pair,
    }
    restored_verified = restore_read_only_profile(candidate, served_manifest=served_manifest)
    assert restored_verified["profile"] == "read-only"

    # Mismatched FE SHA raises error
    bad_fe_manifest = {
        "frontendSha": "9" * 40,
        "bffCommit": BACKEND_SHA,
    }
    with pytest.raises(ControllerError, match="read-only restoration verification mismatch: served FE="):
        restore_read_only_profile(candidate, served_manifest=bad_fe_manifest)

    # Mismatched BFF SHA raises error
    bad_bff_manifest = {
        "frontendSha": FRONTEND_SHA,
        "bffCommit": "9" * 40,
    }
    with pytest.raises(ControllerError, match="read-only restoration verification mismatch: served BFF="):
        restore_read_only_profile(candidate, served_manifest=bad_bff_manifest)

    # Mismatched pair ID raises error
    bad_pair_manifest = {
        "frontendSha": FRONTEND_SHA,
        "bffCommit": BACKEND_SHA,
        "pairId": "conflicting-pair-identity",
    }
    with pytest.raises(ControllerError, match="read-only restoration verification mismatch: served pair ID"):
        restore_read_only_profile(candidate, served_manifest=bad_pair_manifest)


def test_source_stays_reconcile_only_and_prohibits_live_capital() -> None:
    with pytest.raises(ControllerError, match="source_mode must be 'reconcile-only'"):
        create_candidate_record(
            pantheon_sha=BACKEND_SHA,
            execute_plans_sha=FRONTEND_SHA,
            source_mode="external-pull",
        )

    with pytest.raises(ControllerError, match="invalid profile"):
        create_candidate_record(
            pantheon_sha=BACKEND_SHA,
            execute_plans_sha=FRONTEND_SHA,
            profile="live-capital",
        )


def test_proof_state_machine_transitions() -> None:
    sm = ProofStateMachine("CREATED")
    assert sm.state == "CREATED"
    assert sm.transition("IDENTITY_VERIFIED") == "IDENTITY_VERIFIED"
    assert sm.transition("WRITE_PROOF_ACTIVE") == "WRITE_PROOF_ACTIVE"
    assert sm.transition("JOURNEYS_RUNNING") == "JOURNEYS_RUNNING"
    assert sm.transition("PROOF_CAPTURED") == "PROOF_CAPTURED"
    assert sm.transition("READ_ONLY_RESTORED") == "READ_ONLY_RESTORED"
    assert sm.transition("COMPLETE") == "COMPLETE"

    # Idempotent same-state transition
    assert sm.transition("COMPLETE") == "COMPLETE"

    # Error recovery transition directly to READ_ONLY_RESTORED from any state
    sm2 = ProofStateMachine("WRITE_PROOF_ACTIVE")
    assert sm2.transition("READ_ONLY_RESTORED") == "READ_ONLY_RESTORED"

    # Invalid state transition raises error
    sm3 = ProofStateMachine("CREATED")
    with pytest.raises(ControllerError, match="invalid state transition"):
        sm3.transition("COMPLETE")


def test_nonprod_workflow_outputs_candidate_auto_binding_contract() -> None:
    deploy_dev = NONPROD_WORKFLOW[
        NONPROD_WORKFLOW.index("  deploy-dev:") :
        NONPROD_WORKFLOW.index("  coordinate-dev-release:")
    ]
    coordinate_job = NONPROD_WORKFLOW[
        NONPROD_WORKFLOW.index("  coordinate-dev-release:") :
    ]

    # SHA-only synthesis and pair_id output are removed from deploy-dev
    assert "pair_id: ${{ steps.release_admission.outputs.pair_id }}" not in deploy_dev
    assert "pair_id = hashlib.sha256(" not in deploy_dev

    # coordinate-dev-release outputs pair_id bound from the controller and does not pass --pair-id
    assert "outputs:" in coordinate_job
    assert "candidate_id:" in coordinate_job
    assert "pair_id: ${{ steps.frontend_release.outputs.pair_id }}" in coordinate_job
    assert "profile:" in coordinate_job
    assert "source_mode:" in coordinate_job
    assert "expires_at:" in coordinate_job
    # The release-controller invocation must not auto-bind a caller-supplied pair id.
    # The post-switch readonly QA caller legitimately passes the controller-bound
    # pair id (steps.frontend_release.outputs.pair_id) to run_dev_paired_readonly_qa.py.
    controller_start = coordinate_job.index("cross_repo_release_controller.py")
    controller_end = coordinate_job.find("\n      - name:", controller_start)
    controller_step = coordinate_job[
        controller_start : controller_end if controller_end != -1 else len(coordinate_job)
    ]
    assert "--pair-id" not in controller_step
    assert "PAIR_ID:" not in controller_step
    assert "--candidate-out" in coordinate_job
    assert '--fe-base-url "${DEV_FE_URL}"' in coordinate_job


REAL_BACKEND_SHA = "97945de7c5193baa9832f6c02674714d889577b9"
REAL_FRONTEND_SHA = "693d8612218e5ec6620c80ab7a16d3429e842f6c"
REAL_CANONICAL_PAIR_ID = "98c7d8026ef9c396b211b9f34c716be15c0d22c2e55bca4fc0755a9405d38529"
STALE_SYNTHESIZED_PAIR_ID = "0bbfd257a672dbeff45b693a65326915dd8bf92ef92c41e2b2826485fecbb408"


def test_execution_path_real_execute_plans_pair_contract_auto_binding_success(tmp_path: Path) -> None:
    """Execution-path contract test using real execute-plans pair contract and workflow path."""
    client = FakeClient()
    candidate_out = tmp_path / "candidate_real_path.json"

    def real_fetch_fn(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": REAL_BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "schemaVersion": 1,
                "app": "execute-plans",
                "repository": "ajoe734/execute-plans",
                "sourceBranch": "dev",
                "commit": REAL_FRONTEND_SHA,
                "frontendSha": REAL_FRONTEND_SHA,
                "bffCommit": REAL_BACKEND_SHA,
                "deploymentState": "accepted",
                "pairId": REAL_CANONICAL_PAIR_ID,
            }
        return {}

    evidence = _coordinate(
        client,
        frontend_sha=REAL_FRONTEND_SHA,
        backend_sha=REAL_BACKEND_SHA,
        fetch_fn=real_fetch_fn,
        candidate_out=candidate_out,
        pair_id=None,  # Workflow input path: no synthetic or stale pair passed
    )

    assert evidence["outcome"] == "accepted"
    assert evidence["candidate"]["pair_id"] == REAL_CANONICAL_PAIR_ID
    assert evidence["candidate"]["pantheon_sha"] == REAL_BACKEND_SHA
    assert evidence["candidate"]["execute_plans_sha"] == REAL_FRONTEND_SHA
    assert evidence["candidate"]["profile"] == "read-only"
    assert evidence["candidate"]["source_mode"] == "reconcile-only"
    assert evidence["served_verification"]["observed_pair_id"] == REAL_CANONICAL_PAIR_ID
    assert evidence["proof_state"] == "READ_ONLY_RESTORED"

    # Confirm candidate_out file reflects the auto-bound canonical pair
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["pair_id"] == REAL_CANONICAL_PAIR_ID
    assert data["profile"] == "read-only"


def test_execution_path_stale_synthesized_pair_override_rejected(tmp_path: Path) -> None:
    """Test that well-formed stale supplied pair inputs (like the SHA-only synthesis) are rejected."""
    client = FakeClient()
    candidate_out = tmp_path / "candidate_stale_rejected.json"

    def real_fetch_fn(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": REAL_BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "schemaVersion": 1,
                "app": "execute-plans",
                "repository": "ajoe734/execute-plans",
                "sourceBranch": "dev",
                "commit": REAL_FRONTEND_SHA,
                "frontendSha": REAL_FRONTEND_SHA,
                "bffCommit": REAL_BACKEND_SHA,
                "deploymentState": "accepted",
                "pairId": REAL_CANONICAL_PAIR_ID,
            }
        return {}

    # Calling with the stale synthesized pair formula fails closed
    with pytest.raises(
        ControllerError,
        match=f"served identity mismatch fails closed: served pair ID {REAL_CANONICAL_PAIR_ID} != candidate {STALE_SYNTHESIZED_PAIR_ID}",
    ):
        _coordinate(
            client,
            frontend_sha=REAL_FRONTEND_SHA,
            backend_sha=REAL_BACKEND_SHA,
            fetch_fn=real_fetch_fn,
            candidate_out=candidate_out,
            pair_id=STALE_SYNTHESIZED_PAIR_ID,
            candidate_profile="write-proof",
        )

    # Read-only profile restored on failure
    data = json.loads(candidate_out.read_text(encoding="utf-8"))
    assert data["profile"] == "read-only"


def test_derive_pair_id_from_execute_plans_pair_artifact() -> None:
    """derive_pair_id extracts pairId from real execute-plans pair artifact and returns None if no manifest."""
    manifest = {
        "schemaVersion": 1,
        "app": "execute-plans",
        "pairId": REAL_CANONICAL_PAIR_ID,
        "releaseAdmission": {
            "backend": {"commitSha": REAL_BACKEND_SHA},
            "frontend": {"commitSha": REAL_FRONTEND_SHA},
        },
    }
    assert derive_pair_id(manifest=manifest) == REAL_CANONICAL_PAIR_ID
    # Without manifest, does NOT synthesize SHA256 of only SHAs
    assert derive_pair_id(REAL_BACKEND_SHA, REAL_FRONTEND_SHA) is None


def test_execution_path_cli_main_workflow_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI main execution path matching nonprod-deploy.yml arguments (without --pair-id)."""
    evidence_out = tmp_path / "controller-evidence.json"
    candidate_out = tmp_path / "release-candidate.json"
    github_output = tmp_path / "github_output.txt"

    monkeypatch.setenv("CROSS_REPO_RELEASE_TOKEN", "fake-token")
    monkeypatch.setenv("GITHUB_OUTPUT", str(github_output))

    def fake_fetch(url: str, timeout_seconds: int = 30) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": REAL_BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "schemaVersion": 1,
                "app": "execute-plans",
                "frontendSha": REAL_FRONTEND_SHA,
                "bffCommit": REAL_BACKEND_SHA,
                "pairId": REAL_CANONICAL_PAIR_ID,
            }
        return {}

    monkeypatch.setattr("scripts.cross_repo_release_controller.fetch_url_json", fake_fetch)

    fake_client = FakeClient(controller_sha=REAL_FRONTEND_SHA)
    monkeypatch.setattr(
        "scripts.cross_repo_release_controller.GitHubClient",
        lambda **kwargs: fake_client,
    )

    from scripts.cross_repo_release_controller import main

    exit_code = main([
        "--frontend-sha", REAL_FRONTEND_SHA,
        "--backend-sha", REAL_BACKEND_SHA,
        "--bff-base-url", "https://api.dev.mvl-cap.tw",
        "--fe-base-url", "https://app.dev.mvl-cap.tw",
        "--release-candidate-id", CANDIDATE_ID,
        "--compatibility-manifest-sha256", MANIFEST_SHA,
        "--controller-run-id", "99999",
        "--evidence-out", str(evidence_out),
        "--candidate-out", str(candidate_out),
        "--poll-seconds", "0.01",
    ])

    assert exit_code == 0
    evidence = json.loads(evidence_out.read_text(encoding="utf-8"))
    assert evidence["outcome"] == "accepted"
    assert evidence["candidate"]["pair_id"] == REAL_CANONICAL_PAIR_ID

    # Verify $GITHUB_OUTPUT was written with pair_id
    output_text = github_output.read_text(encoding="utf-8")
    assert f"pair_id={REAL_CANONICAL_PAIR_ID}" in output_text
    assert f"pantheon_sha={REAL_BACKEND_SHA}" in output_text
    assert f"execute_plans_sha={REAL_FRONTEND_SHA}" in output_text
    assert "profile=read-only" in output_text


def test_execution_path_cli_main_stale_pair_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI main execution path with stale supplied --pair-id fails closed with exit code 1."""
    evidence_out = tmp_path / "controller-evidence-rejected.json"
    candidate_out = tmp_path / "release-candidate-rejected.json"

    monkeypatch.setenv("CROSS_REPO_RELEASE_TOKEN", "fake-token")

    def fake_fetch(url: str, timeout_seconds: int = 30) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": REAL_BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "schemaVersion": 1,
                "app": "execute-plans",
                "frontendSha": REAL_FRONTEND_SHA,
                "bffCommit": REAL_BACKEND_SHA,
                "pairId": REAL_CANONICAL_PAIR_ID,
            }
        return {}

    monkeypatch.setattr("scripts.cross_repo_release_controller.fetch_url_json", fake_fetch)

    fake_client = FakeClient(controller_sha=REAL_FRONTEND_SHA)
    monkeypatch.setattr(
        "scripts.cross_repo_release_controller.GitHubClient",
        lambda **kwargs: fake_client,
    )

    from scripts.cross_repo_release_controller import main

    exit_code = main([
        "--frontend-sha", REAL_FRONTEND_SHA,
        "--backend-sha", REAL_BACKEND_SHA,
        "--bff-base-url", "https://api.dev.mvl-cap.tw",
        "--fe-base-url", "https://app.dev.mvl-cap.tw",
        "--release-candidate-id", CANDIDATE_ID,
        "--compatibility-manifest-sha256", MANIFEST_SHA,
        "--controller-run-id", "99999",
        "--pair-id", STALE_SYNTHESIZED_PAIR_ID,
        "--evidence-out", str(evidence_out),
        "--candidate-out", str(candidate_out),
        "--poll-seconds", "0.01",
    ])

    assert exit_code == 1


def test_coordinate_release_with_predecessor_fe_sha_exact_readback() -> None:
    pred_fe = "1" * 40
    pred_bff = "2" * 40

    call_count = {"fe": 0}

    def tracking_fetch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            call_count["fe"] += 1
            if call_count["fe"] == 1:
                # Pre-dispatch check: served FE is predecessor
                return {
                    "frontendSha": pred_fe,
                    "bffCommit": pred_bff,
                    "pairId": SERVED_PAIR_ID,
                    "profile": "read-only",
                }
            # Post-switch check: served FE is candidate
            return {
                "frontendSha": FRONTEND_SHA,
                "bffCommit": BACKEND_SHA,
                "pairId": SERVED_PAIR_ID,
                "profile": "read-only",
            }
        return {}

    client = FakeClient()
    evidence = _coordinate(
        client,
        predecessor_fe_sha=pred_fe,
        predecessor_bff_sha=pred_bff,
        fetch_fn=tracking_fetch,
    )
    assert evidence["outcome"] == "accepted"
    assert call_count["fe"] >= 2


def test_coordinate_release_with_predecessor_fe_sha_mismatch_fails_closed() -> None:
    from scripts.cross_repo_release_controller import ControllerError

    pred_fe = "1" * 40
    pred_bff = "2" * 40

    def mismatch_fetch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        if "deployment.json" in url:
            return {
                "frontendSha": "9" * 40,
                "bffCommit": pred_bff,
                "pairId": SERVED_PAIR_ID,
                "profile": "read-only",
            }
        return {}

    client = FakeClient()
    with pytest.raises(ControllerError, match="served identity mismatch fails closed: FE served"):
        _coordinate(
            client,
            predecessor_fe_sha=pred_fe,
            predecessor_bff_sha=pred_bff,
            fetch_fn=mismatch_fetch,
        )
    assert client.dispatches == []


def test_in_flight_dev_pair_keeps_payload_when_frontend_advances() -> None:
    class AdvancingClient(FakeClient):
        def get_ref(self, ref):
            return "2" * 40

        def is_ancestor(self, base, head):
            return base == FRONTEND_SHA and head == "2" * 40

    client = AdvancingClient(controller_sha="2" * 40)
    coordinate_release(client, frontend_sha=FRONTEND_SHA, backend_sha=BACKEND_SHA,
        bff_base_url="https://bff.test", fe_base_url="https://fe.test",
        release_candidate_id=CANDIDATE_ID, compatibility_manifest_sha256=MANIFEST_SHA,
        controller_run_id=CONTROLLER_RUN_ID, gate_timeout_seconds=5,
        deploy_timeout_seconds=5, poll_seconds=0, fetch_fn=_default_fetch_fn,
        sleep=lambda _: None)
    assert client.dispatches[0][1]["fe_sha"] == FRONTEND_SHA
    assert client.dispatches[1][1]["candidate_sha"] == FRONTEND_SHA


def test_in_flight_pair_rejects_frontend_removed_from_dev_history() -> None:
    class RewrittenClient(FakeClient):
        def get_ref(self, ref):
            return "2" * 40

        def is_ancestor(self, base, head):
            return False

    client = RewrittenClient()
    with pytest.raises(ControllerError, match="exact frontend SHA"):
        _coordinate(client)
    assert not client.dispatches


def test_persistent_operator_profile_is_dispatched_and_read_back() -> None:
    client = FakeClient()
    def fetch(url):
        payload = _default_fetch_fn(url)
        if url.endswith("deployment.json"):
            payload["profile"] = "operator-live"
        return payload
    result = _coordinate(client, candidate_profile="operator-live", fetch_fn=fetch)
    assert client.dispatches[1][1]["deployment_profile"] == "operator-live"
    assert result["candidate"]["profile"] == "operator-live"
    assert result["outcome"] == "accepted"
    assert "READ_ONLY_RESTORED" not in result["proof_history"]


def test_persistent_profile_cannot_be_silently_downgraded() -> None:
    with pytest.raises(ControllerError, match="preserve operator-live"):
        _coordinate(FakeClient(), candidate_profile="operator-live")


def test_new_controller_code_between_gate_and_deploy_keeps_same_candidate() -> None:
    class ChangingController(FakeClient):
        def get_ref(self, ref):
            if self.dispatches:
                self.controller_sha = "3" * 40
            return self.controller_sha
    client = ChangingController()
    result = _coordinate(client)
    assert result["outcome"] == "accepted"
    assert client.dispatches[0][1]["fe_sha"] == FRONTEND_SHA
    assert client.dispatches[1][1]["candidate_sha"] == FRONTEND_SHA
    assert client.dispatches[0][1]["bff_sha"] == BACKEND_SHA
    assert client.controller_sha == "3" * 40


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any] | None) -> None:
        self._raw = (
            b""
            if payload is None
            else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def read(self) -> bytes:
        return self._raw


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda url: __import__("http.client").client.RemoteDisconnected(
            "Remote end closed connection without response"
        ),
        lambda url: ConnectionResetError(104, "Connection reset by peer"),
        lambda url: TimeoutError("read operation timed out"),
        lambda url: urllib.error.URLError("temporary network outage"),
        lambda url: urllib.error.HTTPError(
            url,
            502,
            "Bad Gateway",
            {},
            __import__("io").BytesIO(b'{"message":"bad gateway"}'),
        ),
        lambda url: urllib.error.HTTPError(
            url,
            503,
            "Service Unavailable",
            {},
            __import__("io").BytesIO(b'{"message":"service unavailable"}'),
        ),
        lambda url: urllib.error.HTTPError(
            url,
            504,
            "Gateway Timeout",
            {},
            __import__("io").BytesIO(b'{"message":"gateway timeout"}'),
        ),
    ],
)
def test_github_client_get_retries_transient_transport_and_5xx_errors(
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Any,
) -> None:
    from scripts.cross_repo_release_controller import GitHubClient

    path = "/repos/ajoe734/execute-plans/actions/runs/42670481577"
    url = f"https://api.github.test{path}"
    calls: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int = 30) -> Any:
        calls.append((request.get_method(), request.full_url))
        if len(calls) < 3:
            raise error_factory(url)
        return _FakeHTTPResponse({"id": 42670481577, "status": "completed", "conclusion": "success"})

    monkeypatch.setattr("scripts.cross_repo_release_controller.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient(
        api_url="https://api.github.test",
        token="test-token",
        repository="ajoe734/execute-plans",
        sleep=sleeps.append,
    )

    payload = client.request("GET", path)

    assert payload == {"id": 42670481577, "status": "completed", "conclusion": "success"}
    assert calls == [("GET", url), ("GET", url), ("GET", url)]
    assert sleeps == [0.5, 1.0]


def test_dispatch_and_wait_continues_to_real_conclusion_after_get_run_remote_disconnected_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client
    from scripts.cross_repo_release_controller import (
        ExpectedRun,
        GitHubClient,
        dispatch_and_wait,
    )

    run_id = 42670481577
    title = f"Deploy release candidate {CANDIDATE_ID}"
    expected = ExpectedRun(
        workflow=DEPLOY_WORKFLOW,
        title=title,
        head_sha=FRONTEND_SHA,
        head_branch="dev",
    )
    queued_run = _run(
        run_id,
        workflow=DEPLOY_WORKFLOW,
        title=title,
        status="queued",
        conclusion=None,
        head_sha=FRONTEND_SHA,
    )
    completed_run = _run(
        run_id,
        workflow=DEPLOY_WORKFLOW,
        title=title,
        status="completed",
        conclusion="success",
        head_sha=FRONTEND_SHA,
    )

    dispatched = False
    get_run_attempts = 0
    retry_sleeps: list[float] = []
    poll_sleeps: list[float] = []
    calls: list[tuple[str, str]] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int = 30) -> Any:
        nonlocal dispatched, get_run_attempts
        method = request.get_method()
        url = request.full_url
        calls.append((method, url))
        if method == "POST" and url.endswith(f"/actions/workflows/{DEPLOY_WORKFLOW}/dispatches"):
            dispatched = True
            return _FakeHTTPResponse(None)
        if method == "GET" and f"/actions/workflows/{DEPLOY_WORKFLOW}/runs?" in url:
            return _FakeHTTPResponse({"workflow_runs": [queued_run] if dispatched else []})
        if method == "GET" and url.endswith(f"/actions/runs/{run_id}"):
            get_run_attempts += 1
            if get_run_attempts == 1:
                raise http.client.RemoteDisconnected(
                    "Remote end closed connection without response"
                )
            if get_run_attempts == 2:
                return _FakeHTTPResponse(queued_run)
            return _FakeHTTPResponse(completed_run)
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr("scripts.cross_repo_release_controller.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient(
        api_url="https://api.github.test",
        token="test-token",
        repository="ajoe734/execute-plans",
        sleep=retry_sleeps.append,
    )

    result = dispatch_and_wait(
        client,
        expected=expected,
        inputs={"candidate_sha": FRONTEND_SHA},
        timeout_seconds=60,
        poll_seconds=10.0,
        sleep=poll_sleeps.append,
    )

    assert result["id"] == run_id
    assert result["status"] == "completed"
    assert result["conclusion"] == "success"
    assert get_run_attempts == 3
    assert retry_sleeps == [0.5]
    assert poll_sleeps == [10.0]
    assert sum(1 for method, _ in calls if method == "POST") == 1


def test_persistent_transient_error_raises_controller_error_without_traceback_and_within_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import http.client
    from scripts.cross_repo_release_controller import (
        GET_RETRY_MAX_ATTEMPTS,
        GitHubClient,
        main,
    )

    run_id = 42670481577
    run_path = f"/repos/ajoe734/execute-plans/actions/runs/{run_id}"
    retry_sleeps: list[float] = []
    get_run_calls = 0

    def fake_urlopen(request: urllib.request.Request, timeout: int = 30) -> Any:
        nonlocal get_run_calls
        method = request.get_method()
        url = request.full_url
        if method == "GET" and url.endswith("/git/ref/heads/dev"):
            return _FakeHTTPResponse({"object": {"sha": FRONTEND_SHA}})
        if method == "GET" and url.endswith(f"/repos/ajoe734/pantheon/actions/runs/{CONTROLLER_RUN_ID}"):
            return _FakeHTTPResponse(FakeClient().request(method, url.removeprefix("https://api.github.test")))
        if method == "GET" and "event=push" in url:
            return _FakeHTTPResponse({"workflow_runs": [], "total_count": 0})
        if method == "GET" and f"/actions/workflows/{GATE_WORKFLOW}/runs?" in url:
            if get_run_calls == 0 and not any(
                "dispatches" in prev for prev in getattr(fake_urlopen, "seen", [])
            ):
                return _FakeHTTPResponse({"workflow_runs": []})
            return _FakeHTTPResponse(
                {
                    "workflow_runs": [
                        _run(
                            run_id,
                            workflow=GATE_WORKFLOW,
                            title=f"Release candidate {CANDIDATE_ID}",
                            status="queued",
                            conclusion=None,
                            head_sha=FRONTEND_SHA,
                        )
                    ]
                }
            )
        if method == "POST" and url.endswith("/dispatches"):
            fake_urlopen.seen = getattr(fake_urlopen, "seen", []) + [url]  # type: ignore[attr-defined]
            return _FakeHTTPResponse(None)
        if method == "GET" and url.endswith(run_path):
            get_run_calls += 1
            raise http.client.RemoteDisconnected(
                "Remote end closed connection without response"
            )
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr("scripts.cross_repo_release_controller.urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("scripts.cross_repo_release_controller.time.sleep", retry_sleeps.append)
    monkeypatch.setattr(
        "scripts.cross_repo_release_controller.fetch_url_json",
        lambda url, timeout_seconds=30: _default_fetch_fn(url),
    )
    monkeypatch.setenv("CROSS_REPO_RELEASE_TOKEN", "test-token")

    client = GitHubClient(
        api_url="https://api.github.test",
        token="test-token",
        repository="ajoe734/execute-plans",
    )
    with pytest.raises(ControllerError) as exc_info:
        client.get_run(run_id)

    message = str(exc_info.value)
    assert "GET" in message
    assert run_path in message
    assert "RemoteDisconnected" in message
    assert "Remote end closed connection without response" in message
    assert get_run_calls == GET_RETRY_MAX_ATTEMPTS == 4
    assert retry_sleeps == [0.5, 1.0, 2.0]
    poll_deadline_seconds = 60
    assert sum(retry_sleeps) == 3.5 < poll_deadline_seconds

    # Verify CLI main() exits cleanly with ControllerError and never emits a raw traceback.
    retry_sleeps.clear()
    get_run_calls = 0
    fake_urlopen.seen = []  # type: ignore[attr-defined]
    exit_code = main(
        [
            "--api-url",
            "https://api.github.test",
            "--frontend-sha",
            FRONTEND_SHA,
            "--backend-sha",
            BACKEND_SHA,
            "--bff-base-url",
            "https://bff.test",
            "--fe-base-url",
            "https://fe.test",
            "--release-candidate-id",
            CANDIDATE_ID,
            "--compatibility-manifest-sha256",
            MANIFEST_SHA,
            "--controller-run-id",
            CONTROLLER_RUN_ID,
            "--evidence-out",
            str(tmp_path / "evidence.json"),
            "--gate-timeout-seconds",
            str(poll_deadline_seconds),
            "--deploy-timeout-seconds",
            str(poll_deadline_seconds),
            "--poll-seconds",
            "10",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out
    assert "ERROR: GitHub API GET" in captured.err
    assert run_path in captured.err
    assert "RemoteDisconnected: Remote end closed connection without response" in captured.err
    assert get_run_calls == GET_RETRY_MAX_ATTEMPTS == 4
    assert sum(retry_sleeps) == 3.5 < poll_deadline_seconds


def test_post_dispatch_and_non_read_only_requests_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client
    from scripts.cross_repo_release_controller import GitHubClient

    dispatch_path = (
        f"/repos/ajoe734/execute-plans/actions/workflows/{DEPLOY_WORKFLOW}/dispatches"
    )
    calls: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int = 30) -> Any:
        calls.append((request.get_method(), request.full_url))
        raise http.client.RemoteDisconnected(
            "Remote end closed connection without response"
        )

    monkeypatch.setattr("scripts.cross_repo_release_controller.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient(
        api_url="https://api.github.test",
        token="test-token",
        repository="ajoe734/execute-plans",
        sleep=sleeps.append,
    )

    with pytest.raises(ControllerError) as exc_info:
        client.dispatch(DEPLOY_WORKFLOW, {"candidate_sha": FRONTEND_SHA})

    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert sleeps == []
    assert "POST" in str(exc_info.value)
    assert dispatch_path in str(exc_info.value)
    assert "RemoteDisconnected" in str(exc_info.value)


@pytest.mark.parametrize("status_code", [401, 403, 404, 422])
def test_non_transient_http_401_403_404_422_on_get_are_never_retried(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    import io
    from scripts.cross_repo_release_controller import GitHubClient

    run_path = "/repos/ajoe734/execute-plans/actions/runs/42670481577"
    calls: list[tuple[str, str]] = []
    sleeps: list[float] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int = 30) -> Any:
        calls.append((request.get_method(), request.full_url))
        raise urllib.error.HTTPError(
            request.full_url,
            status_code,
            "Client Error",
            {},
            io.BytesIO(f'{{"message":"http {status_code} rejected"}}'.encode("utf-8")),
        )

    monkeypatch.setattr("scripts.cross_repo_release_controller.urllib.request.urlopen", fake_urlopen)
    client = GitHubClient(
        api_url="https://api.github.test",
        token="test-token",
        repository="ajoe734/execute-plans",
        sleep=sleeps.append,
    )

    with pytest.raises(ControllerError) as exc_info:
        client.get_run(42670481577)

    assert len(calls) == 1
    assert calls[0] == ("GET", f"https://api.github.test{run_path}")
    assert sleeps == []
    assert f"GitHub API GET {run_path} failed with HTTP {status_code}" in str(exc_info.value)
    assert f"http {status_code} rejected" in str(exc_info.value)



# --- rate limit / transient fetch (DEV-RELEASE-CONTROLLER-RATE-LIMIT-AND-FETCH-RETRY-20261115) ---
import io as _io
from email.message import Message as _Message

from scripts import cross_repo_release_controller as _ctl


def _herr(code: int, headers: dict[str, str] | None = None, body: str = "") -> urllib.error.HTTPError:
    msg = _Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError("https://x", code, "e", msg, _io.BytesIO(body.encode()))


class _R:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> bytes:
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _incident_run() -> dict[str, Any]:
    evidence = ROOT / "docs/deployment/evidence/DEV-RELEASE-CTRL-INCOMPLETE-READ-20261202/evidence.json"
    return json.loads(evidence.read_text())["fixture"]["run"]


@pytest.mark.parametrize("error_type", [http.client.IncompleteRead, http.client.BadStatusLine])
def test_response_read_transient_get_recovers(monkeypatch, error_type) -> None:
    row = _incident_run()
    sleeps: list[float] = []
    calls: list[Any] = []
    closed: list[Any] = []

    class Response(_R):
        def read(self):
            if len(calls) == 1:
                raise error_type(b"truncated GitHub response")
            return json.dumps({"workflow_runs": [row]}).encode()

        def __exit__(self, *args):
            closed.append(args[0])
            return False

    def transport(request, timeout):
        calls.append(request)
        return Response(b"")

    monkeypatch.setattr(_ctl.urllib.request, "urlopen", transport)
    path = f"/repos/ajoe734/execute-plans/actions/workflows/{GATE_WORKFLOW}/runs"
    assert _gh(sleeps).request("GET", path) == {"workflow_runs": [row]}
    assert len(calls) == len(closed) == 2
    assert closed == [error_type, None]
    assert sleeps == [0.5]


@pytest.mark.parametrize("method,attempts,delays", [
    ("GET", 4, [0.5, 1.0, 2.0]), ("POST", 1, []),
])
def test_response_read_incomplete_exhaustion(monkeypatch, method, attempts, delays) -> None:
    sleeps: list[float] = []
    calls: list[Any] = []

    class Response(_R):
        def read(self):
            raise http.client.IncompleteRead(b"x" * 65536, 1168521)

    def transport(request, timeout):
        calls.append(request)
        return Response(b"")

    monkeypatch.setattr(_ctl.urllib.request, "urlopen", transport)
    suffix = "runs" if method == "GET" else "dispatches"
    path = f"/repos/ajoe734/execute-plans/actions/workflows/{GATE_WORKFLOW}/{suffix}"
    with pytest.raises(ControllerError) as caught:
        _gh(sleeps).request(method, path, {"ref": "dev"} if method == "POST" else None)
    assert f"{method} {path}" in str(caught.value)
    assert "IncompleteRead" in str(caught.value)
    assert isinstance(caught.value.__cause__, http.client.IncompleteRead)
    assert len(calls) == attempts == (_ctl.GET_RETRY_MAX_ATTEMPTS if method == "GET" else 1)
    assert sleeps == delays


@pytest.mark.parametrize("duplicate", [False, True])
def test_bounded_dispatch_listing_matches_real_incident_row(monkeypatch, capsys, duplicate) -> None:
    row = _incident_run()
    other = {**row, "id": row["id"] + 1, "display_title": "Release candidate " + "f" * 64}
    old = {**row, "id": row["id"] - 1}
    duplicate_row = {**row, "id": row["id"] + 2}
    dispatched: list[Any] = []
    queries: list[Any] = []
    sleeps: list[float] = []
    gets: list[int] = []
    before = _ctl.datetime.now(_ctl.UTC)

    def transport(request, timeout):
        url = _ctl.urllib.parse.urlsplit(request.full_url)
        if request.get_method() == "POST":
            assert url.path.endswith(f"/{GATE_WORKFLOW}/dispatches")
            dispatched.append(json.loads(request.data))
            return _R(b"")
        if url.path.endswith(f"/{GATE_WORKFLOW}/runs"):
            queries.append(_ctl.urllib.parse.parse_qs(url.query))
            rows = [old]
            if dispatched:
                # Both new rows have the real incident's same created_at minute;
                # title and the baseline ID set must still select the exact run.
                rows += [other, row]
                if duplicate:
                    rows.append(duplicate_row)
            return _R(json.dumps({"total_count": len(rows), "workflow_runs": rows}).encode())
        assert url.path.endswith(f"/actions/runs/{row['id']}")
        gets.append(row["id"])
        return _R(json.dumps({**row, "status": "completed", "conclusion": "success"}).encode())

    monkeypatch.setattr(_ctl.urllib.request, "urlopen", transport)
    client = _ctl.GitHubClient(
        api_url="https://api.test", token="t", repository="ajoe734/execute-plans",
        sleep=sleeps.append,
    )
    expected = _ctl.ExpectedRun(GATE_WORKFLOW, row["display_title"], row["head_sha"])
    inputs = {"fe_sha": row["head_sha"], "release_candidate_id": row["display_title"].split()[-1]}
    kwargs = dict(expected=expected, inputs=inputs, timeout_seconds=60, poll_seconds=0)
    if duplicate:
        with pytest.raises(ControllerError, match="multiple candidate runs"):
            _ctl.dispatch_and_wait(client, **kwargs)
        assert gets == []
    else:
        result = _ctl.dispatch_and_wait(client, **kwargs)
        assert result["id"] == row["id"]
        assert gets == [row["id"]]
    assert dispatched == [{"ref": "dev", "inputs": inputs}]
    assert len(queries) == 2 and queries[0] == queries[1]
    assert queries[0]["branch"] == ["dev"]
    assert queries[0]["event"] == ["workflow_dispatch"]
    assert queries[0]["per_page"] == ["100"]
    bound = queries[0]["created"][0]
    assert bound.startswith(">=")
    lower = _ctl.datetime.fromisoformat(bound[2:].replace("Z", "+00:00"))
    # iso_z rounds to whole seconds; allow that rounding without loosening
    # the controller's fixed two-minute lookback.
    assert 119 <= (before - lower).total_seconds() <= 121
    assert "created=%3E%3D" in capsys.readouterr().err
    assert sleeps == []


@pytest.mark.parametrize("error_type", [http.client.IncompleteRead, http.client.BadStatusLine])
def test_fetch_response_read_uses_shared_transient_errors(monkeypatch, error_type) -> None:
    calls: list[Any] = []
    sleeps: list[float] = []

    class Response(_R):
        def read(self):
            if len(calls) == 1:
                raise error_type(b"truncated")
            return b'{"ok": true}'

    def transport(request, timeout):
        calls.append(request)
        return Response(b"")

    monkeypatch.setattr(_ctl.urllib.request, "urlopen", transport)
    assert _ctl.fetch_url_json("https://host.test/identity", sleep=sleeps.append) == {"ok": True}
    assert len(calls) == 2 and sleeps == [1.0]


def _urlopen(monkeypatch, outcomes):
    calls: list[Any] = []

    def fake(req, timeout=0):
        calls.append(req)
        out = outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return _R(out)

    monkeypatch.setattr(_ctl.urllib.request, "urlopen", fake)
    return calls


def _gh(sleeps, **kw):
    return _ctl.GitHubClient(
        api_url="https://api.test", token="t", repository="o/r",
        sleep=sleeps.append, clock=lambda: 1000.0, **kw,
    )


@pytest.mark.parametrize(
    "hdrs,expected",
    [
        ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1060"}, 61.0),
        ({"retry-after": "30"}, 31.0),
    ],
)
def test_rate_limited_403_waits_until_reset_then_retries(monkeypatch, hdrs, expected) -> None:
    sleeps: list[float] = []
    calls = _urlopen(monkeypatch, [_herr(403, hdrs), b'{"ok": 1}'])
    assert _gh(sleeps).request("GET", "/x") == {"ok": 1}
    assert sleeps == [expected] and len(calls) == 2


def test_rate_limited_429_waits_and_retries_post(monkeypatch) -> None:
    sleeps: list[float] = []
    _urlopen(monkeypatch, [_herr(429, {"retry-after": "5"}), b""])
    assert _gh(sleeps).request("POST", "/x", {"a": 1}) is None
    assert sleeps == [6.0]


def test_rate_limit_beyond_budget_fails_closed_with_reason(monkeypatch) -> None:
    sleeps: list[float] = []
    _urlopen(monkeypatch, [_herr(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9000"})])
    with pytest.raises(_ctl.RateLimitError, match="rate_limit") as info:
        _gh(sleeps, max_rate_limit_wait_seconds=60).request("GET", "/x")
    assert info.value.reason == "rate_limit" and sleeps == []


def test_rate_limit_wait_ceiling_is_65_minutes() -> None:
    with pytest.raises(ControllerError):
        _ctl.GitHubClient(api_url="u", token="t", repository="o/r", max_rate_limit_wait_seconds=3901)


@pytest.mark.parametrize("code", [403, 404])
def test_non_rate_limit_403_404_fail_immediately(monkeypatch, code) -> None:
    sleeps: list[float] = []
    calls = _urlopen(monkeypatch, [_herr(code, {"x-ratelimit-remaining": "42"}, "Forbidden")])
    with pytest.raises(ControllerError, match=f"HTTP {code}") as info:
        _gh(sleeps).request("GET", "/x")
    assert not isinstance(info.value, _ctl.RateLimitError) and sleeps == [] and len(calls) == 1


def test_fetch_url_json_retries_transient_then_succeeds(monkeypatch) -> None:
    sleeps: list[float] = []
    calls = _urlopen(monkeypatch, [TimeoutError("t"), _herr(503), b'{"a": 1}'])
    assert _ctl.fetch_url_json("https://h/x", sleep=sleeps.append) == {"a": 1}
    assert len(calls) == 3 and sleeps == [1.0, 2.0]


def test_fetch_url_json_exhaustion_is_transient_fetch(monkeypatch) -> None:
    calls = _urlopen(monkeypatch, [urllib.error.URLError("refused")] * 3)
    with pytest.raises(_ctl.TransientFetchError, match="transient_fetch"):
        _ctl.fetch_url_json("https://h/x", sleep=lambda s: None)
    assert len(calls) == 3


def test_fetch_url_json_404_not_retried(monkeypatch) -> None:
    calls = _urlopen(monkeypatch, [_herr(404)])
    with pytest.raises(urllib.error.HTTPError):
        _ctl.fetch_url_json("https://h/x", sleep=lambda s: None)
    assert len(calls) == 1


def test_fetched_mismatching_identity_still_fails_at_once(monkeypatch) -> None:
    calls = _urlopen(monkeypatch, [b'{"commit": "' + b"9" * 40 + b'"}'])
    cand = {"pantheon_sha": BACKEND_SHA, "execute_plans_sha": FRONTEND_SHA, "pair_id": None}
    with pytest.raises(ControllerError, match="served identity mismatch") as info:
        verify_served_identity(bff_base_url="https://b", expected_candidate=cand)
    assert not isinstance(info.value, _ctl.TransientFetchError) and len(calls) == 1


def test_identity_fetch_exhaustion_keeps_transient_fetch_reason() -> None:
    def boom(url: str) -> dict[str, Any]:
        raise _ctl.TransientFetchError("transient_fetch: x")

    cand = {"pantheon_sha": BACKEND_SHA, "execute_plans_sha": FRONTEND_SHA, "pair_id": None}
    with pytest.raises(_ctl.TransientFetchError):
        verify_served_identity(bff_base_url="https://b", expected_candidate=cand, fetch_fn=boom)


# --- Dev: a gate failure for an unchanged frontend does not roll the backend back


def _manifest_file(
    tmp_path: Path,
    *,
    frontend_sha: str = FRONTEND_SHA,
    status: str = "accepted",
    bundle_mismatch: bool = False,
) -> tuple[Path, str]:
    import hashlib

    manifest = {
        "compatibility_status": status,
        "blocking_reasons": [],
        "backend": {
            "runtime_commit": BACKEND_SHA,
            "contract_commit": "9" * 40,
            "bundle_index_sha256": "b" * 64,
            "openapi_sha256": "e" * 64,
        },
        "frontend": {
            "runtime_commit": frontend_sha,
            "generated_from_contract_commit": "9" * 40,
            "bundle_index_sha256": "f" * 64 if bundle_mismatch else "b" * 64,
            "openapi_sha256": "e" * 64,
        },
    }
    raw = json.dumps(manifest).encode()
    path = tmp_path / "manifest.json"
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


def _unchanged_fetch(url: str) -> dict[str, Any]:
    if "version" in url:
        return {"source_commit_sha": BACKEND_SHA}
    return {"frontendSha": FRONTEND_SHA, "bffCommit": PREV_BFF_SHA, "pairId": PREV_PAIR_ID}


PREV_BFF_SHA = "b" * 40


def _unchanged(client: FakeClient, **overrides: Any) -> dict[str, Any]:
    return _coordinate(
        client,
        fetch_fn=_unchanged_fetch,
        predecessor_fe_sha=FRONTEND_SHA,
        predecessor_bff_sha=PREV_BFF_SHA,
        **overrides,
    )


def test_unchanged_frontend_gate_failure_with_compatible_manifest_keeps_backend(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(gate_conclusion="failure")

    evidence = _unchanged(
        client, compatibility_manifest_path=path, compatibility_manifest_sha256=digest
    )

    assert evidence["outcome"] == "deployed_not_accepted"
    assert evidence["acceptance"] == {
        "deployed": True,
        "accepted": False,
        "owning_chain": "frontend",
        "failed_gates": ["Gate 1 - npm run test"],
        "gate_run_id": "101",
        "compatibility": evidence["acceptance"]["compatibility"],
    }
    assert evidence["integration_gate"]["conclusion"] == "failure"
    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW]
    assert evidence["served_verification"]["observed_fe_sha"] == FRONTEND_SHA


@pytest.mark.parametrize("case", ["incompatible", "wrong_digest", "unreadable", "missing", "wrong_pair"])
def test_unchanged_frontend_gate_failure_with_unusable_manifest_rejects(tmp_path: Path, case: str) -> None:
    path, digest = _manifest_file(tmp_path, bundle_mismatch=case == "incompatible")
    if case == "wrong_digest":
        digest = "0" * 64
    elif case == "unreadable":
        path.write_bytes(b"{not json")
        import hashlib

        digest = hashlib.sha256(b"{not json").hexdigest()
    elif case == "missing":
        path = tmp_path / "absent.json"
    elif case == "wrong_pair":
        path, digest = _manifest_file(tmp_path, frontend_sha="3" * 40)
    client = FakeClient(gate_conclusion="failure")

    with pytest.raises(ControllerError, match="not tolerated"):
        _unchanged(client, compatibility_manifest_path=path, compatibility_manifest_sha256=digest)

    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW]


def test_changed_frontend_gate_failure_rejects(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(gate_conclusion="failure")

    with pytest.raises(ControllerError, match="concluded failure") as raised:
        _coordinate(
            client,
            fetch_fn=_unchanged_fetch_for(PREV_FRONTEND_SHA),
            predecessor_fe_sha=PREV_FRONTEND_SHA,
            predecessor_bff_sha=PREV_BFF_SHA,
            compatibility_manifest_path=path,
            compatibility_manifest_sha256=digest,
        )
    assert "not tolerated" not in str(raised.value)


def _unchanged_fetch_for(frontend_sha: str):
    def fetch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": BACKEND_SHA}
        return {"frontendSha": frontend_sha, "bffCommit": PREV_BFF_SHA, "pairId": PREV_PAIR_ID}

    return fetch


def test_staging_target_unchanged_frontend_gate_failure_rejects(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(gate_conclusion="failure")

    with pytest.raises(ControllerError, match="concluded failure"):
        _unchanged(
            client,
            environment="staging",
            compatibility_manifest_path=path,
            compatibility_manifest_sha256=digest,
        )

    assert [workflow for workflow, _ in client.dispatches] == [GATE_WORKFLOW]


# --- Dev: operator-live profile and a pre-switch frontend deploy failure keep the backend


def _profile_fetch(profile: str, *, served_fe: str = FRONTEND_SHA, pair: str = PREV_PAIR_ID,
                   backend: str = BACKEND_SHA):
    def fetch(url: str) -> dict[str, Any]:
        if "version" in url:
            return {"source_commit_sha": backend}
        return {"frontendSha": served_fe, "bffCommit": PREV_BFF_SHA, "pairId": pair, "profile": profile}

    return fetch


@pytest.mark.parametrize("profile", ["read-only", "operator-live"])
def test_unchanged_frontend_gate_failure_keeps_backend_under_either_profile(
    tmp_path: Path, profile: str
) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(gate_conclusion="failure")
    evidence = _coordinate(
        client,
        fetch_fn=_profile_fetch(profile),
        predecessor_fe_sha=FRONTEND_SHA,
        predecessor_bff_sha=PREV_BFF_SHA,
        candidate_profile=profile,
        compatibility_manifest_path=path,
        compatibility_manifest_sha256=digest,
    )
    assert evidence["outcome"] == "deployed_not_accepted"
    assert [w for w, _ in client.dispatches] == [GATE_WORKFLOW]


def test_replay_root_47410287609_operator_live_predeploy_failure_keeps_backend(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(deploy_conclusion="failure")
    evidence = _coordinate(
        client,
        fetch_fn=_profile_fetch("operator-live"),
        predecessor_fe_sha=FRONTEND_SHA,
        predecessor_bff_sha=PREV_BFF_SHA,
        candidate_profile="operator-live",
        compatibility_manifest_path=path,
        compatibility_manifest_sha256=digest,
    )
    assert evidence["outcome"] == "deployed_not_accepted"
    assert [w for w, _ in client.dispatches] == [GATE_WORKFLOW, DEPLOY_WORKFLOW]
    acceptance = evidence["acceptance"]
    assert acceptance["accepted"] is False and acceptance["deployed"] is True
    assert acceptance["frontend_deploy_run_id"] == "202"
    assert acceptance["failed_frontend_deploy_jobs"] == ["strict health harness"]
    assert evidence["frontend_deploy"]["conclusion"] == "failure"
    assert evidence["served_verification"]["observed_fe_sha"] == FRONTEND_SHA


def test_profile_change_is_still_rejected(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    for failing in ({"gate_conclusion": "failure"}, {"deploy_conclusion": "failure"}):
        client = FakeClient(**failing)
        with pytest.raises(ControllerError, match="not tolerated: served frontend profile"):
            _coordinate(
                client,
                fetch_fn=_profile_fetch("read-only"),
                predecessor_fe_sha=FRONTEND_SHA,
                predecessor_bff_sha=PREV_BFF_SHA,
                candidate_profile="operator-live",
                compatibility_manifest_path=path,
                compatibility_manifest_sha256=digest,
            )


@pytest.mark.parametrize("case", ["fe_moved", "pair_moved", "backend_not_candidate"])
def test_failed_deploy_with_moved_served_state_is_rejected(tmp_path: Path, case: str) -> None:
    path, digest = _manifest_file(tmp_path)
    state = {"deployed": False}
    base = _profile_fetch("operator-live")

    def fetch(url: str) -> dict[str, Any]:
        if not state["deployed"]:
            return base(url)
        if case == "fe_moved":
            return _profile_fetch("operator-live", served_fe="3" * 40)(url)
        if case == "pair_moved":
            return _profile_fetch("operator-live", pair="other-pair-identity-99999")(url)
        return _profile_fetch("operator-live", backend="4" * 40)(url)

    client = FakeClient(deploy_conclusion="failure")
    orig = client.dispatch

    def dispatch(workflow: str, inputs: dict[str, str], *, ref: str = "dev") -> None:
        orig(workflow, inputs, ref=ref)
        if workflow == DEPLOY_WORKFLOW:
            state["deployed"] = True

    client.dispatch = dispatch  # type: ignore[method-assign]
    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(
            client,
            fetch_fn=fetch,
            predecessor_fe_sha=FRONTEND_SHA,
            predecessor_bff_sha=PREV_BFF_SHA,
            candidate_profile="operator-live",
            compatibility_manifest_path=path,
            compatibility_manifest_sha256=digest,
        )


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_non_dev_failed_frontend_deploy_still_rejects(tmp_path: Path, environment: str) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(deploy_conclusion="failure")
    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(
            client,
            fetch_fn=_profile_fetch("read-only"),
            predecessor_fe_sha=FRONTEND_SHA,
            predecessor_bff_sha=PREV_BFF_SHA,
            environment=environment,
            compatibility_manifest_path=path,
            compatibility_manifest_sha256=digest,
        )


def test_changed_frontend_failed_deploy_still_rejects(tmp_path: Path) -> None:
    path, digest = _manifest_file(tmp_path)
    client = FakeClient(deploy_conclusion="failure")
    with pytest.raises(ControllerError, match="concluded failure"):
        _coordinate(
            client,
            fetch_fn=_profile_fetch("read-only", served_fe=PREV_FRONTEND_SHA),
            predecessor_fe_sha=PREV_FRONTEND_SHA,
            predecessor_bff_sha=PREV_BFF_SHA,
            compatibility_manifest_path=path,
            compatibility_manifest_sha256=digest,
        )


def test_trading_pulse_readonly_qa_step_is_supplementary_and_secret_safe() -> None:
    start = NONPROD_WORKFLOW.index("      - name: Trading Pulse page read-only browser QA")
    end = NONPROD_WORKFLOW.index("      - name: Upload accepted or compensated release evidence")
    step = NONPROD_WORKFLOW[start:end]
    assert "continue-on-error: true" in step
    assert "run_dev_trading_pulse_readonly_qa.py" in step
    # viewer profile only; no other dev-login secret and no secret on argv
    assert "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET" in step
    for other in ("OPERATOR_A", "OPERATOR_B", "TEST_ADMIN", "DEV_DEPLOY_SSH_PRIVATE_KEY"):
        assert other not in step
    run_block = step[step.index("run: |"):]
    assert "CLIENT_SECRET" not in run_block
    # the release outcome gate must not read this step
    gate = NONPROD_WORKFLOW[NONPROD_WORKFLOW.index("      - name: Enforce accepted or proven compensated outcome"):]
    assert "trading_pulse_readonly_qa" not in gate[: gate.index("\n  dev-acceptance-stage:")]
    # no new workflow_dispatch input
    assert "trading_pulse" not in NONPROD_WORKFLOW[: NONPROD_WORKFLOW.index("\njobs:")]
