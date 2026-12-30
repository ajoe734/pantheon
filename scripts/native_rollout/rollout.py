"""Pantheon dev coordinator. The native promoter owns admission, drain and rollback."""
import argparse
import ctypes
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


HOME = Path.home()
DEPLOY = HOME / "pantheon-ci-deploy"
STAGE = DEPLOY / "dev-root"
ROOT = DEPLOY / "coordination-root"
LIVE = DEPLOY / "runtime/live-supervisor-mainroot-config.json"
RUNTIME = ROOT / ".orchestrator/worker-runtime/state.json"
BOARD = ROOT / "ai-status.json"
AUTHORITY = DEPLOY / "runtime/supervisor-authority-public.env"
STATE = HOME / ".local/state/pantheon-native-rollout"
PAUSES = (STATE / "pause", HOME / ".local/state/development-supervisor/pause")
REPO = "ajoe734/pantheon"
REVIEW = "Pantheon canonical review gate"
TIMER = "pantheon-native-rollout.timer"
IDLE_WORKER_STATUSES = {"completed", "failed", "superseded"}
TERMINAL_PROMOTION_PHASES = {"ready", "rolled_back"}
WORKER_WAIT_LIMIT_SECONDS = 900
ENTRYPOINTS = {
    ".orchestrator/supervisor.py", ".orchestrator/dispatch_policy.py",
    ".orchestrator/watch_events.py", ".orchestrator/rewrite/dispatch_admission.py",
    ".orchestrator/rewrite/worker_recovery.py", ".orchestrator/rewrite/task_machine.py",
    ".orchestrator/rewrite/dev_plan.py", "scripts/ai_status.py", "scripts/ai-status.sh",
}


class Hold(Exception):
    pass


def require(value, reason):
    if not value:
        raise Hold(reason)


def exact(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value), "invalid revision")
    return value


def read(path):
    require(path.resolve() == path and path.is_file(), "missing or indirect " + path.name)
    return json.loads(path.read_bytes())


def invoke(*args, cwd=None, timeout=45):
    proc = subprocess.run(args, cwd=cwd or STAGE, capture_output=True, text=True, timeout=timeout)
    action = args[2] if args[:2] == ("git", "--no-optional-locks") else args[1]
    require(proc.returncode == 0, f"{Path(args[0]).name} {action} failed ({proc.returncode})")
    return proc.stdout.strip()


def git(*args, cwd=None):
    return invoke("git", "--no-optional-locks", *args, cwd=cwd)


def now():
    return datetime.now(timezone.utc).isoformat()


def save(name, result):
    with tempfile.NamedTemporaryFile(dir=STATE, delete=False, mode="w") as out:
        json.dump({"at": now(), **result}, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, STATE / name)


def path_type(path):
    if path in ENTRYPOINTS:
        return "dispatch"
    if path.startswith("docs/") or path == "scripts/test_ai_status.py":
        return "support"
    if path.startswith(".orchestrator/") and path.endswith(".py"):
        return "support" if Path(path).name.startswith("test_") else "native"
    if path.startswith((".orchestrator/", "scripts/git/")) or path in {
        "scripts/sync-dev-root.sh", "scripts/promote-supervisor-runtime.sh",
        "scripts/promote_supervisor_runtime.py", "scripts/provision_live_supervisor_config.py",
    }:
        return "other-control"
    return "product"


def changed(sha):
    return set(git("diff", "--no-renames", "--name-only", "-z", sha + "^1", sha).strip("\0").split("\0"))


def task_branch_matches(candidate, canonical_branch):
    """Match one task's branch and its numbered replacement branches (.orchestrator/common.py rule)."""
    return (
        isinstance(candidate, str)
        and isinstance(canonical_branch, str)
        and bool(canonical_branch)
        and re.fullmatch(re.escape(canonical_branch) + r"(?:-v[0-9]+)?", candidate) is not None
    )


