"""Tests for scripts/ci_fast_checks.py and .github/workflows/pr-fast-ci.yml."""
from __future__ import annotations

import json
import subprocess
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
