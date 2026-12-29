"""Tests for scripts/ci_fast_checks.py and .github/workflows/pr-fast-ci.yml."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import ci_docs_only_change as docs
from scripts import ci_fast_checks as fast

ROOT = Path(__file__).resolve().parents[1]
PR_FAST_CI = ROOT / ".github" / "workflows" / "pr-fast-ci.yml"
BRANCH_CI = ROOT / ".github" / "workflows" / "branch-ci.yml"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-b", "dev", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "config", "user.email", "ci@example.invalid")
    _git(work, "config", "user.name", "CI")
    (work / "README.md").write_text("base\n", encoding="utf-8")
    (work / "app.py").write_text("x = 1\n", encoding="utf-8")
    wf_dir = work / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "branch-ci.yml").write_text(
        "name: Branch CI Gate\n"
        "jobs:\n"
        "  smoke:\n"
        "    name: Smoke acceptance\n"
        "    timeout-minutes: 55\n"
        "    steps:\n"
        "      - run: echo step-1\n",
        encoding="utf-8",
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "initial")
    _git(work, "push", "-u", "origin", "dev")
    return origin, work


def _load_yaml(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=fast.UniqueKeySafeLoader)  # noqa: S506


def test_fast_checks_accepts_valid_files_and_ignores_deleted(tmp_path: Path) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/OK-1")
    (work / "valid.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    (work / "valid.yml").write_text("a: 1\nb:\n  c: true\n", encoding="utf-8")
    (work / "valid.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (work / "valid.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    (work / "app.py").unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "valid changes")

    report = fast.run_fast_checks(root=work, base_ref="dev", head_sha="HEAD")
    assert report["ok"] is True, report
    assert report["errors"] == []
    assert report["counts"] == {"python": 1, "yaml": 1, "json": 1, "shell": 1, "skipped": 0}


@pytest.mark.parametrize(
    ("filename", "content", "expected_snippet"),
    [
        ("bad.py", "def broken(:\n    pass\n", "python syntax error"),
        ("dup.yml", "a: 1\na: 2\n", "duplicate key"),
        ("bad.json", "{not valid", "json error"),
        ("bad.sh", "if true; then\necho hi\n", "shell syntax error"),
    ],
)
def test_fast_checks_rejects_invalid_files(
    tmp_path: Path, filename: str, content: str, expected_snippet: str
) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/BAD-1")
    (work / filename).write_text(content, encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "bad change")

    report = fast.run_fast_checks(root=work, base_ref="dev", head_sha="HEAD")
    assert report["ok"] is False
    assert any(expected_snippet in err for err in report["errors"]), report


def test_prepare_dispatch_merge_merges_live_dev_and_matches_docs_classifier(tmp_path: Path) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/MERGE-1")
    (work / "docs").mkdir(parents=True, exist_ok=True)
    (work / "docs" / "note.md").write_text("hello\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "add doc")
    pr_head = _git(work, "rev-parse", "HEAD")

    # Advance dev on origin after the PR branched.
    _git(work, "checkout", "dev")
    (work / "from_dev.py").write_text("y = 2\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "dev advances")
    dev_tip = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")

    _git(work, "checkout", "--detach", pr_head)
    result = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr_head,
        pr_number="42",
        base_ref="dev",
        root=work,
    )
    assert result["merged"] is True
    assert result["parents"] == [dev_tip, pr_head]
    assert (work / "from_dev.py").is_file()
    assert (work / "docs" / "note.md").is_file()

    # The prepared two-parent merge commit matches the pull_request shape expected by docs-only.
    doc_check = docs.classify("pull_request", "HEAD", pr_head, work)
    assert doc_check["docs_only"] is True
    assert doc_check["files"] == ["docs/note.md"]


def test_prepare_dispatch_merge_fails_closed_on_head_mismatch_and_conflict(tmp_path: Path) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/CONFLICT-1")
    (work / "app.py").write_text("x = 100\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "pr edit")
    pr_head = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "dev")
    (work / "app.py").write_text("x = 200\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "dev conflicting edit")
    _git(work, "push", "origin", "dev")

    _git(work, "checkout", "--detach", pr_head)
    with pytest.raises(RuntimeError, match="checkout HEAD mismatch"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha="a" * 40,
            pr_number="99",
            base_ref="dev",
            root=work,
        )

    with pytest.raises(RuntimeError, match="failed to merge PR #99"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="99",
            base_ref="dev",
            root=work,
        )


def test_prepare_dispatch_merge_noops_for_non_pr_dispatch(tmp_path: Path) -> None:
    result = fast.prepare_dispatch_merge(
        event="push",
        expected_head_sha="a" * 40,
        pr_number="",
        base_ref="dev",
        root=tmp_path,
    )
    assert result["merged"] is False
    promote_result = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha="a" * 40,
        pr_number="",
        base_ref="dev",
        root=tmp_path,
    )
    assert promote_result["merged"] is False


def test_pr_fast_ci_workflow_contract_and_no_skipped_required_placeholders() -> None:
    wf = _load_yaml(PR_FAST_CI)
    triggers = wf.get("on") or wf.get(True)
    assert triggers == {"pull_request": {"branches": ["dev"]}}
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["cancel-in-progress"] is True

    job_names = {job.get("name") for job in wf["jobs"].values()}
    assert job_names == {"Commit trailers", "Runtime mirror guard", "PR fast checks"}
    # Counterexample guard: neither full-suite required check may exist in pr-fast-ci.yml
    # (a skipped job would look green to GitHub branch protection; a failing placeholder
    # would trigger auto_integrator.py's ci-red reopen loop).
    assert "Smoke acceptance" not in job_names
    assert "Service suites" not in job_names
    for job in wf["jobs"].values():
        assert "if" not in job
        assert int(job.get("timeout-minutes") or 0) <= 10


def test_prepare_dispatch_merge_pins_base_and_tree_across_mid_run_dev_advances(tmp_path: Path) -> None:
    origin, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/PIN-1")
    (work / "docs").mkdir(parents=True, exist_ok=True)
    (work / "docs" / "fixture-note.md").write_text("note\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "add fixture note")
    pr_head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-u", "origin", "task/PIN-1")

    def open_pr_loader(repo: str, pr_number: int) -> dict:
        assert repo == "ajoe734/pantheon"
        assert pr_number == 77
        return {
            "state": "open",
            "base": {"ref": "dev"},
            "head": {"ref": "task/PIN-1", "sha": pr_head},
        }

    # Pin job runs before dev advances (no reader yet -> docs_only=True).
    gh_out = tmp_path / "pin_output"
    _git(work, "checkout", "--detach", pr_head)
    pinned = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr_head,
        pr_number="77",
        base_ref="dev",
        ref_name="task/PIN-1",
        github_sha=pr_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        github_output=str(gh_out),
        root=work,
        pr_loader=open_pr_loader,
    )
    assert pinned["merged"] is True
    assert gh_out.read_text(encoding="utf-8") == (
        f"base_sha={pinned['base_sha']}\nmerge_tree={pinned['merge_tree']}\n"
    )

    # Advance origin/dev mid-run with reader.py referencing docs/fixture-note.md.
    advancer = tmp_path / "advancer"
    subprocess.run(["git", "clone", str(origin), str(advancer)], check=True, capture_output=True)
    _git(advancer, "config", "user.email", "ci@example.invalid")
    _git(advancer, "config", "user.name", "CI")
    (advancer / "reader.py").write_text("open('docs/fixture-note.md')\n", encoding="utf-8")
    _git(advancer, "add", "-A")
    _git(advancer, "commit", "-m", "add reader referencing fixture note")
    _git(advancer, "push", "origin", "dev")

    # Two independent downstream checkouts (simulating docs-only and smoke) MUST
    # build the exact same tree and classify identically (docs_only=True, no reader.py).
    trees: list[str] = []
    classifications: list[dict] = []
    for name in ("job_docs_only", "job_smoke"):
        job_dir = tmp_path / name
        subprocess.run(["git", "clone", str(origin), str(job_dir)], check=True, capture_output=True)
        _git(job_dir, "checkout", "--detach", pr_head)
        res = fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="77",
            base_ref="dev",
            pinned_base_sha=pinned["base_sha"],
            expected_merge_tree=pinned["merge_tree"],
            require_pinned_base=True,
            root=job_dir,
        )
        assert res["base_sha"] == pinned["base_sha"]
        assert res["merge_tree"] == pinned["merge_tree"]
        assert not (job_dir / "reader.py").exists()
        trees.append(res["merge_tree"])
        classifications.append(docs.classify("pull_request", "HEAD", pr_head, job_dir))

    assert trees == [pinned["merge_tree"], pinned["merge_tree"]]
    assert classifications[0]["docs_only"] is True
    assert classifications[1]["docs_only"] is True

    # Reverse case: pin AFTER reader.py landed on dev, then remove reader.py on origin/dev.
    pin2_dir = tmp_path / "pin2"
    subprocess.run(["git", "clone", str(origin), str(pin2_dir)], check=True, capture_output=True)
    _git(pin2_dir, "checkout", "--detach", pr_head)
    pinned2 = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr_head,
        pr_number="77",
        base_ref="dev",
        ref_name="task/PIN-1",
        github_sha=pr_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        root=pin2_dir,
        pr_loader=open_pr_loader,
    )
    (advancer / "reader.py").unlink()
    _git(advancer, "add", "-A")
    _git(advancer, "commit", "-m", "remove reader")
    _git(advancer, "push", "origin", "dev")

    after_dir = tmp_path / "job_after_remove"
    subprocess.run(["git", "clone", str(origin), str(after_dir)], check=True, capture_output=True)
    _git(after_dir, "checkout", "--detach", pr_head)
    res2 = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr_head,
        pr_number="77",
        base_ref="dev",
        pinned_base_sha=pinned2["base_sha"],
        expected_merge_tree=pinned2["merge_tree"],
        require_pinned_base=True,
        root=after_dir,
    )
    assert res2["merge_tree"] == pinned2["merge_tree"]
    assert (after_dir / "reader.py").is_file()
    assert docs.classify("pull_request", "HEAD", pr_head, after_dir)["docs_only"] is False


def test_prepare_dispatch_merge_rejects_wrong_base_pr_state_branch_head_and_tree(tmp_path: Path) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/BAD-PR")
    (work / "note.md").write_text("hi\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "note")
    pr_head = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "--detach", pr_head)

    for bad_base in ("other", "master", "feature/x"):
        with pytest.raises(ValueError, match="base_ref must be 'dev'"):
            fast.prepare_dispatch_merge(
                event="workflow_dispatch",
                expected_head_sha=pr_head,
                pr_number="12",
                base_ref=bad_base,
                root=work,
            )

    # Wrong PR state / base / head branch / head SHA
    bad_payloads = [
        ({"state": "closed", "base": {"ref": "dev"}, "head": {"ref": "task/BAD-PR", "sha": pr_head}}, "must be open"),
        ({"state": "open", "base": {"ref": "master"}, "head": {"ref": "task/BAD-PR", "sha": pr_head}}, "base ref mismatch"),
        ({"state": "open", "base": {"ref": "dev"}, "head": {"ref": "task/OTHER", "sha": pr_head}}, "head ref mismatch"),
        ({"state": "open", "base": {"ref": "dev"}, "head": {"ref": "task/BAD-PR", "sha": "0" * 40}}, "head SHA mismatch"),
    ]
    for payload, expected_err in bad_payloads:
        with pytest.raises(RuntimeError, match=expected_err):
            fast.prepare_dispatch_merge(
                event="workflow_dispatch",
                expected_head_sha=pr_head,
                pr_number="12",
                base_ref="dev",
                ref_name="task/BAD-PR",
                github_sha=pr_head,
                repo="ajoe734/pantheon",
                pin_base=True,
                root=work,
                pr_loader=lambda _r, _n, p=payload: p,
            )

    # Missing pinned_base_sha or mismatched merge tree must fail closed.
    with pytest.raises(ValueError, match="pinned_base_sha"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="12",
            base_ref="dev",
            require_pinned_base=True,
            expected_merge_tree="a" * 40,
            root=work,
        )

    base_sha = _git(work, "rev-parse", "origin/dev")
    with pytest.raises(RuntimeError, match="prepared merge tree mismatch"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="12",
            base_ref="dev",
            pinned_base_sha=base_sha,
            expected_merge_tree="f" * 40,
            require_pinned_base=True,
            root=work,
        )


def test_branch_ci_workflow_has_no_duplicate_keys_and_valid_dispatch_inputs() -> None:
    wf = _load_yaml(BRANCH_CI)
    triggers = wf.get("on") or wf.get(True)
    assert triggers["pull_request"]["branches"] == ["master"]
    assert triggers["push"]["branches"] == ["hotfix/**", "dev", "publish/**", "master"]
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"expected_head_sha", "promote_pr_number", "pr_number", "base_ref"}
    assert inputs["expected_head_sha"]["required"] is True
    for optional_name in ("promote_pr_number", "pr_number", "base_ref"):
        assert inputs[optional_name]["required"] is False

    # Pin job contract & all 12 downstream jobs consuming pinned base_sha/merge_tree.
    pin_job = wf["jobs"]["prepare-merge"]
    assert "if" not in pin_job
    assert "needs" not in pin_job
    assert pin_job["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert set(pin_job["outputs"]) == {"base_sha", "merge_tree", "persona_owner_contract_matched"}
    pin_step = next(s for s in pin_job["steps"] if s.get("id") == "pin")
    assert "--workflow-path .github/workflows/branch-ci.yml" in pin_step["run"]
    assert (
        "--persona-contract-workflow-path .github/workflows/persona-owner-contract.yml"
        in pin_step["run"]
    )
    downstream = [
        jid
        for jid in wf["jobs"]
        if jid not in {"prepare-merge", "service-suites", "persona-owner-contract", "publish-dispatch-status"}
    ]
    assert len(downstream) == 12
    for jid in downstream:
        job = wf["jobs"][jid]
        assert "prepare-merge" in (job.get("needs") or []), jid
        prep_step = next(s for s in job["steps"] if s.get("name") == "Prepare merged PR tree")
        for flag in ("--pinned-base-sha", "--expected-merge-tree", "--require-pinned-base"):
            assert flag in prep_step["run"], f"{jid} missing {flag}"

    assert wf["permissions"] == {"contents": "read"}
    status_job = wf["jobs"]["publish-dispatch-status"]
    assert status_job["permissions"] == {"statuses": "write"}
    assert status_job["needs"] == ["prepare-merge", "smoke", "service-suites"]
    for step in status_job["steps"]:
        assert "checkout" not in str(step.get("uses") or "").lower()

    caller = wf["jobs"]["persona-owner-contract"]
    assert caller["uses"] == "./.github/workflows/persona-owner-contract.yml"
    assert caller["needs"] == ["prepare-merge", "trailers", "generated-files"]
    assert set(caller["with"]) == {
        "expected_head_sha",
        "pr_number",
        "base_ref",
        "pinned_base_sha",
        "expected_merge_tree",
    }
    persona_wf = _load_yaml(ROOT / ".github" / "workflows" / "persona-owner-contract.yml")
    persona_prep = next(
        s for s in persona_wf["jobs"]["contract"]["steps"] if s.get("name") == "Prepare merged PR tree"
    )
    for flag in ("--require-pinned-base", "--workflow-path .github/workflows/persona-owner-contract.yml"):
        assert flag in persona_prep["run"]

    # Per-(PR, head) concurrency isolation & PR# run-name.
    assert "PR#{1}" in wf["run-name"]
    assert "format('pr-{0}-{1}', inputs.pr_number, inputs.expected_head_sha)" in wf["concurrency"]["group"]
    assert "format('{0}-{1}', github.event_name, github.ref)" in wf["concurrency"]["group"]
    assert "!(github.event_name == 'workflow_dispatch' && inputs.pr_number != '')" in wf["concurrency"]["cancel-in-progress"]


def test_prepare_dispatch_merge_blocks_when_dev_updates_branch_ci_workflow(tmp_path: Path) -> None:
    origin, work = _init_repo_with_origin(tmp_path)
    wf_rel = ".github/workflows/branch-ci.yml"

    # Task branch modifies only app.py.
    _git(work, "checkout", "-b", "task/WF-DRIFT-1")
    (work / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(work, "add", "app.py")
    _git(work, "commit", "-m", "update app only")
    pr_head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-u", "origin", "task/WF-DRIFT-1")

    # dev independently adds a regression step and tightens timeout 55 -> 50.
    advancer = tmp_path / "advancer"
    subprocess.run(["git", "clone", str(origin), str(advancer)], check=True, capture_output=True)
    _git(advancer, "config", "user.email", "ci@example.invalid")
    _git(advancer, "config", "user.name", "CI")
    updated_wf = (
        "name: Branch CI Gate\n"
        "jobs:\n"
        "  smoke:\n"
        "    name: Smoke acceptance\n"
        "    timeout-minutes: 50\n"
        "    steps:\n"
        "      - run: echo step-1\n"
        "      - run: echo new-regression\n"
    )
    (advancer / wf_rel).write_text(updated_wf, encoding="utf-8")
    _git(advancer, "add", wf_rel)
    _git(advancer, "commit", "-m", "dev updates smoke workflow")
    dev_tip = _git(advancer, "rev-parse", "HEAD")
    _git(advancer, "push", "origin", "dev")

    def open_pr_loader(head_sha: str, head_ref: str = "task/WF-DRIFT-1"):
        def _load(repo: str, pr_number: int) -> dict:
            assert repo == "ajoe734/pantheon"
            assert pr_number == 91
            return {
                "state": "open",
                "base": {"ref": "dev"},
                "head": {"ref": head_ref, "sha": head_sha},
            }
        return _load

    # Both pin_base and require_pinned_base must fail closed on workflow blob drift.
    _git(work, "checkout", "--detach", pr_head)
    with pytest.raises(RuntimeError, match=r"(?s)workflow drift.*branch-ci\.yml.*Refresh the PR branch"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="91",
            base_ref="dev",
            ref_name="task/WF-DRIFT-1",
            github_sha=pr_head,
            repo="ajoe734/pantheon",
            pin_base=True,
            root=work,
            pr_loader=open_pr_loader(pr_head),
        )

    # Compute the actual merge tree to prove even matching expected_merge_tree cannot bypass drift.
    _git(work, "fetch", "origin", "dev")
    _git(work, "checkout", "--detach", dev_tip)
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "probe merge", pr_head)
    actual_merge_tree = _git(work, "rev-parse", "HEAD^{tree}")
    _git(work, "checkout", "--detach", pr_head)
    with pytest.raises(RuntimeError, match="workflow drift"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="91",
            base_ref="dev",
            pinned_base_sha=dev_tip,
            expected_merge_tree=actual_merge_tree,
            require_pinned_base=True,
            root=work,
        )

    # Non-overlapping concurrent edits: PR and dev both edit different lines of branch-ci.yml.
    concurrent_dir = tmp_path / "concurrent"
    subprocess.run(["git", "clone", str(origin), str(concurrent_dir)], check=True, capture_output=True)
    _git(concurrent_dir, "config", "user.email", "ci@example.invalid")
    _git(concurrent_dir, "config", "user.name", "CI")
    base_before_dev = _git(concurrent_dir, "rev-parse", "HEAD~1")
    _git(concurrent_dir, "checkout", "-b", "task/WF-CONCURRENT-1", base_before_dev)
    pr_wf_text = "# pr comment\n" + (concurrent_dir / wf_rel).read_text(encoding="utf-8")
    (concurrent_dir / wf_rel).write_text(pr_wf_text, encoding="utf-8")
    _git(concurrent_dir, "add", wf_rel)
    _git(concurrent_dir, "commit", "-m", "pr prepends comment to workflow")
    concurrent_head = _git(concurrent_dir, "rev-parse", "HEAD")
    _git(concurrent_dir, "checkout", "--detach", concurrent_head)
    with pytest.raises(RuntimeError, match="workflow drift"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=concurrent_head,
            pr_number="91",
            base_ref="dev",
            ref_name="task/WF-CONCURRENT-1",
            github_sha=concurrent_head,
            repo="ajoe734/pantheon",
            pin_base=True,
            root=concurrent_dir,
            pr_loader=open_pr_loader(concurrent_head, "task/WF-CONCURRENT-1"),
        )

    # Missing workflow file and unsafe workflow_path fail closed.
    for bad_path in ("", "../branch-ci.yml", ".github/other/branch-ci.yml", ".github/workflows/ci.txt"):
        with pytest.raises(ValueError, match="unsafe workflow path"):
            fast.prepare_dispatch_merge(
                event="workflow_dispatch",
                expected_head_sha=pr_head,
                pr_number="91",
                base_ref="dev",
                workflow_path=bad_path,
                root=work,
            )
    _git(work, "checkout", "--detach", pr_head)
    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=pr_head,
            pr_number="91",
            base_ref="dev",
            ref_name="task/WF-DRIFT-1",
            github_sha=pr_head,
            repo="ajoe734/pantheon",
            pin_base=True,
            workflow_path=".github/workflows/nonexistent.yml",
            root=work,
            pr_loader=open_pr_loader(pr_head),
        )

    # Recovery path: refresh PR branch by merging origin/dev, push new head, and re-run.
    _git(work, "checkout", "task/WF-DRIFT-1")
    _git(work, "merge", "--no-ff", "--no-edit", "origin/dev")
    refreshed_head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "task/WF-DRIFT-1")
    _git(work, "checkout", "--detach", refreshed_head)
    expected_dev_blob = _git(work, "rev-parse", f"{dev_tip}:{wf_rel}")
    recovered = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=refreshed_head,
        pr_number="91",
        base_ref="dev",
        ref_name="task/WF-DRIFT-1",
        github_sha=refreshed_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        root=work,
        pr_loader=open_pr_loader(refreshed_head),
    )
    assert recovered["merged"] is True
    assert recovered["workflow_path"] == wf_rel
    assert recovered["workflow_blob"] == expected_dev_blob
    assert "timeout-minutes: 50" in (work / wf_rel).read_text(encoding="utf-8")
    assert "new-regression" in (work / wf_rel).read_text(encoding="utf-8")


def test_prepare_dispatch_merge_passes_when_dev_updates_only_non_workflow_files_and_when_pr_alone_edits_workflow(
    tmp_path: Path,
) -> None:
    origin, work = _init_repo_with_origin(tmp_path)
    wf_rel = ".github/workflows/branch-ci.yml"

    # Control 1: PR edits app.py; dev edits other.py, docs/guide.md, and another workflow file.
    _git(work, "checkout", "-b", "task/OTHER-1")
    (work / "app.py").write_text("x = 10\n", encoding="utf-8")
    _git(work, "add", "app.py")
    _git(work, "commit", "-m", "edit app")
    pr1_head = _git(work, "rev-parse", "HEAD")

    # Control 2: PR alone edits branch-ci.yml while dev edits only non-branch-ci files.
    _git(work, "checkout", "-b", "task/PR-WF-1", "dev")
    pr_wf_content = (work / wf_rel).read_text(encoding="utf-8") + "      - run: echo pr-step\n"
    (work / wf_rel).write_text(pr_wf_content, encoding="utf-8")
    _git(work, "add", wf_rel)
    _git(work, "commit", "-m", "pr edits branch-ci workflow")
    pr2_head = _git(work, "rev-parse", "HEAD")

    # Advance dev with unrelated files only.
    advancer = tmp_path / "advancer"
    subprocess.run(["git", "clone", str(origin), str(advancer)], check=True, capture_output=True)
    _git(advancer, "config", "user.email", "ci@example.invalid")
    _git(advancer, "config", "user.name", "CI")
    (advancer / "other.py").write_text("y = 99\n", encoding="utf-8")
    (advancer / "docs").mkdir(parents=True, exist_ok=True)
    (advancer / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    (advancer / ".github" / "workflows" / "other.yml").write_text("name: Other\n", encoding="utf-8")
    _git(advancer, "add", "-A")
    _git(advancer, "commit", "-m", "dev edits non-branch-ci files")
    _git(advancer, "push", "origin", "dev")

    def pr_loader_for(pr_num: int, head_ref: str, head_sha: str):
        def _load(_repo: str, num: int) -> dict:
            assert num == pr_num
            return {
                "state": "open",
                "base": {"ref": "dev"},
                "head": {"ref": head_ref, "sha": head_sha},
            }
        return _load

    # Control 1: pin_base + require_pinned_base succeed with identical merge_tree and workflow_blob.
    _git(work, "checkout", "--detach", pr1_head)
    pinned1 = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr1_head,
        pr_number="101",
        base_ref="dev",
        ref_name="task/OTHER-1",
        github_sha=pr1_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        root=work,
        pr_loader=pr_loader_for(101, "task/OTHER-1", pr1_head),
    )
    assert pinned1["merged"] is True
    assert (work / "app.py").read_text(encoding="utf-8") == "x = 10\n"
    assert (work / "other.py").read_text(encoding="utf-8") == "y = 99\n"

    _git(work, "checkout", "--detach", pr1_head)
    downstream1 = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr1_head,
        pr_number="101",
        base_ref="dev",
        pinned_base_sha=pinned1["base_sha"],
        expected_merge_tree=pinned1["merge_tree"],
        require_pinned_base=True,
        root=work,
    )
    assert downstream1["merge_tree"] == pinned1["merge_tree"]
    assert downstream1["workflow_blob"] == pinned1["workflow_blob"]

    # Control 2: PR alone edits branch-ci.yml -> head_blob == merged_blob, succeeds.
    _git(work, "checkout", "--detach", pr2_head)
    expected_pr2_blob = _git(work, "rev-parse", f"{pr2_head}:{wf_rel}")
    pinned2 = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr2_head,
        pr_number="102",
        base_ref="dev",
        ref_name="task/PR-WF-1",
        github_sha=pr2_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        root=work,
        pr_loader=pr_loader_for(102, "task/PR-WF-1", pr2_head),
    )
    assert pinned2["merged"] is True
    assert pinned2["workflow_blob"] == expected_pr2_blob
    assert (work / "other.py").read_text(encoding="utf-8") == "y = 99\n"


def test_unique_key_safe_loader_supports_compose_merges_overrides_and_tags() -> None:
    sample = (
        "x-base: &base\n"
        "  a: base-a\n"
        "  b: base-b\n"
        "x-extra: &extra\n"
        "  b: extra-b\n"
        "  c: extra-c\n"
        "x-parent: &parent\n"
        "  <<: *base\n"
        "  d: parent-d\n"
        "services:\n"
        "  single:\n"
        "    <<: *base\n"
        "    a: child-a\n"
        "  seq:\n"
        "    <<: [*base, *extra]\n"
        "    a: seq-a\n"
        "  nested:\n"
        "    <<: *parent\n"
        "    d: child-d\n"
        "  tagged:\n"
        "    ports: !override\n"
        "      - '8080:8080'\n"
        "    env: !override\n"
        "      <<: *base\n"
        "      a: override-a\n"
        "    scalar: !override foo\n"
        "    reset_list: !reset []\n"
        "    reset_map: !reset {}\n"
        "    reset_null: !reset null\n"
    )
    loaded = yaml.load(sample, Loader=fast.UniqueKeySafeLoader)  # noqa: S506
    assert loaded["services"]["single"] == {"a": "child-a", "b": "base-b"}
    assert loaded["services"]["seq"] == {"a": "seq-a", "b": "base-b", "c": "extra-c"}
    assert loaded["services"]["nested"] == {"a": "base-a", "b": "base-b", "d": "child-d"}
    assert loaded["services"]["tagged"]["ports"] == ["8080:8080"]
    assert loaded["services"]["tagged"]["env"] == {"a": "override-a", "b": "base-b"}
    assert loaded["services"]["tagged"]["scalar"] == "foo"
    assert loaded["services"]["tagged"]["reset_list"] == []
    assert loaded["services"]["tagged"]["reset_map"] == {}
    assert loaded["services"]["tagged"]["reset_null"] == "null"


def test_fast_checks_validates_all_yaml_documents_in_stream(tmp_path: Path) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", "task/MULTIDOC-1")
    (work / "valid_multi.yml").write_text("---\na: 1\n---\na: 2\nb: 3\n", encoding="utf-8")
    _git(work, "add", "valid_multi.yml")
    _git(work, "commit", "-m", "valid multi-doc yaml")
    report = fast.run_fast_checks(root=work, base_ref="dev", head_sha="HEAD")
    assert report["ok"] is True, report

    (work / "bad_multi.yml").write_text("---\na: 1\n---\nb: 1\nb: 2\n", encoding="utf-8")
    _git(work, "add", "bad_multi.yml")
    _git(work, "commit", "-m", "dup key in second yaml doc")
    bad_report = fast.run_fast_checks(root=work, base_ref="dev", head_sha="HEAD")
    assert bad_report["ok"] is False
    assert any("duplicate key" in err and "bad_multi.yml" in err for err in bad_report["errors"]), bad_report


@pytest.mark.parametrize(
    ("label", "content", "expected_snippet"),
    [
        (
            "explicit_dup_with_merge",
            "x-base: &base\n  a: 1\nchild:\n  <<: *base\n  b: 2\n  b: 3\n",
            "duplicate key",
        ),
        (
            "dup_inside_anchor",
            "x-base: &base\n  a: 1\n  a: 2\nchild:\n  <<: *base\n",
            "duplicate key",
        ),
        (
            "dup_merge_key",
            "x-a: &a\n  a: 1\nx-b: &b\n  b: 2\nchild:\n  <<: *a\n  <<: *b\n",
            "duplicate key '<<'",
        ),
        (
            "dup_inside_override_map",
            "svc:\n  env: !override\n    FOO: 1\n    FOO: 2\n",
            "duplicate key",
        ),
        (
            "dup_inside_override_seq_map",
            "svc:\n  items: !override\n    - name: a\n      name: b\n",
            "duplicate key",
        ),
        (
            "invalid_merge_scalar",
            "child:\n  <<: 123\n",
            "expected a mapping or list of mappings",
        ),
        (
            "invalid_merge_seq_item",
            "child:\n  <<: [123]\n",
            "expected a mapping for merging",
        ),
        (
            "unknown_tag",
            "foo: !bogus bar\n",
            "could not determine a constructor",
        ),
        (
            "unhashable_key",
            "[1, 2]: value\n",
            "unhashable key",
        ),
        (
            "bad_syntax",
            "a: [1, 2\n",
            "yaml error",
        ),
        (
            "undefined_alias",
            "child:\n  <<: *missing\n",
            "found undefined alias",
        ),
    ],
)
def test_fast_checks_rejects_invalid_compose_yaml_constructs(
    tmp_path: Path,
    label: str,
    content: str,
    expected_snippet: str,
) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "checkout", "-b", f"task/BAD-YAML-{label}")
    filename = f"{label}.yml"
    (work / filename).write_text(content, encoding="utf-8")
    _git(work, "add", filename)
    _git(work, "commit", "-m", f"add invalid yaml {label}")

    report = fast.run_fast_checks(root=work, base_ref="dev", head_sha="HEAD")
    assert report["ok"] is False, report
    assert any(expected_snippet in err for err in report["errors"]), report


def test_fast_checks_cli_accepts_comment_only_edits_on_all_six_compose_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    compose_files = [
        "docker-compose.yml",
        "docker-compose.exec.yml",
        "deploy/production/docker-compose.prod-control.yml",
        "deploy/staging/docker-compose.staging.yml",
        "docker-compose.control.yml",
        "docker-compose.staging-full.yml",
    ]
    _, work = _init_repo_with_origin(tmp_path)
    for rel in compose_files:
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
    _git(work, "add", *compose_files)
    _git(work, "commit", "-m", "add compose files")
    dev_tip = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")

    _git(work, "checkout", "-b", "task/COMPOSE-COMMENTS")
    for rel in compose_files:
        dest = work / rel
        dest.write_text(
            dest.read_text(encoding="utf-8") + "\n# fast-check regression comment\n",
            encoding="utf-8",
        )
    _git(work, "add", *compose_files)
    _git(work, "commit", "-m", "append comment to compose files")
    pr_head = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "--detach", dev_tip)
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "synthetic pr merge", pr_head)

    exit_code = fast.main(
        [
            "check",
            "--repo-root",
            str(work),
            "--head-sha",
            "HEAD",
            "--pr-head-sha",
            pr_head,
            "--base-ref",
            "dev",
        ]
    )
    out = capsys.readouterr().out
    report = json.loads(out)
    assert exit_code == 0, report
    assert report["ok"] is True, report
    assert report["errors"] == []
    assert report["counts"] == {"python": 0, "yaml": 6, "json": 0, "shell": 0, "skipped": 0}
    assert set(report["checked_files"]) == set(compose_files)


def test_fast_checks_cli_handles_non_ascii_and_quoted_paths_with_quotepath_true(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, work = _init_repo_with_origin(tmp_path)
    _git(work, "config", "core.quotepath", "true")

    obsolete_path = work / "scripts" / "舊檔.py"
    obsolete_path.parent.mkdir(parents=True, exist_ok=True)
    obsolete_path.write_text("VALUE = 1\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "add obsolete non-ascii file")
    dev_tip = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")

    # Invalid non-ASCII Python file in a two-parent merge commit must fail CLI.
    _git(work, "checkout", "-b", "task/UNICODE-BAD", dev_tip)
    bad_rel = "scripts/測試.py"
    (work / bad_rel).write_text("def broken(:\n    pass\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "add broken non-ascii python")
    bad_pr_head = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "--detach", dev_tip)
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "merge broken unicode pr", bad_pr_head)

    bad_exit = fast.main(
        [
            "check",
            "--repo-root",
            str(work),
            "--head-sha",
            "HEAD",
            "--pr-head-sha",
            bad_pr_head,
            "--base-ref",
            "dev",
        ]
    )
    bad_report = json.loads(capsys.readouterr().out)
    assert bad_exit == 1, bad_report
    assert bad_report["ok"] is False
    assert bad_report["checked_files"] == [bad_rel]
    assert bad_report["counts"] == {"python": 1, "yaml": 0, "json": 0, "shell": 0, "skipped": 0}
    assert any("python syntax error" in err and bad_rel in err for err in bad_report["errors"]), bad_report

    # Valid non-ASCII, Compose YAML, and quoted/spaced paths + deleted non-ASCII file.
    _git(work, "checkout", "-b", "task/UNICODE-OK", dev_tip)
    ok_py = "scripts/測試.py"
    ok_yml = "configs/設定.yml"
    ok_quoted = 'scripts/my "quoted" test.py'
    (work / ok_py).write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    (work / ok_yml).parent.mkdir(parents=True, exist_ok=True)
    (work / ok_yml).write_text(
        "x-base: &base\n"
        "  a: 1\n"
        "svc:\n"
        "  <<: *base\n"
        "  ports: !override\n"
        "    - '8080:8080'\n",
        encoding="utf-8",
    )
    (work / ok_quoted).write_text("X = 'ok'\n", encoding="utf-8")
    (work / "scripts" / "舊檔.py").unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "add valid unicode and quoted files")
    ok_pr_head = _git(work, "rev-parse", "HEAD")

    _git(work, "checkout", "--detach", dev_tip)
    _git(work, "merge", "--no-ff", "--no-edit", "-m", "merge valid unicode pr", ok_pr_head)

    ok_exit = fast.main(
        [
            "check",
            "--repo-root",
            str(work),
            "--head-sha",
            "HEAD",
            "--pr-head-sha",
            ok_pr_head,
            "--base-ref",
            "dev",
        ]
    )
    ok_report = json.loads(capsys.readouterr().out)
    assert ok_exit == 0, ok_report
    assert ok_report["ok"] is True
    assert ok_report["errors"] == []
    assert ok_report["counts"] == {"python": 2, "yaml": 1, "json": 0, "shell": 0, "skipped": 0}
    assert set(ok_report["checked_files"]) == {ok_py, ok_yml, ok_quoted}


def test_persona_owner_contract_39_path_equivalence() -> None:
    expected_39 = (
        "services/persona/**",
        "services/capital/**",
        "services/deployment/**",
        "services/governance/**",
        "services/registry/**",
        "services/runtime-manager/**",
        "services/control-plane/governance/**",
        "services/service_token_file.py",
        "services/dev-paper-principal-issuer/**",
        "scripts/*dev_paper_principal*.py",
        "scripts/test_governance_runtime_image.py",
        "scripts/test_dev_deployment_tenant.py",
        "scripts/dev_release_artifacts.py",
        "scripts/test_dev_release_artifacts.py",
        "scripts/dev_release_artifact_driver.py",
        "scripts/test_dev_release_artifact_driver.py",
        "scripts/capture_dev_artifact_baseline.py",
        "scripts/test_capture_dev_artifact_baseline.py",
        "scripts/dev_candidate_receipt.py",
        "scripts/test_dev_candidate_receipt.py",
        "scripts/dev_remote_guarded_exec.py",
        "scripts/dev_remote_watchdog.py",
        "scripts/test_dev_remote_guarded_exec.py",
        "scripts/fetch_dev_artifact_evidence.py",
        "scripts/test_fetch_dev_artifact_evidence.py",
        "scripts/dev_artifact_compensation_evidence.py",
        "scripts/compensate_cross_repo_release.sh",
        "scripts/test_dev_artifact_compensation_evidence.py",
        "scripts/test_deploy_nonprod_artifact_restore.py",
        "scripts/test_nonprod_dev_artifact_workflow.py",
        "scripts/run_dev_paper_baseline_with_diagnostics.sh",
        "scripts/test_dev_paper_release_stimulus.py",
        "docker-compose.yml",
        "docker-compose.control.yml",
        "scripts/deploy_nonprod_vm.sh",
        ".github/workflows/nonprod-deploy.yml",
        "services/control-plane/bff/**",
        "tests/persona_capital_write_owner/**",
        ".github/workflows/persona-owner-contract.yml",
    )
    assert len(expected_39) == 39
    assert len(fast.PERSONA_OWNER_CONTRACT_PATHS) == 39
    assert fast.PERSONA_OWNER_CONTRACT_PATHS == expected_39

    # Positive hit for every single one of the 39 patterns.
    for pat in expected_39:
        if pat.endswith("/**"):
            base_dir = pat[:-3]
            samples = [f"{base_dir}/a.py", f"{base_dir}/sub/b.py", f"{base_dir}/.dotfile"]
        elif pat == "scripts/*dev_paper_principal*.py":
            samples = [
                "scripts/issue_dev_paper_principals.py",
                "scripts/dev_paper_principal_helper.py",
                "scripts/dev_paper_principal.py",
            ]
        else:
            samples = [pat, f"./{pat}"]
        for sample in samples:
            expected_norm = sample.removeprefix("./")
            assert fast.match_persona_owner_contract_paths([sample]) == [expected_norm], (
                f"expected pattern {pat!r} to match {sample!r}"
            )

    # Negative misses proving '*' does not cross '/' and prefixes require '/'.
    misses = [
        "services/persona-evaluator-agent/test_persona_evaluator_agent.py",
        "services/persona_other/x.py",
        "services/capital2/x.py",
        "services/deployment_extra/x.py",
        "services/control-plane/governance_extra/x.py",
        "services/control-plane/bff_extra/x.py",
        "scripts/subdir/issue_dev_paper_principal.py",
        "scripts/dev_paper_principal.sh",
        "docs/guide.md",
        "services/search/main.py",
        "docker-compose.yml.bak",
        "scripts/deploy_nonprod_vm.sh.bak",
        "tests/persona_capital_write_owner_extra/x.py",
        ".github/workflows/pr-fast-ci.yml",
    ]
    assert fast.match_persona_owner_contract_paths(misses) == []


def test_prepare_dispatch_merge_persona_contract_match_and_drift(tmp_path: Path) -> None:
    origin, work = _init_repo_with_origin(tmp_path)
    persona_wf_rel = ".github/workflows/persona-owner-contract.yml"
    persona_wf = work / persona_wf_rel
    persona_wf_v1 = (
        "name: Persona Owner Contract\n"
        "jobs:\n"
        "  contract:\n"
        "    steps:\n"
        "      - name: Fetch immutable lease controller for compensation fixtures\n"
        "        run: |\n"
        "          git fetch --no-tags --depth=1 origin 40b2926c4ef34a780e0cd4ff761de9966fdc1829\n"
        "          git cat-file -e 40b2926c4ef34a780e0cd4ff761de9966fdc1829^{commit}\n"
    )
    persona_wf.write_text(persona_wf_v1, encoding="utf-8")
    (work / "services" / "persona").mkdir(parents=True, exist_ok=True)
    (work / "services" / "persona" / "old.py").write_text("X = 1\n", encoding="utf-8")
    (work / "services" / "persona" / "keep.py").write_text("K = 1\n", encoding="utf-8")
    (work / "docs").mkdir(parents=True, exist_ok=True)
    (work / "docs" / "note.md").write_text("v1\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "seed persona contract fixture")
    seed_dev = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")

    def _loader(pr_num: int, head_ref: str, head_sha: str):
        def _load(repo: str, num: int) -> dict:
            assert repo == "ajoe734/pantheon"
            assert num == pr_num
            return {
                "state": "open",
                "base": {"ref": "dev"},
                "head": {"ref": head_ref, "sha": head_sha},
            }

        return _load

    # Advance dev with a persona file change to prove PR diff ignores unrelated dev advances.
    advancer = tmp_path / "advancer_persona"
    subprocess.run(["git", "clone", str(origin), str(advancer)], check=True, capture_output=True)
    _git(advancer, "config", "user.email", "ci@example.invalid")
    _git(advancer, "config", "user.name", "CI")
    (advancer / "services" / "persona" / "dev_only.py").write_text("D = 1\n", encoding="utf-8")
    _git(advancer, "add", "services/persona/dev_only.py")
    _git(advancer, "commit", "-m", "dev advances persona")
    dev_with_persona = _git(advancer, "rev-parse", "HEAD")
    _git(advancer, "push", "origin", "dev")

    out_file = tmp_path / "gh_output.txt"

    # Case 1: Unmatched PR touching only docs/note.md -> matched=False even though dev touched persona.
    _git(work, "checkout", "-b", "task/MISS-DOC", seed_dev)
    (work / "docs" / "note.md").write_text("v2\n", encoding="utf-8")
    _git(work, "add", "docs/note.md")
    _git(work, "commit", "-m", "doc only change")
    miss_head = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "--detach", miss_head)
    out_file.write_text("", encoding="utf-8")
    miss_res = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=miss_head,
        pr_number="101",
        base_ref="dev",
        ref_name="task/MISS-DOC",
        github_sha=miss_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        persona_contract_workflow_path=persona_wf_rel,
        github_output=str(out_file),
        root=work,
        pr_loader=_loader(101, "task/MISS-DOC", miss_head),
    )
    assert miss_res["base_sha"] == dev_with_persona
    assert miss_res["persona_owner_contract_matched"] is False
    assert miss_res["persona_owner_contract_matched_paths"] == []
    assert "persona_owner_contract_matched=false" in out_file.read_text(encoding="utf-8").splitlines()

    # Case 2: Matched PRs across add, modify, delete, rename-from-matched, rename-to-matched.
    cases = [
        ("add", lambda r: (r / "services" / "capital" / "new.py").parent.mkdir(parents=True, exist_ok=True) or (r / "services" / "capital" / "new.py").write_text("A=1\n", encoding="utf-8"), ["services/capital/new.py"]),
        ("modify", lambda r: (r / "services" / "persona" / "old.py").write_text("X = 2\n", encoding="utf-8"), ["services/persona/old.py"]),
        ("delete", lambda r: (r / "services" / "persona" / "old.py").unlink(), ["services/persona/old.py"]),
        ("rename_from", lambda r: (r / "services" / "persona" / "old.py").rename(r / "docs" / "moved.py"), ["services/persona/old.py"]),
        ("rename_to", lambda r: (r / "docs" / "note.md").rename(r / "services" / "persona" / "moved.md"), ["services/persona/moved.md"]),
    ]
    for label, mutate, expected_paths in cases:
        branch = f"task/HIT-{label}"
        _git(work, "checkout", "-b", branch, seed_dev)
        mutate(work)
        _git(work, "add", "-A")
        _git(work, "commit", "-m", f"hit {label}")
        hit_head = _git(work, "rev-parse", "HEAD")
        _git(work, "checkout", "--detach", hit_head)
        out_file.write_text("", encoding="utf-8")
        res = fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=hit_head,
            pr_number="102",
            base_ref="dev",
            ref_name=branch,
            github_sha=hit_head,
            repo="ajoe734/pantheon",
            pin_base=True,
            persona_contract_workflow_path=persona_wf_rel,
            github_output=str(out_file),
            root=work,
            pr_loader=_loader(102, branch, hit_head),
        )
        assert res["persona_owner_contract_matched"] is True, label
        assert res["persona_owner_contract_matched_paths"] == expected_paths, label
        assert "persona_owner_contract_matched=true" in out_file.read_text(encoding="utf-8").splitlines()

    # Case 3: Simulate #9417 updating controller pin on dev -> drift fails matched PR, passes unmatched PR.
    persona_wf_v2 = persona_wf_v1.replace(
        "40b2926c4ef34a780e0cd4ff761de9966fdc1829",
        "6619ff9c08273afc72fbf1984106b488ba9b2741",
    )
    (advancer / persona_wf_rel).write_text(persona_wf_v2, encoding="utf-8")
    _git(advancer, "add", persona_wf_rel)
    _git(advancer, "commit", "-m", "dev bumps controller pin (#9417 simulation)")
    _git(advancer, "push", "origin", "dev")

    _git(work, "checkout", "--detach", miss_head)
    unmatched_after_pin = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=miss_head,
        pr_number="101",
        base_ref="dev",
        ref_name="task/MISS-DOC",
        github_sha=miss_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        persona_contract_workflow_path=persona_wf_rel,
        root=work,
        pr_loader=_loader(101, "task/MISS-DOC", miss_head),
    )
    assert unmatched_after_pin["persona_owner_contract_matched"] is False

    _git(work, "checkout", "--detach", "task/HIT-modify")
    hit_mod_head = _git(work, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError, match=r"(?s)workflow drift.*persona-owner-contract\.yml"):
        fast.prepare_dispatch_merge(
            event="workflow_dispatch",
            expected_head_sha=hit_mod_head,
            pr_number="102",
            base_ref="dev",
            ref_name="task/HIT-modify",
            github_sha=hit_mod_head,
            repo="ajoe734/pantheon",
            pin_base=True,
            persona_contract_workflow_path=persona_wf_rel,
            root=work,
            pr_loader=_loader(102, "task/HIT-modify", hit_mod_head),
        )


def test_persona_owner_contract_workflow_call_and_manual_dispatch(tmp_path: Path) -> None:
    origin, work = _init_repo_with_origin(tmp_path)
    persona_wf_rel = ".github/workflows/persona-owner-contract.yml"
    (work / persona_wf_rel).write_text("name: Persona Owner Contract\n", encoding="utf-8")
    (work / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "ci_fast_checks.py", work / "scripts" / "ci_fast_checks.py")
    (work / "services" / "persona").mkdir(parents=True, exist_ok=True)
    (work / "services" / "persona" / "svc.py").write_text("V = 1\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "seed repo")
    dev_tip = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "origin", "dev")

    _git(work, "checkout", "-b", "task/CALL-TEST", dev_tip)
    (work / "services" / "persona" / "svc.py").write_text("V = 2\n", encoding="utf-8")
    _git(work, "add", "services/persona/svc.py")
    _git(work, "commit", "-m", "update persona svc")
    pr_head = _git(work, "rev-parse", "HEAD")

    # workflow_call requires pr_number and expected_head_sha.
    with pytest.raises(ValueError, match="pr_number is required for workflow_call"):
        fast.prepare_dispatch_merge(
            event="workflow_call", expected_head_sha=pr_head, pr_number="", root=work
        )
    with pytest.raises(ValueError, match="expected_head_sha is required for workflow_call"):
        fast.prepare_dispatch_merge(
            event="workflow_call", expected_head_sha="", pr_number="55", root=work
        )

    # Pin via branch-ci prepare-merge, then replay workflow_call with exact pinned base/tree.
    def _loader(_repo: str, num: int) -> dict:
        assert num == 55
        return {"state": "open", "base": {"ref": "dev"}, "head": {"ref": "task/CALL-TEST", "sha": pr_head}}

    _git(work, "checkout", "--detach", pr_head)
    pinned = fast.prepare_dispatch_merge(
        event="workflow_dispatch",
        expected_head_sha=pr_head,
        pr_number="55",
        base_ref="dev",
        ref_name="task/CALL-TEST",
        github_sha=pr_head,
        repo="ajoe734/pantheon",
        pin_base=True,
        persona_contract_workflow_path=persona_wf_rel,
        root=work,
        pr_loader=_loader,
    )
    assert pinned["persona_owner_contract_matched"] is True

    _git(work, "checkout", "--detach", pr_head)
    called = fast.prepare_dispatch_merge(
        event="workflow_call",
        expected_head_sha=pr_head,
        pr_number="55",
        base_ref="dev",
        github_sha=pr_head,
        pinned_base_sha=pinned["base_sha"],
        expected_merge_tree=pinned["merge_tree"],
        require_pinned_base=True,
        workflow_path=persona_wf_rel,
        root=work,
    )
    assert called["merged"] is True
    assert called["merge_tree"] == pinned["merge_tree"]

    # Manual workflow_dispatch with no PR inputs is a no-op (keeps plain branch runs working).
    manual_noop = fast.prepare_dispatch_merge(
        event="workflow_dispatch", expected_head_sha="", pr_number="", root=work
    )
    assert manual_noop == {"merged": False, "reason": "not a PR workflow_dispatch"}

    # Mismatched expected_merge_tree fails closed on workflow_call.
    _git(work, "checkout", "--detach", pr_head)
    with pytest.raises(RuntimeError, match="prepared merge tree mismatch"):
        fast.prepare_dispatch_merge(
            event="workflow_call",
            expected_head_sha=pr_head,
            pr_number="55",
            base_ref="dev",
            github_sha=pr_head,
            pinned_base_sha=pinned["base_sha"],
            expected_merge_tree="0" * 40,
            require_pinned_base=True,
            workflow_path=persona_wf_rel,
            root=work,
        )

    # Replay the actual bash script in persona-owner-contract.yml 'Prepare merged PR tree'.
    wf_doc = _load_yaml(ROOT / persona_wf_rel)
    prep_step = next(
        s for s in wf_doc["jobs"]["contract"]["steps"] if s.get("name") == "Prepare merged PR tree"
    )
    py_bin_dir = str(Path(sys.executable).parent)

    def _run_step(**env_overrides: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = py_bin_dir + os.pathsep + env.get("PATH", "")
        env.update(
            GH_TOKEN="",
            REPO="ajoe734/pantheon",
            EVENT="workflow_dispatch",
            EXPECTED_HEAD_SHA="",
            PR_NUMBER="",
            BASE_REF="dev",
            PINNED_BASE_SHA="",
            EXPECTED_MERGE_TREE="",
            REF_NAME="task/CALL-TEST",
            HEAD_SHA=pr_head,
        )
        env.update(env_overrides)
        return subprocess.run(
            ["bash", "-eu", "-c", prep_step["run"]],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    _git(work, "checkout", "--detach", pr_head)
    r_call = _run_step(
        EVENT="workflow_call",
        EXPECTED_HEAD_SHA=pr_head,
        PR_NUMBER="55",
        PINNED_BASE_SHA=pinned["base_sha"],
        EXPECTED_MERGE_TREE=pinned["merge_tree"],
    )
    assert r_call.returncode == 0, r_call.stderr

    # GitHub Actions may pass the caller's event_name ('workflow_dispatch') into a
    # reusable workflow; pinned_base_sha / expected_merge_tree still force the
    # --require-pinned-base workflow_call path without calling gh api.
    _git(work, "checkout", "--detach", pr_head)
    r_call_as_dispatch = _run_step(
        EVENT="workflow_dispatch",
        EXPECTED_HEAD_SHA=pr_head,
        PR_NUMBER="55",
        PINNED_BASE_SHA=pinned["base_sha"],
        EXPECTED_MERGE_TREE=pinned["merge_tree"],
    )
    assert r_call_as_dispatch.returncode == 0, r_call_as_dispatch.stderr

    # Pinned base without expected_merge_tree must fail closed.
    _git(work, "checkout", "--detach", pr_head)
    r_call_missing_tree = _run_step(
        EVENT="workflow_dispatch",
        EXPECTED_HEAD_SHA=pr_head,
        PR_NUMBER="55",
        PINNED_BASE_SHA=pinned["base_sha"],
        EXPECTED_MERGE_TREE="",
    )
    assert r_call_missing_tree.returncode != 0

    _git(work, "checkout", "--detach", pr_head)
    r_manual_empty = _run_step(EVENT="workflow_dispatch")
    assert r_manual_empty.returncode == 0, r_manual_empty.stderr
    assert "without PR inputs" in r_manual_empty.stdout

    r_manual_sha_ok = _run_step(EVENT="workflow_dispatch", EXPECTED_HEAD_SHA=pr_head)
    assert r_manual_sha_ok.returncode == 0, r_manual_sha_ok.stderr

    r_manual_sha_bad = _run_step(EVENT="workflow_dispatch", EXPECTED_HEAD_SHA="a" * 40)
    assert r_manual_sha_bad.returncode != 0