def resolve_archived_task_id(branch_suffix, archive_dir=None):
    """Resolve a PR branch suffix (task/<suffix>) to its archived task ID."""
    archive_dir = archive_dir or (ROOT / "ai-task-archive/tasks")
    exact_path = archive_dir / (branch_suffix + ".json")
    if exact_path.is_file() and exact_path.resolve() == exact_path:
        return branch_suffix
    match = re.fullmatch(r"(.+)-v[0-9]+", branch_suffix)
    if match:
        base_path = archive_dir / (match.group(1) + ".json")
        if base_path.is_file() and base_path.resolve() == base_path:
            return match.group(1)
    return branch_suffix


def candidates(previous, tip):
    """Scan in first-parent order and collect a maximal contiguous eligible dispatch batch."""
    if previous == tip:
        return []
    lineage = git("rev-list", "--first-parent", "--reverse", previous + ".." + tip).splitlines()
    require(lineage and git("rev-parse", lineage[0] + "^1") == previous, "nonlinear dev history")
    eligible = []
    for sha in lineage:
        paths = changed(sha)
        kinds = set(map(path_type, paths))
        if "dispatch" in kinds:
            if kinds <= {"dispatch", "native", "support"}:
                eligible.append(sha)
            elif eligible:
                break
            else:
                raise Hold("mixed scope " + sha)
        elif kinds.intersection({"native", "other-control"}):
            if eligible:
                break
            else:
                raise Hold("separate control change " + sha)
    return eligible


def candidate(previous, tip):
    """Return the latest commit in the next eligible first-parent dispatch batch."""
    selected = candidates(previous, tip)
    return selected[-1] if selected else None


def archived(task_id, sha, pr, head, archive, board, head_branch=None):
    task = archive["task"]
    generation = task["generation"]
    fact = board["terminal_facts"].get(task_id, {})
    require(archive["task_id"] == task["id"] == task_id and
            fact.get("status") == task["status"] == archive["terminal_status"] == "done" and
            fact.get("terminal_outcome") == task["terminal_outcome"] == archive["terminal_outcome"] == "completed"
            and fact.get("generation") == generation
            and not any(row["id"] == task_id for row in board["tasks"])
            and not task.get("waiting_for") and not task.get("review_decision_intent")
            and not task.get("operator_acceptance") and task.get("target_repo", "pantheon") == "pantheon",
            "task not completed or superseded")
    require(not any(b.get("task_id") == task_id and b.get("status") == "open"
                    for b in board.get("blockers", []) + archive.get("blockers", [])), "outstanding hold")
    receipt = task["integration_receipt"]
    require(receipt["task_generation"] == generation and receipt["source"] == "canonical_auto_integrator"
            and receipt["result"] == "landed" and receipt["repository"] == REPO
            and receipt["target_branch"] == "dev" and receipt["merge_commit_sha"] == sha
            and receipt["head_sha"] == head and receipt["pr"] == pr, "no matching canonical integration")
    delivery, bridge = task["delivery_binding"], task["github_review_bridge"]
    canonical = "task/" + task_id
    expected_branch = head_branch if head_branch is not None else delivery.get("head_branch")
    require(task_branch_matches(expected_branch, canonical), "review identity drift")
    for binding in (task["review_binding"], delivery, bridge):
        require(binding["head_sha"] == head and binding["head_branch"] == expected_branch
                and binding["base"] == "dev" and binding["pr"] == pr, "review identity drift")
    require(bridge["decision"] == "approve" and bridge["actor"] == task["reviewer"]
            and task["owner"].casefold() != task["reviewer"].casefold()
            and bridge["mode"] == "pull_request_review" and bridge.get("github_review_id")
            and bridge["repository"] == REPO and delivery["required_merge_method"] == "MERGE"
            and bridge["review_proof_ref"] == "refs/tags/pantheon-review/approve/" + head,
            "missing independent exact-head approval")
    return task


