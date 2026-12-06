#!/usr/bin/env python3
"""Decide whether a pull request changes only markdown that no check reads.

Branch CI Gate and Pantheon Stage 0 CI skip their test jobs when this answers
true (CI-DOCS-ONLY-PR-SKIP-HEAVY-20261201). On 2026-12-01 about half of the
pull-request runner time went to markdown-only pull requests, mostly problem
register rows, each running the whole suite while every job of the account
waited for one of its 20 concurrent hosted runners.

Only pull requests qualify. Pushes (dev keeps its full post-merge run),
dispatches and schedules always run everything, and any doubt answers false.
A pull request qualifies when its checkout is the merge commit whose second
parent is the pull request head, and every file the merge adds to the base is:

- added or modified, never removed or renamed, and named ``*.md``;
- a top-level markdown file, or under ``docs/`` or
  ``.orchestrator/review-evidence/``, but not under ``docs/research/notes/``
  (the strategy-spec distiller reads every note there) and not inside a
  ``fixtures``, ``tests`` or ``testdata`` directory;
- named by no tracked non-markdown file, by repository path or by file name.
  These only record paths and are not searched:
  ``docs/deployment/evidence/`` (delivery records),
  ``docs/02-architecture/component-boundary.yaml`` (ownership patterns), and
  this classifier and its tests, which name paths as examples and build
  throwaway repositories instead of opening repository files.
  DATA_ONLY_MENTIONS lists reviewed mentions that are data, not reads.

A changed file named by a test, a script, a workflow or a JSON or YAML file
that code reads keeps the full suite, so such a pull request runs it.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MAX_FILES = 300
ELIGIBLE_PREFIXES = ("docs/", ".orchestrator/review-evidence/")
EXCLUDED_PREFIXES = ("docs/research/notes/",)
EXCLUDED_DIR_NAMES = frozenset({"fixtures", "tests", "testdata"})
IGNORED_MENTION_PATHSPECS = (
    ":(exclude)*.md",
    ":(exclude)docs/deployment/evidence/**",
    ":(exclude)docs/02-architecture/component-boundary.yaml",
    # Searching these found the register named in the classifier's own
    # examples, so every register pull request ran the whole suite.
    ":(exclude)scripts/ci_docs_only_change.py",
    ":(exclude)scripts/test_ci_docs_only_change.py",
)
# (changed markdown path, mentioning file) -> why the mention is not a read.
DATA_ONLY_MENTIONS = {
    ("docs/operations/problem-register.md", "scripts/test_auto_deploy_dev_pair.py"):
        "compare-API fixture file names and is_non_build_input cases; never opened",
    ("docs/operations/problem-register.md", "scripts/git/test_task_review_merge_gate.py"):
        "a recorded handoff note in an audit-event fixture names the register; never opened",
}


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def location_reason(path: str) -> str | None:
    """Why a markdown path may be read by a check by location alone, or None."""
    parts = PurePosixPath(path).parts
    if not path.endswith(".md"):
        return "not markdown"
    if len(parts) > 1 and not path.startswith(ELIGIBLE_PREFIXES):
        return "outside docs/ and the repository root"
    if path.startswith(EXCLUDED_PREFIXES):
        return "read by the strategy-spec distiller"
    if EXCLUDED_DIR_NAMES.intersection(parts[:-1]):
        return "test data directory"
    return None


def readers(path: str, root: Path = ROOT) -> list[str]:
    """Tracked non-markdown files that name ``path`` by path or file name."""
    name = PurePosixPath(path).name
    result = subprocess.run(
        ["git", "-C", str(root), "grep", "-l", "-I", "-F", "-e", path, "-e", name,
         "--", ".", *IGNORED_MENTION_PATHSPECS],
        text=True, capture_output=True, check=False,
    )
    if result.returncode not in (0, 1):  # 1 = no match
        raise RuntimeError(f"git grep {path}: {result.stderr.strip()}")
    return [f for f in result.stdout.splitlines()
            if f and (path, f) not in DATA_ONLY_MENTIONS]


def changed_files(merge: str, pr_head: str, root: Path = ROOT) -> list[tuple[str, str]]:
    parents = _git(root, "rev-list", "--parents", "-n", "1", merge).split()[1:]
    if len(parents) != 2 or parents[1] != pr_head:
        raise RuntimeError(f"{merge} is not the merge of pull request head {pr_head}")
    rows = _git(root, "diff", "--name-status", "--no-renames", parents[0], merge).splitlines()
    return [tuple(row.split("\t", 1)) for row in rows if row]


def classify(event: str, merge: str, pr_head: str, root: Path = ROOT) -> dict:
    if event != "pull_request":
        return {"docs_only": False, "reason": f"{event or 'unknown'} event runs every check"}
    if not pr_head:
        return {"docs_only": False, "reason": "pull request head is unknown"}
    try:
        changes = changed_files(merge, pr_head, root)
    except RuntimeError as exc:
        return {"docs_only": False, "reason": str(exc)}
    if not 1 <= len(changes) <= MAX_FILES:
        return {"docs_only": False, "reason": f"{len(changes)} changed files"}
    for status, path in changes:
        if status not in ("A", "M"):
            return {"docs_only": False, "reason": f"{path} has status {status}"}
        why = location_reason(path)
        if why:
            return {"docs_only": False, "reason": f"{path}: {why}"}
        try:
            named_by = readers(path, root)
        except RuntimeError as exc:
            return {"docs_only": False, "reason": str(exc)}
        if named_by:
            return {"docs_only": False, "reason": f"{path} is named by {', '.join(named_by[:5])}"}
    return {"docs_only": True, "reason": f"{len(changes)} markdown file(s) no check reads",
            "files": [path for _, path in changes]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--event", required=True, help="github.event_name")
    parser.add_argument("--pr-head", default="", help="github.event.pull_request.head.sha")
    parser.add_argument("--merge", default="HEAD", help="checked-out merge commit")
    parser.add_argument("--github-output", help="append docs_only=true|false here")
    args = parser.parse_args(argv)
    result = classify(args.event, args.merge, args.pr_head)
    print(json.dumps(result, sort_keys=True))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"docs_only={str(result['docs_only']).lower()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