def checks(pr, task_id, sha, head, snapshot, protection, head_branch=None):
    canonical = "task/" + task_id
    ref_name = snapshot.get("headRefName")
    if head_branch is not None:
        branch_ok = task_branch_matches(head_branch, canonical) and ref_name == head_branch
    else:
        branch_ok = task_branch_matches(ref_name, canonical)
    require(snapshot["number"] == pr and snapshot["state"] == "MERGED" and snapshot.get("mergedAt")
            and snapshot["baseRefName"] == "dev" and branch_ok
            and snapshot["headRefOid"] == head and snapshot["mergeCommit"]["oid"] == sha
            and not any(label["name"] == "delivery:tooling" for label in snapshot["labels"]),
            "GitHub merge does not bind this independent review")
    required = set(protection["contexts"]) | {check["context"] for check in protection["checks"]}
    require(REVIEW in required and len(required) > 1, "missing dev protection")
    succeeded = set()
    for check in snapshot["statusCheckRollup"]:
        name = check.get("context") or check.get("name")
        result = check.get("conclusion") or check.get("state")
        if result == "SUCCESS":
            succeeded.add(name)
        else:
            require(result == "SKIPPED" and name not in required, "CI pending or unsuccessful")
    require(required <= succeeded, "required CI unavailable")
    return len(succeeded)


def verify_change(sha, active):
    sha = exact(sha)
    match = re.fullmatch(r"Merge pull request #(\d+) from ajoe734/task/([A-Za-z0-9][A-Za-z0-9_.-]*)",
                         git("show", "-s", "--format=%s", sha))
    require(match, "not a canonical task merge")
    pr, branch_suffix = int(match[1]), match[2]
    merge_branch = "task/" + branch_suffix
    task_id = resolve_archived_task_id(branch_suffix)
    require(task_branch_matches(merge_branch, "task/" + task_id), "review identity drift")
    parents = git("show", "-s", "--format=%P", sha).split()
    require(len(parents) == 2, "not an exact MERGE commit")
    head = exact(parents[1])
    task = archived(task_id, sha, pr, head, read(ROOT / "ai-task-archive/tasks" / (task_id + ".json")),
                    read(BOARD), head_branch=merge_branch)
    paths = changed(sha)
    allowed = {p.removeprefix("pantheon:") for p in task["artifacts"]}
    require(paths & ENTRYPOINTS and paths <= allowed and
            set(map(path_type, paths)) <= {"dispatch", "native", "support"}, "scope outside reviewed artifacts")
    manifest = task["delivery_binding"]["evidence_manifest"]
    require(manifest["path"] in paths and
            git("rev-parse", sha + ":" + manifest["path"]) == manifest["blob_sha"], "evidence mismatch")
    for path in paths:
        require(git("ls-tree", sha, "--", path) == git("ls-tree", head, "--", path),
                "merge differs from approved blobs")
    snapshot = json.loads(invoke("gh", "pr", "view", str(pr), "--repo", REPO, "--json",
                                 "number,state,mergedAt,baseRefName,headRefName,headRefOid,mergeCommit,labels,statusCheckRollup"))
    protection = json.loads(invoke("gh", "api", "repos/" + REPO + "/branches/dev/protection/required_status_checks"))
    count = checks(pr, task_id, sha, head, snapshot, protection, head_branch=merge_branch)
    proof = json.loads(invoke("/usr/bin/python3", "-B", str(active / "scripts/git/canonical_review_gate_ci.py"),
                              "--dry-run", "--repo", REPO, "--head-ref", merge_branch,
                              "--head-sha", head, "--delivery-class", "product"))
    require(proof["state"] == "success" and proof["context"] == REVIEW, "review proof revoked")
    return {"task": task_id, "head_branch": merge_branch, "pr": pr, "head": head, "merge": sha,
            "ci_success": count, "reviewer": task["reviewer"], "evidence_blob": manifest["blob_sha"]}


def verify_commits(commits, active):
    require(bool(commits), "no eligible dispatcher change")
    return [verify_change(commit, active) for commit in commits]


def verified_prefix(commits, active):
    """Verify contiguous path-eligible commits in order; stop before the first Hold after a verified prefix."""
    require(bool(commits), "no eligible dispatcher change")
    selected = []
    proofs = []
    first_error = None
    for commit in commits:
        try:
            proofs.append(verify_change(commit, active))
            selected.append(commit)
        except Hold as exc:
            first_error = exc
            break
    if not selected:
        raise first_error
    return selected, proofs


def age(stamp):
    return time.time() - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def paused():
    return any(p.exists() or p.is_symlink() for p in PAUSES)


def busy_workers(runtime):
    return sorted(
        run_id for run_id, worker in runtime["workers"].items()
        if worker.get("status") not in IDLE_WORKER_STATUSES
    )


def clear_worker_wait():
    path = STATE / "wait.json"
    if path.exists() or path.is_symlink():
        require(path.resolve() == path and path.is_file(), "missing or indirect " + path.name)
        path.unlink()


def wait_for_workers_or_drain(runtime, active_sha, candidate_sha, *, record=False):
    busy = busy_workers(runtime)
    if not busy:
        if record:
            clear_worker_wait()
        return {"mode": "idle", "busy_workers": 0, "waited_seconds": 0}
    wait_path = STATE / "wait.json"
    prior = None
    started_at = None
    if wait_path.exists() or wait_path.is_symlink():
        loaded = read(wait_path)
        stamp = loaded.get("started_at")
        if loaded.get("from") == active_sha and isinstance(stamp, str):
            try:
                if age(stamp) >= -30:
                    prior = loaded
                    started_at = stamp
            except ValueError:
                pass
    if started_at is None:
        started_at = now()
        elapsed = 0.0
        if record:
            save("wait.json", {
                "from": active_sha,
                "first_candidate": candidate_sha,
                "target": candidate_sha,
                "started_at": started_at,
                "limit_seconds": WORKER_WAIT_LIMIT_SECONDS,
            })
    else:
        if record and prior.get("target") != candidate_sha:
            save("wait.json", {
                "from": active_sha,
                "first_candidate": prior.get("first_candidate") or candidate_sha,
                "target": candidate_sha,
                "started_at": started_at,
                "limit_seconds": WORKER_WAIT_LIMIT_SECONDS,
            })
        elapsed = max(0.0, age(started_at))
    if elapsed < WORKER_WAIT_LIMIT_SECONDS:
        raise Hold(
            f"waiting for native workers to finish "
            f"({int(elapsed)}s/{WORKER_WAIT_LIMIT_SECONDS}s, {len(busy)} active)"
        )
    return {
        "mode": "native_drain",
        "busy_workers": len(busy),
        "waited_seconds": int(elapsed),
        "wait_started_at": started_at,
    }


def expected_runtime_identity(version):
    version = exact(version)
    return {"command_root": str(DEPLOY / "command-runtimes" / version), "source_sha": version}


def promotion_runtime(identity):
    if not isinstance(identity, dict):
        return {"command_root": "", "source_sha": ""}
    command_root = identity.get("command_root") or identity.get("root") or ""
    source_sha = identity.get("source_sha") or identity.get("head") or ""
    return {
        "command_root": command_root if isinstance(command_root, str) else "",
        "source_sha": source_sha if isinstance(source_sha, str) else "",
    }


def _valid_runtime_identity(identity):
    return (
        isinstance(identity, dict)
        and set(identity.keys()) == {"command_root", "source_sha"}
        and isinstance(identity["command_root"], str)
        and isinstance(identity["source_sha"], str)
        and re.fullmatch("[0-9a-f]{40}", identity["source_sha"]) is not None
        and identity["command_root"] == str(DEPLOY / "command-runtimes" / identity["source_sha"])
    )


def promotion_admission_allowed(runtime, identity):
    if not isinstance(runtime, dict):
        return False
    fence = runtime.get("promotion")
    if not isinstance(fence, dict) or not fence:
        return False
    phase = fence.get("phase")
    if phase not in TERMINAL_PROMOTION_PHASES:
        return False
    expected = promotion_runtime(identity)
    if not _valid_runtime_identity(expected):
        return False
    admitted = fence.get("admitted_runtime")
    if not _valid_runtime_identity(admitted) or admitted != expected:
        return False
    role_key = "incumbent" if phase == "rolled_back" else "candidate"
    if role_key in fence and fence.get(role_key) != admitted:
        return False
    return True


def promotion_receipts_consumed(runtime):
    if not isinstance(runtime, dict):
        return False
    fence = runtime.get("promotion")
    if not isinstance(fence, dict):
        return False
    if "receipts" not in fence:
        return True
    receipts = fence["receipts"]
    return isinstance(receipts, dict) and all(
        isinstance(receipt, dict) and receipt.get("status") == "consumed"
        for receipt in receipts.values()
    )


def require_promotion_admitted(runtime, identity=None, *, require_consumed_receipts=False):
    require(isinstance(runtime, dict), "wrong dev runtime binding")
    fence = runtime.get("promotion")
    require(isinstance(fence, dict) and bool(fence), "wrong dev runtime binding")
    require(fence.get("phase") in TERMINAL_PROMOTION_PHASES, "existing promotion")
    target = identity
    if target is None:
        sup = runtime.get("supervisor")
        health = sup.get("command_runtime_health") if isinstance(sup, dict) else None
        if isinstance(health, dict) and "runtime" in health:
            target = health["runtime"]
        else:
            admitted = fence.get("admitted_runtime")
            require(_valid_runtime_identity(admitted), "wrong dev runtime binding")
            target = admitted
    require(promotion_admission_allowed(runtime, target), "wrong dev runtime binding")
    if require_consumed_receipts:
        require(promotion_receipts_consumed(runtime), "unconsumed promotion drain receipts")
    return fence


def guards(runtime, active_sha=None, candidate_sha=None, *, record_wait=False, active_runtime=None):
    require(not paused(), "operator pause")
    expected_identity = (
        active_runtime
        if active_runtime is not None
        else (expected_runtime_identity(active_sha) if active_sha is not None else None)
    )
    require_promotion_admitted(runtime, expected_identity, require_consumed_receipts=True)
    until = runtime["watchdog"].get("safe_mode_until")
    require(not until or age(until) > 0, "watchdog safe mode")
    require(runtime["host_storage"]["low"] is False, "storage pressure")
    if active_sha is None:
        require(not busy_workers(runtime), "waiting for native workers to finish")
        return {"mode": "idle", "busy_workers": 0, "waited_seconds": 0}
    return wait_for_workers_or_drain(runtime, active_sha, candidate_sha, record=record_wait)


def healthy():
    cfg, runtime = read(LIVE), read(RUNTIME)
    sup = runtime["supervisor"]
    health = sup["command_runtime_health"]
    health_runtime = health["runtime"]
    require(isinstance(health_runtime, dict), "wrong dev runtime binding")
    version = exact(health_runtime.get("source_sha"))
    active_runtime = expected_runtime_identity(version)
    active = DEPLOY / "command-runtimes" / version
    python = DEPLOY / "runtime/supervisor-python" / version / "bin/python3"
    command = cfg["watchdog"]["supervisor_command"]
    script = str(active / ".orchestrator/supervisor.py")
    require(active.is_dir() and active.resolve() == active and
            health_runtime.get("command_root") == active_runtime["command_root"] and
            cfg["paths"]["state_file"] == str(RUNTIME) and cfg["paths"]["status_file"] == str(BOARD)
            and cfg["coordination"]["repositories"]["pantheon"]["local_path"] == str(STAGE)
            and cfg["coordination"]["repositories"]["execute_plans"]["local_path"] == str(HOME / "code/execute-plans"),
            "wrong dev runtime binding")
    require_promotion_admitted(runtime, active_runtime, require_consumed_receipts=False)
    pid = int((ROOT / ".orchestrator/supervisor.pid").read_text().strip())
    actual = (Path("/proc") / str(pid) / "cmdline").read_bytes().rstrip(b"\0").decode().split("\0")
    require(command[0] == str(python) and script in command and str(LIVE) in command
            and actual == command and sup["pid"] == pid and git("rev-parse", "HEAD", cwd=active) == version,
            "supervisor process mismatch")
    projection = sup["task_state_projection"]
    require(sup["lifecycle"] == "running"
            and not sup.get("last_loop_error") and health["healthy"] is True
            and projection["mode"] == "authoritative" and projection["ok"] is True
            and projection["caught_up"] is True and all(
                -30 <= age(t) <= cfg["supervisor"]["heartbeat_warn_after_seconds"]
                for t in (sup["last_heartbeat_at"], sup["last_successful_loop_at"],
                          health["checked_at"], projection["last_success_at"])),
            "native health or projection not current")
    require(invoke("systemctl", "--user", "is-active", "pantheon-supervisor-watchdog.timer") == "active"
            and str(active / "scripts/run-supervisor-watchdog.sh") in
            invoke("systemctl", "--user", "show", "pantheon-supervisor-watchdog.service", "-p", "ExecStart")
            and any((str(active / "scripts/run-auto-integrator.sh") in row
                     or ("cd " + str(active) + " &&" in row and "scripts/run-auto-integrator.sh" in row))
                    for row in invoke("crontab", "-l").splitlines() if not row.lstrip().startswith("#")),
            "watchdog or auto-integrator binding")
    return active, {"active": version, "pid": pid, "healthy": True,
                    "heartbeat": sup["last_heartbeat_at"], "canonical": projection["last_success_at"]}


def staging():
    require(STAGE.resolve() == STAGE and ROOT.resolve() == ROOT and STAGE != ROOT
            and (STAGE / ".git").is_dir() and not (STAGE / ".git").is_symlink()
            and git("rev-parse", "--show-toplevel") == str(STAGE)
            and git("branch", "--show-current") == "dev"
            and git("remote", "get-url", "origin").removesuffix(".git") in {
                "https://github.com/" + REPO, "git@github.com:" + REPO},
            "not the dedicated Pantheon dev checkout")


def tip():
    # Do not advance local branches or touch coordination and worker checkouts.
    resolved = git("ls-remote", "--exit-code", "origin", "refs/heads/dev").split()
    require(len(resolved) == 2 and resolved[1] == "refs/heads/dev", "missing origin/dev")
    return exact(resolved[0])


def plan():
    staging()
    active, data = healthy()
    require(not paused(), "operator pause")
    require(not (STATE / "hold.json").exists(), "prior attempt requires operator inspection")
    remote = tip()
    if subprocess.run(["git", "cat-file", "-e", remote + "^{commit}"], cwd=STAGE,
                      capture_output=True, timeout=15).returncode:
        git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
            "--refmap=", "origin", remote)
    eligible = candidates(active.name, remote)
    if not eligible:
        return active, dict(data, dev=remote, candidate=None, candidates=[])
    selected, _ = verified_prefix(eligible, active)
    return active, dict(data, dev=remote, candidate=selected[-1], candidates=selected)


def ready(active, sha, *, record_wait=False):
    current, _ = healthy()
    require(active == current and invoke("systemctl", "--user", "is-active", TIMER) == "active",
            "incumbent changed or timer disabled")
    require(AUTHORITY.is_file() and AUTHORITY.resolve() == AUTHORITY and
            AUTHORITY.stat().st_mode & 0o777 == 0o600, "native authority file unavailable")
    require(git("rev-parse", "HEAD") == active.name and not git("status", "--porcelain", "--untracked-files=all")
            and not any((STAGE / ".git" / p).exists() for p in
                        ("index.lock", "MERGE_HEAD", "REBASE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD")),
            "staging in use or changed")
    for path in git("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z",
                    active.name, sha).strip("\0").split("\0"):
        if path:
            dest = STAGE / path
            require(not dest.exists() and not dest.is_symlink() and dest.resolve() == dest,
                    "candidate path collision")
    runtime = read(RUNTIME)
    active_runtime = expected_runtime_identity(active.name)
    require(str(active) == active_runtime["command_root"], "wrong dev runtime binding")
    require(isinstance(runtime, dict), "wrong dev runtime binding")
    sup = runtime.get("supervisor")
    health = sup.get("command_runtime_health") if isinstance(sup, dict) else None
    health_runtime = health.get("runtime") if isinstance(health, dict) else None
    require(
        isinstance(health_runtime, dict)
        and health_runtime.get("command_root") == active_runtime["command_root"]
        and health_runtime.get("source_sha") == active_runtime["source_sha"],
        "wrong dev runtime binding",
    )
    require(health.get("healthy") is True, "native health or projection not current")
    return guards(runtime, active.name, sha, record_wait=record_wait, active_runtime=active_runtime)


def integration_clone(sha, parent=None):
    """Provide the native sync script's standalone checkout for an exact SHA.

    With SYNC_REF set to an object ID the script's create-only path tries
    refs/heads/<object ID>. Prepare the directory from dev instead. The native
    script still validates the checkout and all promotion prerequisites.
    """
    exact(sha)
    parent = parent or DEPLOY / "integration-runtimes/pantheon"
    require(parent.is_dir() and parent.resolve() == parent, "invalid integration parent")
    dest = parent / sha
    require(not dest.is_symlink(), "indirect integration destination")
    origin = git("config", "--get", "remote.origin.url")
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=parent, prefix=".dispatch-stage-") as directory:
            checkout = Path(directory) / "runtime"
            invoke("git", "clone", "--quiet", "--no-tags", "--no-local", "--no-checkout",
                   "--single-branch", "--branch", "dev", str(STAGE), str(checkout), timeout=900)
            git("remote", "set-url", "origin", origin, cwd=checkout)
            invoke("git", "fetch", "--quiet", "--no-tags", "origin",
                   "refs/heads/dev:refs/remotes/origin/dev", cwd=checkout, timeout=300)
            git("merge-base", "--is-ancestor", sha, "origin/dev", cwd=checkout)
            git("checkout", "--quiet", "--detach", sha, cwd=checkout)
            # Same no-replace publication as scripts/sync-dev-root.sh, on one filesystem.
            publish = ctypes.CDLL(None, use_errno=True).renameat2
            publish.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            require(publish(-100, os.fsencode(checkout), -100, os.fsencode(dest), 1) == 0,
                    "integration destination changed")
    require(dest.resolve() == dest and
            git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=dest) == str(dest / ".git")
            and git("rev-parse", "HEAD", cwd=dest) == sha and not git("branch", "--show-current", cwd=dest)
            and git("config", "--get", "remote.origin.url", cwd=dest) == origin
            and not git("status", "--porcelain", "--untracked-files=all", cwd=dest),
            "existing integration checkout is not pristine")


def native_switch(active, sha, env):
    # No external termination or retry of a partial promotion. Native admission owns rollback.
    script = active / "scripts/sync-dev-root.sh"
    for path in ("scripts/sync-dev-root.sh", "scripts/promote-supervisor-runtime.sh",
                 "scripts/promote_supervisor_runtime.py"):
        require(git("rev-parse", active.name + ":" + path) == git("rev-parse", sha + ":" + path)
                == git("hash-object", str(active / path)), "promotion tooling drift")
    ready(active, sha)
    with tempfile.TemporaryFile() as output:
        # The operator must inspect an interrupted invocation before a retry.
        save("hold.json", {"from": active.name, "target": sha, "phase": "native promotion requested"})
        proc = subprocess.run(["/bin/bash", str(script), str(STAGE), str(LIVE), str(ROOT), str(AUTHORITY)],
                              env=env, cwd=STAGE, stdout=output, stderr=subprocess.STDOUT)
        if proc.returncode:
            failure = {"from": active.name, "target": sha, "exit_code": proc.returncode}
            try:
                current, health = healthy()
                failure.update(health, incumbent_healthy=current == active)
            except Exception:
                failure["incumbent_healthy"] = False
            save("hold.json", failure)
            raise Hold(f"native promotion returned {proc.returncode}")


def promote(active, data, expected):
    sha = exact(expected)
    require(sha == data["candidate"], "candidate changed")
    batch = data.get("candidates") or [sha]
    require(batch[-1] == sha, "candidate changed")
    wait_info = ready(active, sha, record_wait=False)
    proofs = verify_commits(batch, active)
    integration_clone(sha)
    require(verify_commits(batch, active) == proofs, "approval changed while preparing")
    require(tip() == data["dev"], "dev advanced during verification")
    env = {key: os.environ[key] for key in ("HOME", "USER", "LANG", "PATH", "XDG_RUNTIME_DIR",
                                            "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK") if key in os.environ}
    env.update(SYNC_REF=sha, PANTHEON_DEPLOY_ROOT=str(DEPLOY), GIT_TERMINAL_PROMPT="0",
               PYTHONDONTWRITEBYTECODE="1")
    native_switch(active, sha, env)
    deadline = time.monotonic() + 600
    while True:
        try:
            after, health = healthy()
            break
        except Hold:
            if time.monotonic() >= deadline:
                raise
        except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
            # A new dispatcher leaves these records empty until its first loop. That is not a failed switch.
            if time.monotonic() >= deadline:
                raise Hold("replacement never reported its health: " + type(exc).__name__) from exc
        time.sleep(5)
    require(after.name == sha and health["pid"] != data["pid"] and git("rev-parse", "HEAD") == sha,
            "native replacement not confirmed")
    changed_entrypoints = set()
    for commit in batch:
        changed_entrypoints |= changed(commit) & ENTRYPOINTS
    for name in sorted(changed_entrypoints):
        require(git("hash-object", str(after / name)) == git("rev-parse", sha + ":" + name),
                "live dispatch source differs")
    receipt = dict(health, **proofs[-1], previous=active.name, drain_mode=wait_info["mode"], outcome="verified")
    if len(proofs) > 1:
        receipt["included_changes"] = proofs
    save("last-verified.json", receipt)
    (STATE / "hold.json").unlink()
    clear_worker_wait()
    return receipt


def run(args):
    if args.verify:
        staging()
        active, health = healthy()
        sha = exact(args.verify)
        git("merge-base", "--is-ancestor", sha, active.name)
        git("merge-base", "--is-ancestor", active.name, tip())
        return dict(health, **verify_change(sha, active), outcome="already active")
    active, data = plan()
    if args.promote:
        return promote(active, data, args.promote)
    if not data["candidate"]:
        if args.schedule:
            clear_worker_wait()
        return dict(data, outcome="no eligible dispatcher change")
    wait_info = ready(active, data["candidate"], record_wait=args.schedule)
    if args.schedule:
        invoke("systemctl", "--user", "start", "--no-block",
               "pantheon-native-activate@" + data["candidate"] + ".service")
        return dict(data, drain_mode=wait_info["mode"], outcome="requested gated validation")
    proofs = verify_commits(data.get("candidates") or [data["candidate"]], active)
    result = dict(data, **proofs[-1], drain_mode=wait_info["mode"], outcome="eligible")
    if len(proofs) > 1:
        result["included_changes"] = proofs
    return result


def main():
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--schedule", action="store_true")
    action.add_argument("--promote")
    action.add_argument("--verify")
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(STATE.resolve() == STATE and STATE.stat().st_uid == os.getuid(), "state binding")
    with (STATE / "coordinator.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if args.promote else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another dev validation or activation is active")
            return 0
        try:
            result = run(args)
        except Exception as exc:
            result = {"outcome": "held", "reason": str(exc) if isinstance(exc, Hold) else type(exc).__name__}
        if args.schedule or args.promote:
            save("activation.json" if args.promote else "status.json", result)
        print(json.dumps(result, sort_keys=True))
        return int(result["outcome"] == "held" and not args.schedule)


if __name__ == "__main__":
    raise SystemExit(main())
