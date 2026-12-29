#!/usr/bin/env python3
"""Bridge governed task-review decisions to GitHub's PR gate.

The bridge records a governed review decision on the exact PR head:

1. verifies the exact PR, base, head branch, and head commit;
2. submits a GitHub pull-request review carrying the Pantheon review marker
   (in ``"independent"`` identity mode using ``APPROVE`` / ``REQUEST_CHANGES``;
   in ``"shared"`` identity mode using ``COMMENT`` so a shared GitHub account
   does not fail on GitHub's self-approval restriction);
3. pushes the git-native review-proof tag for the exact head SHA and
   dispatches the ``Canonical Review Gate`` GitHub Actions workflow, which is
   the sole issuer of the ``Pantheon canonical review gate`` commit status.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import quote, urlparse


MAX_PULL_REQUEST_FILES = 3000
DEFAULT_PULL_FILES_PAGE_SIZE = 100


CANONICAL_REVIEW_CONTEXT = "Pantheon canonical review gate"

# Git-native proof of a governed review decision: a tag object pushed to the
# exact reviewed SHA. Unlike a commit *status* (opaque metadata GitHub stores
# out-of-band) or ai-status.json (a live file that only exists on the host
# running Pantheon), a pushed tag is part of the repository's own object
# graph -- any clone or fetch, including a GitHub Actions runner with zero
# access to this host, sees it via a plain `gh api` call against GitHub's Git
# Data API. This is what makes the required check in
# .github/workflows/canonical-review-gate.yml able to answer "was this exact
# head approved" without ever needing to read live task state.
# SUP-REVIEW-GATE-GIT-NATIVE-PROOF-20260804.
REVIEW_PROOF_TAG_PREFIX = "pantheon-review"
APPROVE = "approve"
REOPEN = "reopen"
DECISIONS = {APPROVE, REOPEN}
# This is deliberately not a review decision.  It is an explicit Human/Ops
# acceptance of the current immutable PR head when an operator has chosen not
# to consume another reviewer pass.  Keeping its tag name distinct prevents a
# later reader from mistaking it for independent review evidence.
OPERATOR_ACCEPT = "operator-accept"
IDENTITY_INDEPENDENT = "independent"
IDENTITY_SHARED = "shared"
IDENTITIES = {IDENTITY_INDEPENDENT, IDENTITY_SHARED}
SHARED_REVIEW_STATE = "COMMENTED"
SHARED_REVIEW_EVENT = "COMMENT"
REVIEW_STATES = {
    APPROVE: "APPROVED",
    REOPEN: "CHANGES_REQUESTED",
}
REVIEW_EVENTS = {
    APPROVE: "APPROVE",
    REOPEN: "REQUEST_CHANGES",
}
STATUS_STATES = {
    APPROVE: "success",
    REOPEN: "failure",
}
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
OID_RE = re.compile(r"^[0-9a-f]{40}$")
REQUIRED_REVIEW_MERGE_METHOD = "MERGE"
GITHUB_REVIEW_MODES = frozenset({"pull_request_review"})


_HTTP_STATUS_CODE_RE = re.compile(
    r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?:\s*status)?\s*[:/]?\s*|\(HTTP\s*|API\s+|['\"]status['\"]\s*:\s*['\"]?)(\d{3})\b",
    re.IGNORECASE,
)
_SERVER_TRANSPORT_ERROR_PHRASES = (
    "service unavailable",
    "internal server error",
    "bad gateway",
    "gateway timeout",
    "connection refused",
    "connection reset",
    "timed out",
    "timeout",
    "could not resolve host",
    "network is unreachable",
    "tls handshake",
    "bad credentials",
    "resource not accessible",
    "rate limit",
)


def _is_not_found(exc: Exception | str) -> bool:
    """Recognize actual HTTP 404 only; retain HTTP 5xx/auth/transport failures as api_error."""
    text = str(exc or "").strip()
    if not text:
        return False

    codes = [int(m) for m in _HTTP_STATUS_CODE_RE.findall(text)]
    if codes:
        if any(code != 404 for code in codes):
            return False
        if any(code == 404 for code in codes):
            return True

    text_lower = text.casefold()
    for phrase in _SERVER_TRANSPORT_ERROR_PHRASES:
        if phrase in text_lower:
            return False

    if (
        re.search(r"\b404\s+not\s+found\b", text_lower)
        or re.search(r"['\"]status['\"]\s*:\s*['\"]?404\b", text_lower)
        or re.search(r"['\"]message['\"]\s*:\s*['\"]not found['\"]", text_lower)
    ):
        return True

    if re.search(r"(?:^|\b)(?:gh:\s*)?not\s+found\b", text_lower):
        return True

    return False


class GitHubReviewBridgeError(RuntimeError):
    """The governed decision could not be represented on GitHub."""


class ReviewBindingMismatch(GitHubReviewBridgeError):
    """The bound PR identity definitively differs from GitHub's current PR."""


class IncompatibleBranchCiWorkflowError(GitHubReviewBridgeError):
    """The PR head carries a confirmed legacy/incompatible branch-ci.yml schema."""


class JsonRunner(Protocol):
    def run_json(
        self,
        args: Sequence[str],
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        ...


class GhJsonRunner:
    """Small bounded `gh` JSON runner used by the status command."""

    def __init__(self, *, timeout_seconds: float | None = None) -> None:
        raw_timeout = str(os.environ.get("PANTHEON_GITHUB_REVIEW_TIMEOUT_SECONDS") or "").strip()
        if timeout_seconds is not None:
            self.timeout_seconds = timeout_seconds
        elif raw_timeout:
            try:
                self.timeout_seconds = max(1.0, float(raw_timeout))
            except ValueError:
                self.timeout_seconds = 15.0
        else:
            self.timeout_seconds = 15.0

    def run_json(
        self,
        args: Sequence[str],
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        command = [str(arg) for arg in args]
        try:
            result = subprocess.run(
                command,
                input=json.dumps(dict(payload)) if payload is not None else None,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise GitHubReviewBridgeError("GitHub CLI `gh` is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitHubReviewBridgeError(
                f"GitHub review bridge timed out after {self.timeout_seconds:g}s"
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "GitHub command failed").strip()
            raise GitHubReviewBridgeError(detail[:600])
        text = (result.stdout or "").strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise GitHubReviewBridgeError("GitHub command returned invalid JSON") from exc


@dataclass(frozen=True)
class ReviewBinding:
    pr: int
    head_sha: str
    head_branch: str
    base: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ReviewBinding":
        try:
            pr = int(value.get("pr"))
        except (TypeError, ValueError) as exc:
            raise GitHubReviewBridgeError("review binding requires a positive PR number") from exc
        head_sha = str(value.get("head_sha") or "").strip().lower()
        head_branch = str(value.get("head_branch") or "").strip()
        base = str(value.get("base") or "").strip()
        if pr <= 0:
            raise GitHubReviewBridgeError("review binding requires a positive PR number")
        if not OID_RE.fullmatch(head_sha):
            raise GitHubReviewBridgeError("review binding requires a full 40-hex head sha")
        if not head_branch:
            raise GitHubReviewBridgeError("review binding requires a head branch")
        if not base:
            raise GitHubReviewBridgeError("review binding requires a base branch")
        return cls(pr=pr, head_sha=head_sha, head_branch=head_branch, base=base)


@dataclass(frozen=True)
class ReviewAdmissionBinding:
    """Immutable delivery facts required before a task may enter review."""

    pr: int
    head_sha: str
    head_branch: str
    base: str
    base_sha: str
    required_merge_method: str
    manifest_path: str
    manifest_blob_sha: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "pr": self.pr,
            "head_sha": self.head_sha,
            "head_branch": self.head_branch,
            "base": self.base,
            "base_sha": self.base_sha,
            "required_merge_method": self.required_merge_method,
            "evidence_manifest": {
                "path": self.manifest_path,
                "blob_sha": self.manifest_blob_sha,
            },
        }


@dataclass(frozen=True)
class BridgeResult:
    repository: str
    pr: int
    head_sha: str
    head_branch: str
    base: str
    decision: str
    actor: str
    mode: str
    github_review_id: int | None
    status_id: int | None
    status_context: str | None
    status_state: str | None
    review_proof_ref: str | None
    pr_url: str
    recorded_at: str
    intent_nonce: str = ""
    review_error: str = ""
    full_ci_dispatched: bool | None = None
    full_ci_dispatch_error: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "repository": self.repository,
            "pr": self.pr,
            "head_sha": self.head_sha,
            "head_branch": self.head_branch,
            "base": self.base,
            "decision": self.decision,
            "actor": self.actor,
            "mode": self.mode,
            "github_review_id": self.github_review_id,
            "status_id": self.status_id,
            "status_context": self.status_context,
            "status_state": self.status_state,
            "review_proof_ref": self.review_proof_ref,
            "pr_url": self.pr_url,
            "recorded_at": self.recorded_at,
            "intent_nonce": self.intent_nonce,
        }
        if self.review_error:
            payload["review_error"] = self.review_error
        if self.full_ci_dispatched is not None:
            payload["full_ci_dispatched"] = self.full_ci_dispatched
        if self.full_ci_dispatch_error:
            payload["full_ci_dispatch_error"] = self.full_ci_dispatch_error
        return {key: value for key, value in payload.items() if value not in (None, "")}


def validate_result_evidence(
    value: Mapping[str, Any],
    *,
    repository: str,
    actor: str,
    decision: str,
    binding: Mapping[str, Any] | ReviewBinding,
    intent_nonce: str | None = None,
) -> dict[str, Any]:
    """Validate the durable exact-head evidence returned by the bridge.

    Canonical task state stores this payload after network I/O completes.  Keep
    its shape and exact-head checks here beside the producer so status writers
    do not grow a second, subtly different evidence validator.
    """

    repository = _require_repository_slug(repository)
    reviewed = (
        binding if isinstance(binding, ReviewBinding) else ReviewBinding.from_mapping(binding)
    )
    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in DECISIONS:
        raise GitHubReviewBridgeError(f"unsupported review decision {decision!r}")
    expected = {
        "repository": repository,
        "pr": reviewed.pr,
        "head_sha": reviewed.head_sha,
        "head_branch": reviewed.head_branch,
        "base": reviewed.base,
        "decision": normalized_decision,
        "actor": str(actor or "").strip(),
    }
    try:
        observed_pr = int(value.get("pr") or 0)
    except (TypeError, ValueError) as exc:
        raise GitHubReviewBridgeError("bridge result has an invalid PR number") from exc
    observed = {
        "repository": str(value.get("repository") or "").strip(),
        "pr": observed_pr,
        "head_sha": str(value.get("head_sha") or "").strip().lower(),
        "head_branch": str(value.get("head_branch") or "").strip(),
        "base": str(value.get("base") or "").strip(),
        "decision": str(value.get("decision") or "").strip().lower(),
        "actor": str(value.get("actor") or "").strip(),
    }
    if observed != expected:
        raise GitHubReviewBridgeError(
            f"bridge result exact-head mismatch: expected={expected!r} observed={observed!r}"
        )
    if intent_nonce is not None and str(value.get("intent_nonce") or "") != intent_nonce:
        raise GitHubReviewBridgeError("bridge result intent nonce mismatch")

    mode = str(value.get("mode") or "").strip()
    if mode not in GITHUB_REVIEW_MODES:
        raise GitHubReviewBridgeError(
            f"bridge result mode {mode!r} is not supported; must be 'pull_request_review'"
        )
    if not value.get("github_review_id"):
        raise GitHubReviewBridgeError(
            f"bridge result has no recognized {normalized_decision} evidence for mode {mode!r}"
        )
    proof_ref = str(value.get("review_proof_ref") or "").strip()
    expected_proof = (
        f"refs/tags/{REVIEW_PROOF_TAG_PREFIX}/{normalized_decision}/{reviewed.head_sha}"
    )
    if proof_ref != expected_proof:
        raise GitHubReviewBridgeError(
            f"bridge result proof ref mismatch: {proof_ref!r} != {expected_proof!r}"
        )
    return dict(value)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _require_repository_slug(value: str) -> str:
    slug = str(value or "").strip()
    if not REPO_RE.fullmatch(slug):
        raise GitHubReviewBridgeError(
            f"GitHub repository must use owner/name form, got {slug!r}"
        )
    return slug


def repository_from_pull_request_url(value: Any) -> str | None:
    """Return a GitHub ``owner/repo`` slug from a normal pull-request URL."""

    parsed = urlparse(str(value or "").strip())
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 4 or parts[2] != "pull" or not parts[3].isdigit():
        return None
    slug = f"{parts[0]}/{parts[1]}"
    try:
        return _require_repository_slug(slug)
    except GitHubReviewBridgeError:
        return None


def _review_marker(
    *,
    task_id: str,
    actor: str,
    decision: str,
    head_sha: str,
    intent_nonce: str = "",
) -> str:
    return (
        "<!-- pantheon-review-bridge "
        f"task={task_id} actor={actor} decision={decision} head={head_sha}"
        f"{f' intent={intent_nonce}' if intent_nonce else ''} -->"
    )


_REVIEW_MARKER_RE = re.compile(
    r"<!--\s*pantheon-review-bridge\s+"
    r"task=(?P<task>\S+)\s+"
    r"actor=(?P<actor>\S+)\s+"
    r"decision=(?P<decision>\S+)\s+"
    r"head=(?P<head>[0-9a-fA-F]+)"
    r"(?:\s+intent=(?P<intent>[0-9a-fA-F]+))?\s*-->"
)


def _parse_review_marker(body: str) -> dict[str, str] | None:
    match = _REVIEW_MARKER_RE.search(str(body or ""))
    if not match:
        return None
    return {
        "task": match.group("task"),
        "actor": match.group("actor"),
        "decision": match.group("decision"),
        "head": match.group("head").lower(),
        "intent": (match.group("intent") or "").lower(),
    }


def _review_body(
    *,
    task_id: str,
    actor: str,
    decision: str,
    head_sha: str,
    message: str,
    intent_nonce: str = "",
) -> str:
    verdict = "approved" if decision == APPROVE else "requested changes"
    return (
        f"Pantheon governed reviewer `{actor}` {verdict} for task `{task_id}` "
        f"at exact head `{head_sha}`.\n\n{message.strip()}\n\n"
        f"{_review_marker(task_id=task_id, actor=actor, decision=decision, head_sha=head_sha, intent_nonce=intent_nonce)}"
    ).strip()


def _pr_snapshot(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    allowed_states: frozenset[str] = frozenset({"OPEN", "MERGED"}),
) -> dict[str, Any]:
    payload = runner.run_json(
        [
            "gh",
            "pr",
            "view",
            str(binding.pr),
            "--repo",
            repository,
            "--json",
            "number,url,state,headRefName,headRefOid,baseRefName,"
            "isDraft,mergeStateStatus,autoMergeRequest",
        ]
    )
    if not isinstance(payload, Mapping):
        raise GitHubReviewBridgeError(f"GitHub PR #{binding.pr} metadata is unavailable")
    if int(payload.get("number") or 0) != binding.pr:
        raise ReviewBindingMismatch(f"GitHub returned the wrong PR for #{binding.pr}")
    actual_state = str(payload.get("state") or "").upper()
    if actual_state not in allowed_states:
        expected = " or ".join(sorted(state.lower() for state in allowed_states))
        raise ReviewBindingMismatch(
            f"GitHub PR #{binding.pr} is {actual_state.lower() or 'unknown'}, "
            f"expected {expected}"
        )
    actual_head = str(payload.get("headRefOid") or "").strip().lower()
    actual_branch = str(payload.get("headRefName") or "").strip()
    actual_base = str(payload.get("baseRefName") or "").strip()
    mismatches: list[str] = []
    if actual_head != binding.head_sha:
        mismatches.append(f"head {actual_head or 'missing'} != {binding.head_sha}")
    if actual_branch != binding.head_branch:
        mismatches.append(f"branch {actual_branch or 'missing'} != {binding.head_branch}")
    if actual_base != binding.base:
        mismatches.append(f"base {actual_base or 'missing'} != {binding.base}")
    if mismatches:
        raise ReviewBindingMismatch(
            f"GitHub PR #{binding.pr} no longer matches reviewed identity: "
            + "; ".join(mismatches)
        )
    return dict(payload)


def _current_base_ref_sha(
    runner: JsonRunner,
    *,
    repository: str,
    base: str,
    pr: int,
) -> str:
    """Resolve the current base commit through the stable REST ref endpoint.

    ``gh pr view --json`` is convenient for PR identity but its supported
    GraphQL-field set varies by CLI version.  In particular, gh 2.45 does not
    accept ``baseRefOid``.  The Git Data REST endpoint is available on that
    version and gives us the same commit identity without weakening the
    ancestry check that follows.
    """

    ref = quote(str(base or "").strip(), safe="")
    payload = runner.run_json(
        ["gh", "api", f"repos/{repository}/git/ref/heads/{ref}"]
    )
    object_payload = payload.get("object") if isinstance(payload, Mapping) else None
    base_sha = (
        str(object_payload.get("sha") or "").strip().lower()
        if isinstance(object_payload, Mapping)
        else ""
    )
    if not OID_RE.fullmatch(base_sha):
        raise GitHubReviewBridgeError(
            f"GitHub PR #{pr} has no current base SHA for {base}"
        )
    return base_sha


def _validate_safe_repo_relative_path(value: Any, *, label: str) -> str:
    raw = str(value or "").strip()
    if (
        not raw
        or raw.startswith("/")
        or "\\" in raw
        or raw in {".", ".."}
        or raw.startswith("../")
        or "/../" in f"/{raw}/"
    ):
        raise GitHubReviewBridgeError(
            f"{label} must be a normalized repository-relative path, got {raw!r}"
        )
    parts = PurePosixPath(raw).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise GitHubReviewBridgeError(
            f"{label} must be a normalized repository-relative path, got {raw!r}"
        )
    return raw


def list_pull_request_files(
    *,
    repository: str,
    pr: int,
    runner: JsonRunner | None = None,
    per_page: int = DEFAULT_PULL_FILES_PAGE_SIZE,
    max_files: int = MAX_PULL_REQUEST_FILES,
) -> list[dict[str, Any]]:
    """Return all changed files for a pull request using bounded pagination.

    Fails closed on any API error, malformed item, invalid blob SHA, unsafe path,
    cap overrun, or pagination limit overrun.
    """
    repository = _require_repository_slug(repository)
    if not isinstance(pr, int) or pr <= 0:
        raise GitHubReviewBridgeError(f"invalid pull request number {pr!r}")
    if per_page <= 0 or per_page > 100:
        raise GitHubReviewBridgeError(f"invalid per_page {per_page!r}; must be in 1..100")
    if max_files <= 0:
        raise GitHubReviewBridgeError(f"invalid max_files {max_files!r}; must be positive")

    client = runner or GhJsonRunner()
    all_files: list[dict[str, Any]] = []
    page = 1
    max_pages = (max_files + per_page - 1) // per_page + 1

    while True:
        if page > max_pages:
            raise GitHubReviewBridgeError(
                f"GitHub PR #{pr} pagination exceeded maximum limit of {max_pages} pages"
            )
        endpoint = f"repos/{repository}/pulls/{pr}/files?per_page={per_page}&page={page}"
        payload = client.run_json(["gh", "api", endpoint])
        if not isinstance(payload, list):
            raise GitHubReviewBridgeError(
                f"GitHub PR #{pr} files response on page {page} is not an array"
            )
        if not payload:
            break

        for item in payload:
            if not isinstance(item, Mapping):
                raise GitHubReviewBridgeError(
                    f"GitHub PR #{pr} file entry on page {page} is not an object"
                )
            raw_filename = item.get("filename")
            if not raw_filename or not isinstance(raw_filename, str) or not raw_filename.strip():
                raise GitHubReviewBridgeError(
                    f"GitHub PR #{pr} file entry on page {page} is missing filename"
                )
            filename = _validate_safe_repo_relative_path(
                raw_filename, label=f"GitHub PR #{pr} filename"
            )

            raw_sha = str(item.get("sha") or "").strip().lower()
            if not OID_RE.fullmatch(raw_sha):
                raise GitHubReviewBridgeError(
                    f"GitHub PR #{pr} file {filename!r} has invalid blob SHA: {raw_sha!r}"
                )

            raw_status = str(item.get("status") or "").strip().lower()
            if not raw_status:
                raise GitHubReviewBridgeError(
                    f"GitHub PR #{pr} file {filename!r} is missing status"
                )

            entry: dict[str, Any] = {
                "filename": filename,
                "sha": raw_sha,
                "status": raw_status,
            }
            # Line counts feed the diff budget; keep them only when well formed.
            for count_key in ("additions", "deletions"):
                count = item.get(count_key)
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                    entry[count_key] = count

            previous_filename = item.get("previous_filename")
            if raw_status == "renamed" and (not previous_filename or not str(previous_filename).strip()):
                raise GitHubReviewBridgeError(
                    f"GitHub PR #{pr} renamed file {filename!r} is missing previous_filename"
                )
            if previous_filename is not None:
                prev_str = _validate_safe_repo_relative_path(
                    previous_filename,
                    label=f"GitHub PR #{pr} previous_filename for {filename}",
                )
                entry["previous_filename"] = prev_str

            all_files.append(entry)
            if len(all_files) > max_files:
                raise GitHubReviewBridgeError(
                    f"GitHub PR #{pr} changed files count ({len(all_files)}) "
                    f"exceeds maximum allowed cap of {max_files}"
                )

        if len(payload) < per_page:
            break
        page += 1

    return all_files


def _review_manifest_identity(
    runner: JsonRunner,
    *,
    repository: str,
    head_sha: str,
    base_sha: str,
    pr: int,
    review_file: str,
) -> tuple[str, str]:
    raw_path = str(review_file or "").strip()
    path = raw_path.rstrip("/")
    if (
        not path
        or raw_path.startswith("/")
        or path in {".", ".."}
        or path.startswith("../")
        or "/../" in f"/{path}/"
    ):
        raise GitHubReviewBridgeError(
            "review admission requires a repository-relative REVIEW_FILE"
        )
    payload = runner.run_json(
        [
            "gh",
            "api",
            f"repos/{repository}/contents/{quote(path, safe='/')}?ref={head_sha}",
        ]
    )
    if not isinstance(payload, Mapping) or str(payload.get("type") or "") != "file":
        raise GitHubReviewBridgeError(
            f"REVIEW_FILE={path!r} is not a committed file at head {head_sha}"
        )
    blob_sha = str(payload.get("sha") or "").strip().lower()
    if not OID_RE.fullmatch(blob_sha):
        raise GitHubReviewBridgeError(
            f"REVIEW_FILE={path!r} has no immutable Git blob identity at head {head_sha}"
        )
    base_endpoint = (
        f"repos/{repository}/contents/{quote(path, safe='/')}?ref={base_sha}"
    )

    def exact_pr_file_change() -> bool:
        files = list_pull_request_files(
            runner=runner,
            repository=repository,
            pr=pr,
        )
        return any(
            str(item.get("filename") or "") == path
            and str(item.get("sha") or "").strip().lower() == blob_sha
            and str(item.get("status") or "").strip().lower()
            in {"added", "modified", "renamed"}
            for item in files
        )

    try:
        base_payload = runner.run_json(["gh", "api", base_endpoint])
    except GitHubReviewBridgeError as exc:
        if _is_not_found(exc):
            return path, blob_sha
        if not exact_pr_file_change():
            raise GitHubReviewBridgeError(
                f"REVIEW_FILE={path!r} has no exact PR-file change evidence"
            ) from exc
        return path, blob_sha
    if not isinstance(base_payload, Mapping) or str(base_payload.get("type") or "") != "file":
        if exact_pr_file_change():
            return path, blob_sha
        raise GitHubReviewBridgeError(
            f"REVIEW_FILE={path!r} has malformed base contents and no exact "
            "PR-file change evidence"
        )
    base_blob_sha = str(base_payload.get("sha") or "").strip().lower()
    if not OID_RE.fullmatch(base_blob_sha):
        if exact_pr_file_change():
            return path, blob_sha
        raise GitHubReviewBridgeError(
            f"REVIEW_FILE={path!r} has invalid base blob identity at {base_sha} "
            "and no exact PR-file change evidence"
        )
    if base_blob_sha == blob_sha:
        raise GitHubReviewBridgeError(
            f"REVIEW_FILE={path!r} is unchanged from the exact base {base_sha}"
        )
    return path, blob_sha


def _validate_pr_admission_metadata(
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    required_merge_method: str = REQUIRED_REVIEW_MERGE_METHOD,
    allow_base_advance: bool = False,
    frozen_base_sha: str = "",
    runner: JsonRunner | None = None,
) -> tuple[ReviewBinding, str, str, JsonRunner]:
    repository = _require_repository_slug(repository)
    normalized = (
        binding
        if isinstance(binding, ReviewBinding)
        else ReviewBinding.from_mapping(binding)
    )
    method = str(required_merge_method or "").strip().upper()
    if method != REQUIRED_REVIEW_MERGE_METHOD:
        raise GitHubReviewBridgeError("review admission requires merge method MERGE")
    client = runner or GhJsonRunner()
    snapshot = _pr_snapshot(
        client,
        repository=repository,
        binding=normalized,
        allowed_states=frozenset({"OPEN"}),
    )
    if str(snapshot.get("state") or "").strip().upper() != "OPEN":
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} must be open before review admission"
        )
    if bool(snapshot.get("isDraft")):
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} is a draft and cannot enter review"
        )

    auto_merge = snapshot.get("autoMergeRequest")
    if auto_merge:
        armed_method = (
            str(auto_merge.get("mergeMethod") or "").strip().upper()
            if isinstance(auto_merge, Mapping)
            else "UNKNOWN"
        )
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} already has armed auto-merge "
            f"({armed_method or 'UNKNOWN'}); supervisor integration owns every merge"
        )

    merge_state = str(snapshot.get("mergeStateStatus") or "").strip().upper()
    if merge_state == "DIRTY":
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} has merge conflicts and cannot enter review"
        )
    if merge_state == "BEHIND" and not allow_base_advance:
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} is BEHIND {normalized.base}; refresh it before review"
        )
    base_sha = _current_base_ref_sha(
        client,
        repository=repository,
        base=normalized.base,
        pr=normalized.pr,
    )
    comparison = client.run_json(
        [
            "gh",
            "api",
            f"repos/{repository}/compare/{base_sha}...{normalized.head_sha}",
        ]
    )
    if not isinstance(comparison, Mapping):
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} base ancestry is unavailable"
        )
    compare_status = str(comparison.get("status") or "").strip().lower()
    try:
        behind_by = int(comparison.get("behind_by") or 0)
    except (TypeError, ValueError) as exc:
        raise GitHubReviewBridgeError(
            f"GitHub PR #{normalized.pr} has invalid base ancestry evidence"
        ) from exc
    current_base_is_contained = (
        compare_status in {"ahead", "identical"} and behind_by == 0
    )
    if not current_base_is_contained:
        frozen_base_sha = str(frozen_base_sha or "").strip().lower()
        if not allow_base_advance or not OID_RE.fullmatch(frozen_base_sha):
            raise GitHubReviewBridgeError(
                f"GitHub PR #{normalized.pr} head does not contain current base "
                f"{base_sha} (status={compare_status or 'unknown'}, behind_by={behind_by})"
            )
        advance = client.run_json(
            [
                "gh",
                "api",
                f"repos/{repository}/compare/{frozen_base_sha}...{base_sha}",
            ]
        )
        if not isinstance(advance, Mapping):
            raise GitHubReviewBridgeError(
                f"GitHub PR #{normalized.pr} frozen-base advance evidence is unavailable"
            )
        advance_status = str(advance.get("status") or "").strip().lower()
        try:
            advance_behind_by = int(advance.get("behind_by") or 0)
        except (TypeError, ValueError) as exc:
            raise GitHubReviewBridgeError(
                f"GitHub PR #{normalized.pr} has invalid frozen-base advance evidence"
            ) from exc
        if advance_status not in {"ahead", "identical"} or advance_behind_by != 0:
            raise GitHubReviewBridgeError(
                f"GitHub PR #{normalized.pr} current base {base_sha} is not a linear "
                f"advance of frozen base {frozen_base_sha} "
                f"(status={advance_status or 'unknown'}, behind_by={advance_behind_by})"
            )
    return normalized, method, base_sha, client


def validate_review_admission(
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    review_file: str,
    required_merge_method: str = REQUIRED_REVIEW_MERGE_METHOD,
    allow_base_advance: bool = False,
    frozen_base_sha: str = "",
    runner: JsonRunner | None = None,
) -> ReviewAdmissionBinding:
    """Fail closed before a canonical task is allowed to enter ``review``.

    This is deliberately stricter than :func:`validate_review_binding`, which
    also supports an approval retry after a PR has merged. Review admission
    requires an open, current delivery whose evidence and merge policy can be
    frozen before any lifecycle mutation occurs.
    """

    normalized, method, base_sha, client = _validate_pr_admission_metadata(
        repository=repository,
        binding=binding,
        required_merge_method=required_merge_method,
        allow_base_advance=allow_base_advance,
        frozen_base_sha=frozen_base_sha,
        runner=runner,
    )
    manifest_path, manifest_blob_sha = _review_manifest_identity(
        client,
        repository=repository,
        head_sha=normalized.head_sha,
        base_sha=base_sha,
        pr=normalized.pr,
        review_file=review_file,
    )
    return ReviewAdmissionBinding(
        pr=normalized.pr,
        head_sha=normalized.head_sha,
        head_branch=normalized.head_branch,
        base=normalized.base,
        base_sha=base_sha,
        required_merge_method=method,
        manifest_path=manifest_path,
        manifest_blob_sha=manifest_blob_sha,
    )


def rehabilitate_operator_admission(
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    required_merge_method: str = REQUIRED_REVIEW_MERGE_METHOD,
    allow_base_advance: bool = False,
    frozen_base_sha: str = "",
    runner: JsonRunner | None = None,
) -> ReviewAdmissionBinding:
    """Validate and rehabilitate a legacy PR delivery for Human/Ops operator acceptance.

    Rehabilitates the minimal delivery binding by verifying the PR's exact
    identity, open state, and base ancestry on GitHub without requiring or
    fabricating an evidence manifest.
    """

    normalized, method, base_sha, _ = _validate_pr_admission_metadata(
        repository=repository,
        binding=binding,
        required_merge_method=required_merge_method,
        allow_base_advance=allow_base_advance,
        frozen_base_sha=frozen_base_sha,
        runner=runner,
    )
    return ReviewAdmissionBinding(
        pr=normalized.pr,
        head_sha=normalized.head_sha,
        head_branch=normalized.head_branch,
        base=normalized.base,
        base_sha=base_sha,
        required_merge_method=method,
        manifest_path=None,
        manifest_blob_sha=None,
    )


def revalidate_review_admission(
    *,
    repository: str,
    delivery_binding: Mapping[str, Any],
    allow_base_advance: bool = True,
    runner: JsonRunner | None = None,
) -> ReviewAdmissionBinding:
    """Recheck a frozen admission before approval can unlock integration.

    The exact reviewed head, branch and evidence blob remain frozen. An
    unrelated linear base advance is accepted when GitHub still reports the
    exact PR open and non-conflicting. A head/branch/blob mismatch, base rewind/divergence,
    conflict or non-linear base advance still fails closed.
    """

    manifest = delivery_binding.get("evidence_manifest")
    if not isinstance(manifest, Mapping):
        raise GitHubReviewBridgeError("delivery binding has no frozen evidence manifest")
    frozen_path = str(manifest.get("path") or "").strip()
    frozen_blob_sha = str(manifest.get("blob_sha") or "").strip().lower()
    frozen_base_sha = str(delivery_binding.get("base_sha") or "").strip().lower()
    frozen_method = str(
        delivery_binding.get("required_merge_method") or ""
    ).strip().upper()
    if (
        not frozen_path
        or not OID_RE.fullmatch(frozen_blob_sha)
        or not OID_RE.fullmatch(frozen_base_sha)
        or frozen_method != REQUIRED_REVIEW_MERGE_METHOD
    ):
        raise GitHubReviewBridgeError("delivery binding has incomplete review admission evidence")
    current = validate_review_admission(
        repository=repository,
        binding=delivery_binding,
        review_file=frozen_path,
        required_merge_method=frozen_method,
        allow_base_advance=allow_base_advance,
        frozen_base_sha=frozen_base_sha,
        runner=runner,
    )
    if current.manifest_blob_sha != frozen_blob_sha:
        raise GitHubReviewBridgeError(
            "review evidence manifest blob differs from the handoff admission"
        )
    return current


def revalidate_operator_admission(
    *,
    repository: str,
    delivery_binding: Mapping[str, Any],
    allow_base_advance: bool = True,
    runner: JsonRunner | None = None,
) -> ReviewAdmissionBinding:
    """Recheck a delivery binding before Human/Ops operator acceptance.

    If a frozen evidence manifest is present, it is revalidated. If absent
    (rehabilitated legacy PR row), admission is rechecked without manifest
    evidence.
    """

    manifest = delivery_binding.get("evidence_manifest")
    if isinstance(manifest, Mapping) and str(manifest.get("path") or "").strip():
        return revalidate_review_admission(
            repository=repository,
            delivery_binding=delivery_binding,
            allow_base_advance=allow_base_advance,
            runner=runner,
        )
    frozen_base_sha = str(delivery_binding.get("base_sha") or "").strip().lower()
    frozen_method = str(
        delivery_binding.get("required_merge_method") or REQUIRED_REVIEW_MERGE_METHOD
    ).strip().upper()
    return rehabilitate_operator_admission(
        repository=repository,
        binding=delivery_binding,
        required_merge_method=frozen_method,
        allow_base_advance=allow_base_advance,
        frozen_base_sha=frozen_base_sha,
        runner=runner,
    )


def validate_review_binding(
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    runner: JsonRunner | None = None,
) -> ReviewBinding:
    """Verify one proposed canonical binding against GitHub without mutation.

    Handoff calls this before persisting review identity.  Review decisions call
    the same ``_pr_snapshot`` path before any GitHub write, so exact PR identity
    has one validator instead of separate handoff and reviewer interpretations.
    """

    repository = _require_repository_slug(repository)
    normalized = (
        binding
        if isinstance(binding, ReviewBinding)
        else ReviewBinding.from_mapping(binding)
    )
    _pr_snapshot(
        runner or GhJsonRunner(),
        repository=repository,
        binding=normalized,
    )
    return normalized


def revalidate_pull_request_snapshot(
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    runner: JsonRunner | None = None,
) -> dict[str, Any]:
    """Recheck the exact PR snapshot after file enumeration to guard against concurrent drift."""
    repository = _require_repository_slug(repository)
    normalized = (
        binding
        if isinstance(binding, ReviewBinding)
        else ReviewBinding.from_mapping(binding)
    )
    client = runner or GhJsonRunner()
    return _pr_snapshot(
        client,
        repository=repository,
        binding=normalized,
        allowed_states=frozenset({"OPEN"}),
    )


def _reviews(
    runner: JsonRunner,
    *,
    repository: str,
    pr: int,
) -> list[dict[str, Any]]:
    payload = runner.run_json(
        ["gh", "api", f"repos/{repository}/pulls/{pr}/reviews?per_page=100"]
    )
    if not isinstance(payload, list):
        raise GitHubReviewBridgeError(f"GitHub reviews for PR #{pr} are unavailable")
    return [dict(item) for item in payload if isinstance(item, Mapping)]


def _matching_review(
    reviews: Sequence[Mapping[str, Any]],
    *,
    marker: str,
    expected_state: str,
    head_sha: str,
) -> dict[str, Any] | None:
    for review in reversed(reviews):
        if str(review.get("state") or "").upper() != expected_state:
            continue
        if str(review.get("commit_id") or "").strip().lower() != head_sha:
            continue
        if marker not in str(review.get("body") or ""):
            continue
        return dict(review)
    return None


def _submit_review(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    body: str,
    marker: str,
    decision: str,
    task_id: str = "",
    intent_nonce: str = "",
    actor: str = "",
    identity: str = IDENTITY_INDEPENDENT,
) -> dict[str, Any]:
    if not isinstance(identity, str) or identity not in IDENTITIES:
        raise GitHubReviewBridgeError(
            f"GitHub review bridge identity must be one of {sorted(IDENTITIES)}"
        )
    if identity == IDENTITY_SHARED:
        expected_state = SHARED_REVIEW_STATE
        review_event = SHARED_REVIEW_EVENT
    else:
        expected_state = REVIEW_STATES[decision]
        review_event = REVIEW_EVENTS[decision]
    all_reviews = _reviews(runner, repository=repository, pr=binding.pr)

    caller_nonce = str(intent_nonce or "").strip().lower()
    if task_id and caller_nonce:
        timeline_nonces: list[str] = []
        matching_review: dict[str, Any] | None = None
        for rev in all_reviews:
            parsed = _parse_review_marker(str(rev.get("body") or ""))
            if (
                parsed
                and parsed["task"] == task_id
                and parsed["head"] == binding.head_sha.lower()
            ):
                rev_intent = parsed["intent"]
                if rev_intent:
                    timeline_nonces.append(rev_intent)
                if (
                    rev_intent == caller_nonce
                    and str(rev.get("state") or "").upper() == expected_state
                    and str(rev.get("commit_id") or "").strip().lower() == binding.head_sha.lower()
                    and (not actor or parsed.get("actor") == actor)
                    and parsed.get("decision") == decision
                ):
                    matching_review = dict(rev)

        if (
            timeline_nonces
            and caller_nonce in timeline_nonces
            and timeline_nonces[-1] != caller_nonce
        ):
            raise GitHubReviewBridgeError(
                f"review intent {caller_nonce} for task {task_id} at {binding.head_sha[:12]} "
                f"has been superseded by newer review intent {timeline_nonces[-1]}"
            )
        if matching_review is not None:
            return matching_review
    else:
        existing = _matching_review(
            all_reviews,
            marker=marker,
            expected_state=expected_state,
            head_sha=binding.head_sha,
        )
        if existing is not None:
            return existing

    runner.run_json(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repository}/pulls/{binding.pr}/reviews",
            "--input",
            "-",
        ],
        payload={
            "body": body,
            "event": review_event,
            "commit_id": binding.head_sha,
        },
    )
    created = _matching_review(
        _reviews(runner, repository=repository, pr=binding.pr),
        marker=marker,
        expected_state=expected_state,
        head_sha=binding.head_sha,
    )
    if created is None:
        raise GitHubReviewBridgeError(
            f"GitHub did not expose the {expected_state} review for PR #{binding.pr}"
        )
    return created


def _required_status_contexts(
    runner: JsonRunner,
    *,
    repository: str,
    base: str,
) -> set[str]:
    payload = runner.run_json(
        [
            "gh",
            "api",
            f"repos/{repository}/branches/{quote(base, safe='')}/protection/required_status_checks",
        ]
    )
    if not isinstance(payload, Mapping):
        return set()
    contexts = {
        str(item).strip()
        for item in payload.get("contexts", [])
        if str(item).strip()
    }
    for check in payload.get("checks", []):
        if not isinstance(check, Mapping):
            continue
        context = str(check.get("context") or "").strip()
        if context:
            contexts.add(context)
    return contexts


def _statuses(
    runner: JsonRunner,
    *,
    repository: str,
    head_sha: str,
) -> list[dict[str, Any]]:
    payload = runner.run_json(
        ["gh", "api", f"repos/{repository}/commits/{head_sha}/statuses?per_page=100"]
    )
    if not isinstance(payload, list):
        raise GitHubReviewBridgeError(
            f"GitHub commit statuses for {head_sha} are unavailable"
        )
    return [dict(item) for item in payload if isinstance(item, Mapping)]


def _matching_latest_status(
    statuses: Sequence[Mapping[str, Any]],
    *,
    expected_state: str,
    target_url: str,
) -> dict[str, Any] | None:
    for status in statuses:
        if str(status.get("context") or "") != CANONICAL_REVIEW_CONTEXT:
            continue
        if str(status.get("state") or "").lower() != expected_state:
            return None
        if str(status.get("target_url") or "").strip() != target_url:
            return None
        return dict(status)
    return None


def _submit_required_status(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    task_id: str,
    actor: str,
    decision: str,
    target_url: str,
) -> dict[str, Any]:
    expected_state = STATUS_STATES[decision]
    existing = _matching_latest_status(
        _statuses(runner, repository=repository, head_sha=binding.head_sha),
        expected_state=expected_state,
        target_url=target_url,
    )
    if existing is not None:
        return existing
    description = (
        f"{task_id} {decision} by {actor} at {binding.head_sha[:12]}"
    )[:140]
    created = runner.run_json(
        [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repository}/statuses/{binding.head_sha}",
            "--input",
            "-",
        ],
        payload={
            "state": expected_state,
            "context": CANONICAL_REVIEW_CONTEXT,
            "description": description,
            "target_url": target_url,
        },
    )
    if not isinstance(created, Mapping):
        raise GitHubReviewBridgeError("GitHub did not return the canonical review status")
    observed = _matching_latest_status(
        _statuses(runner, repository=repository, head_sha=binding.head_sha),
        expected_state=expected_state,
        target_url=target_url,
    )
    if observed is None:
        raise GitHubReviewBridgeError(
            f"GitHub did not expose required status {CANONICAL_REVIEW_CONTEXT!r}"
        )
    return observed


def review_proof_tag_name(*, decision: str, head_sha: str) -> str:
    return f"{REVIEW_PROOF_TAG_PREFIX}/{decision}/{head_sha}"


def operator_acceptance_proof_tag_name(*, head_sha: str) -> str:
    """Return the exact-head proof ref name for a Human/Ops acceptance."""

    return review_proof_tag_name(decision=OPERATOR_ACCEPT, head_sha=head_sha)


def _delete_ref(runner: JsonRunner, *, repository: str, ref: str) -> None:
    prefix = "refs/tags/"
    if not ref.startswith(prefix):
        return
    tag_name = ref[len(prefix):]
    encoded_tag_name = quote(tag_name, safe="")
    try:
        runner.run_json(
            ["gh", "api", "--method", "DELETE", f"repos/{repository}/git/refs/tags/{encoded_tag_name}"]
        )
    except GitHubReviewBridgeError as exc:
        if _is_not_found(exc):
            return
        raise


def _read_tag_payload(
    runner: JsonRunner,
    *,
    repository: str,
    ref: str,
    max_peel_depth: int = 5,
) -> dict[str, Any] | None:
    def _malformed(detail: str) -> dict[str, Any]:
        return {
            "status": "malformed",
            "ref": ref,
            "raw_ref": ref_payload if isinstance(ref_payload, Mapping) else None,
            "target_commit": None,
            "payload": None,
            "tag_sha": None,
            "detail": detail,
        }

    prefix = "refs/tags/"
    if not ref.startswith(prefix):
        return _malformed(f"ref {ref!r} does not start with {prefix}")
    tag_name = ref[len(prefix):]
    encoded_tag_name = quote(tag_name, safe="")
    ref_payload = None
    try:
        ref_payload = runner.run_json(
            ["gh", "api", f"repos/{repository}/git/refs/tags/{encoded_tag_name}"]
        )
    except GitHubReviewBridgeError as exc:
        if _is_not_found(exc):
            return None
        raise
    if ref_payload is None:
        return _malformed("ref payload is None")
    if not isinstance(ref_payload, Mapping):
        return _malformed(f"ref payload is not a mapping: {type(ref_payload).__name__}")
    if str(ref_payload.get("ref") or "").strip() != ref:
        return _malformed(f"ref payload ref mismatch: {ref_payload.get('ref')!r} != {ref!r}")

    obj = ref_payload.get("object")
    if not isinstance(obj, Mapping):
        return _malformed("ref object is missing or not a mapping")
    obj_type = str(obj.get("type") or "").strip().lower()
    obj_sha = str(obj.get("sha") or "").strip().lower()
    if not OID_RE.fullmatch(obj_sha):
        return _malformed(f"ref object sha is invalid: {obj_sha!r}")

    target_commit: str | None = None
    parsed_payload: dict[str, Any] | None = None
    tag_sha: str | None = None

    if obj_type == "commit":
        target_commit = obj_sha
    elif obj_type == "tag":
        tag_sha = obj_sha
        current_sha = obj_sha
        for _ in range(max(1, max_peel_depth)):
            try:
                tag_obj = runner.run_json(
                    ["gh", "api", f"repos/{repository}/git/tags/{current_sha}"]
                )
            except GitHubReviewBridgeError as exc:
                if _is_not_found(exc):
                    return _malformed(f"tag object {current_sha} not found during peel")
                raise
            if not isinstance(tag_obj, Mapping):
                return _malformed(f"tag object {current_sha} is not a mapping: {type(tag_obj).__name__}")
            if parsed_payload is None:
                raw_message = str(tag_obj.get("message") or "").strip()
                if raw_message:
                    try:
                        data = json.loads(raw_message)
                        if isinstance(data, dict):
                            parsed_payload = data
                    except (ValueError, TypeError):
                        parsed_payload = None
            target = tag_obj.get("object")
            if not isinstance(target, Mapping):
                return _malformed(f"tag object {current_sha} target is missing or not a mapping")
            target_type = str(target.get("type") or "").strip().lower()
            target_sha = str(target.get("sha") or "").strip().lower()
            if not OID_RE.fullmatch(target_sha):
                return _malformed(f"tag object {current_sha} target sha is invalid: {target_sha!r}")
            if target_type == "commit":
                target_commit = target_sha
                break
            if target_type == "tag":
                current_sha = target_sha
                continue
            return _malformed(f"tag object {current_sha} target type is unsupported: {target_type!r}")
        else:
            return _malformed(f"tag peel exceeded depth {max_peel_depth}")
    else:
        return _malformed(f"ref object type is unsupported: {obj_type!r}")

    return {
        "status": "valid",
        "ref": ref,
        "raw_ref": ref_payload,
        "target_commit": target_commit,
        "payload": parsed_payload,
        "tag_sha": tag_sha,
    }


def _resolve_ref_target_commit(
    runner: JsonRunner,
    *,
    repository: str,
    ref_payload: Mapping[str, Any],
    max_peel_depth: int = 5,
) -> str | None:
    ref = str(ref_payload.get("ref") or "")
    if ref:
        info = _read_tag_payload(runner, repository=repository, ref=ref, max_peel_depth=max_peel_depth)
        if info and info.get("status") != "malformed":
            return info.get("target_commit")
    return None


def _push_review_proof_tag(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    task_id: str,
    actor: str,
    decision: str,
    message: str,
    intent_nonce: str = "",
) -> dict[str, Any]:
    """Push a git tag at the exact reviewed head recording the decision.

    Idempotent: if the tag ref already exists and resolves to the exact head
    with matching payload, it is returned as-is rather than recreated.
    An opposing decision tag is only invalidated/deleted if the caller's intent
    is proven strictly newer in the PR reviews timeline.
    """
    caller_nonce = str(intent_nonce or "").strip().lower()

    opposing_refs: list[str] = []
    if decision == APPROVE:
        opposing_refs = [
            f"refs/tags/{review_proof_tag_name(decision=REOPEN, head_sha=binding.head_sha)}"
        ]
    elif decision == REOPEN:
        opposing_refs = [
            f"refs/tags/{review_proof_tag_name(decision=APPROVE, head_sha=binding.head_sha)}",
            f"refs/tags/{operator_acceptance_proof_tag_name(head_sha=binding.head_sha)}",
        ]
    elif decision == OPERATOR_ACCEPT:
        opposing_refs = [
            f"refs/tags/{review_proof_tag_name(decision=REOPEN, head_sha=binding.head_sha)}"
        ]

    for opp_ref in opposing_refs:
        opp_info = _read_tag_payload(runner, repository=repository, ref=opp_ref)
        if opp_info is None:
            continue
        if opp_info.get("status") == "malformed":
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref}: tag payload is missing or malformed ({opp_info.get('detail', '')})"
            )
        # Opposing tag exists! Fail closed if malformed, mismatched, or not proven strictly newer.
        opp_target = opp_info.get("target_commit")
        if opp_target != binding.head_sha.lower():
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref}: targets mismatched commit {opp_target!r}, "
                f"expected {binding.head_sha.lower()!r}"
            )
        opp_payload = opp_info.get("payload")
        if not isinstance(opp_payload, Mapping):
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref}: tag payload is missing or malformed"
            )
        if str(opp_payload.get("task_id") or "").strip() != task_id:
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref}: task_id {opp_payload.get('task_id')!r} != {task_id!r}"
            )

        opp_nonce = str(opp_payload.get("intent_nonce") or "").strip().lower()
        reviews = _reviews(runner, repository=repository, pr=binding.pr)
        timeline: list[str] = []
        for rev in reviews:
            parsed = _parse_review_marker(str(rev.get("body") or ""))
            if (
                parsed
                and parsed["task"] == task_id
                and parsed["head"] == binding.head_sha.lower()
            ):
                if parsed["intent"]:
                    timeline.append(parsed["intent"])

        if opp_ref == f"refs/tags/{operator_acceptance_proof_tag_name(head_sha=binding.head_sha)}":
            if str(opp_payload.get("decision") or "").strip().lower() != OPERATOR_ACCEPT:
                raise GitHubReviewBridgeError(
                    f"cannot delete opposing operator tag {opp_ref}: unexpected decision {opp_payload.get('decision')!r}"
                )
            if timeline and timeline[-1] != caller_nonce:
                raise GitHubReviewBridgeError(
                    f"cannot delete opposing tag {opp_ref}: caller intent {caller_nonce} is superseded by {timeline[-1]} in PR #{binding.pr} reviews timeline"
                )
            if opp_nonce and opp_nonce in timeline:
                opp_idx = max(i for i, n in enumerate(timeline) if n == opp_nonce)
                caller_idx = max(i for i, n in enumerate(timeline) if n == caller_nonce)
                if caller_idx <= opp_idx:
                    raise GitHubReviewBridgeError(
                        f"cannot delete opposing tag {opp_ref}: caller intent {caller_nonce} is not "
                        f"strictly newer than opposing intent {opp_nonce} in PR #{binding.pr} reviews timeline"
                    )
            _delete_ref(runner, repository=repository, ref=opp_ref)
            continue

        if decision == OPERATOR_ACCEPT:
            if str(opp_payload.get("decision") or "").strip().lower() != REOPEN:
                raise GitHubReviewBridgeError(
                    f"cannot delete opposing review tag {opp_ref}: unexpected decision {opp_payload.get('decision')!r}"
                )
            if not opp_nonce or not caller_nonce:
                raise GitHubReviewBridgeError(
                    f"cannot delete opposing review tag {opp_ref} without established intent ordering "
                    f"(caller_nonce={caller_nonce!r}, opposing_nonce={opp_nonce!r})"
                )
            if opp_nonce not in timeline or caller_nonce not in timeline:
                raise GitHubReviewBridgeError(
                    f"cannot delete opposing review tag {opp_ref}: intent ordering cannot be proven "
                    f"from PR #{binding.pr} reviews timeline (timeline={timeline})"
                )
            opp_idx = max(i for i, n in enumerate(timeline) if n == opp_nonce)
            caller_idx = max(i for i, n in enumerate(timeline) if n == caller_nonce)
            if caller_idx <= opp_idx:
                raise GitHubReviewBridgeError(
                    f"cannot delete opposing review tag {opp_ref}: caller operator intent {caller_nonce} is not "
                    f"strictly newer than opposing intent {opp_nonce} in PR #{binding.pr} reviews timeline"
                )
            _delete_ref(runner, repository=repository, ref=opp_ref)
            continue

        if not opp_nonce or not caller_nonce:
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref} without established intent ordering "
                f"(caller_nonce={caller_nonce!r}, opposing_nonce={opp_nonce!r})"
            )
        if opp_nonce not in timeline or caller_nonce not in timeline:
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref}: intent ordering cannot be proven "
                f"from PR #{binding.pr} reviews timeline (timeline={timeline})"
            )
        opp_idx = max(i for i, n in enumerate(timeline) if n == opp_nonce)
        caller_idx = max(i for i, n in enumerate(timeline) if n == caller_nonce)
        if caller_idx <= opp_idx:
            raise GitHubReviewBridgeError(
                f"cannot delete opposing tag {opp_ref}: caller intent {caller_nonce} is not "
                f"strictly newer than opposing intent {opp_nonce} in PR #{binding.pr} reviews timeline"
            )
        _delete_ref(runner, repository=repository, ref=opp_ref)

    tag_name = review_proof_tag_name(decision=decision, head_sha=binding.head_sha)
    ref = f"refs/tags/{tag_name}"
    existing_info = _read_tag_payload(runner, repository=repository, ref=ref)
    if existing_info is not None:
        if existing_info.get("status") == "malformed":
            raise GitHubReviewBridgeError(
                f"cannot evaluate existing tag {ref}: tag payload is missing or malformed ({existing_info.get('detail', '')})"
            )
        target_commit = existing_info.get("target_commit")
        payload = existing_info.get("payload")
        if (
            target_commit == binding.head_sha.lower()
            and isinstance(payload, Mapping)
            and str(payload.get("task_id") or "").strip() == task_id
            and str(payload.get("actor") or "").strip() == actor
            and str(payload.get("decision") or "").strip().lower() == decision.lower()
            and str(payload.get("intent_nonce") or "").strip().lower() == caller_nonce
        ):
            return {**dict(existing_info["raw_ref"]), "created": False}

        # Check if caller has a strictly newer intent of the same decision
        if (
            caller_nonce
            and isinstance(payload, Mapping)
            and target_commit == binding.head_sha.lower()
        ):
            existing_nonce = str(payload.get("intent_nonce") or "").strip().lower()
            if existing_nonce:
                reviews = _reviews(runner, repository=repository, pr=binding.pr)
                timeline = []
                for rev in reviews:
                    parsed = _parse_review_marker(str(rev.get("body") or ""))
                    if (
                        parsed
                        and parsed["task"] == task_id
                        and parsed["head"] == binding.head_sha.lower()
                    ):
                        if parsed["intent"]:
                            timeline.append(parsed["intent"])
                if (
                    existing_nonce in timeline
                    and caller_nonce in timeline
                    and max(i for i, n in enumerate(timeline) if n == caller_nonce)
                    > max(i for i, n in enumerate(timeline) if n == existing_nonce)
                ):
                    _delete_ref(runner, repository=repository, ref=ref)
                else:
                    raise GitHubReviewBridgeError(
                        f"existing tag {ref} does not match caller intent: target={target_commit} payload={payload}"
                    )
            else:
                raise GitHubReviewBridgeError(
                    f"existing tag {ref} does not match caller intent: target={target_commit} payload={payload}"
                )
        else:
            raise GitHubReviewBridgeError(
                f"existing tag {ref} does not match caller intent: target={target_commit} payload={payload}"
            )

    tag_payload = {
        "task_id": task_id,
        "decision": decision,
        "actor": actor,
        "pr": binding.pr,
        "head_sha": binding.head_sha,
        "head_branch": binding.head_branch,
        "base": binding.base,
        "message": message,
    }
    if intent_nonce:
        tag_payload["intent_nonce"] = intent_nonce
    tag_message = json.dumps(tag_payload, ensure_ascii=False, sort_keys=True)
    created_tag = runner.run_json(
        ["gh", "api", "--method", "POST", f"repos/{repository}/git/tags", "--input", "-"],
        payload={
            "tag": tag_name,
            "message": tag_message,
            "object": binding.head_sha,
            "type": "commit",
            "tagger": {
                "name": "Pantheon Review Bridge",
                "email": "pantheon-review-bridge@noreply.local",
                "date": _utc_now(),
            },
        },
    )
    if not isinstance(created_tag, Mapping) or not created_tag.get("sha"):
        raise GitHubReviewBridgeError("GitHub did not return the review-proof tag object")
    created_ref = runner.run_json(
        ["gh", "api", "--method", "POST", f"repos/{repository}/git/refs", "--input", "-"],
        payload={"ref": ref, "sha": created_tag["sha"]},
    )
    if not isinstance(created_ref, Mapping) or created_ref.get("ref") != ref:
        raise GitHubReviewBridgeError("GitHub did not expose the pushed review-proof tag ref")
    return {**dict(created_ref), "created": True}


# The two current delivery repositories intentionally use different workflow
# display names (and filenames) for the same protected check. Keep this short
# compatibility set at the GitHub workflow boundary; task state and product
# code stay repository-agnostic.
CANONICAL_REVIEW_GATE_WORKFLOW_NAMES = frozenset(
    {"Canonical Review Gate", "Pantheon canonical review gate"}
)
BRANCH_CI_WORKFLOW_NAMES = frozenset({"Branch CI Gate"})
BRANCH_CI_REQUIRED_FULL_CONTEXTS = ("Smoke acceptance", "Service suites")
FULL_CI_DISPATCH_ACTIVE_STATUSES = frozenset(
    {"queued", "in_progress", "requested", "waiting", "pending"}
)
FULL_CI_DISPATCH_RECENT_MIN_INTERVAL_SECONDS = 10 * 60
FULL_CI_DISPATCH_TERMINAL_RETRYABLE_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out", "startup_failure", "stale"}
)
FULL_CI_STATUS_DISPATCHED = "dispatched"
FULL_CI_STATUS_NOT_DISPATCHED = "not_dispatched"
FULL_CI_STATUS_UNKNOWN = "unknown"
FULL_CI_STATUS_UNSUPPORTED = "unsupported"
FULL_CI_OUTCOME_INCOMPATIBLE_HEAD = "incompatible_head"
FULL_CI_RUNS_PER_PAGE = 100
FULL_CI_RUNS_MAX_PAGES = 10
WORKFLOW_DISPATCH_DELIVERY_CLASS_INPUT = "delivery_class"
WORKFLOW_DISPATCH_PRODUCT_DELIVERY_CLASS = "product"


def _incompatible_branch_ci_dispatch_reason(exc: Exception | str) -> str | None:
    """Return a short reason when HTTP 422 proves a legacy branch-ci.yml schema.

    Only matches confirmed GitHub workflow_dispatch schema-mismatch responses
    (HTTP 422 with no conflicting non-422 status code and no transport/server
    error phrase). Transient failures, auth/rate limits, missing refs, disabled
    workflows, and generic 422 responses return None so callers keep retrying.
    """

    text = str(exc or "").strip()
    if not text:
        return None
    codes = [int(m) for m in _HTTP_STATUS_CODE_RE.findall(text)]
    if codes and any(code != 422 for code in codes):
        return None
    text_lower = text.casefold()
    has_422 = (422 in codes) or bool(re.search(r"\b422\s+unprocessable\b", text_lower))
    if not has_422:
        return None
    for phrase in _SERVER_TRANSPORT_ERROR_PHRASES:
        if phrase in text_lower:
            return None
    if "no ref found" in text_lower or "workflow is disabled" in text_lower:
        return None
    if "unexpected inputs provided" in text_lower:
        return "unexpected inputs provided"
    if "required input" in text_lower and "promote_pr_number" in text_lower:
        return "required legacy input 'promote_pr_number' not provided"
    if (
        "does not have 'workflow_dispatch' trigger" in text_lower
        or 'does not have "workflow_dispatch" trigger' in text_lower
    ):
        return "workflow lacks 'workflow_dispatch' trigger"
    return None


def _is_incompatible_branch_ci_dispatch_error(exc: Exception | str) -> bool:
    """True when a dispatch error is a confirmed legacy branch-ci.yml HTTP 422."""

    return _incompatible_branch_ci_dispatch_reason(exc) is not None


@dataclass(frozen=True)
class FullCiDispatchState:
    status: str
    detail: str = ""
    workflow_id: str | None = None
    run_id: int | None = None
    run_status: str = ""
    run_conclusion: str = ""
    fetched_runs: tuple[Mapping[str, Any], ...] | None = None

    @property
    def is_succeeded(self) -> bool:
        return (
            self.status == FULL_CI_STATUS_DISPATCHED
            and self.run_status == "completed"
            and self.run_conclusion == "success"
        )


@dataclass(frozen=True)
class FullCiDispatchOutcome:
    status: str
    dispatched: bool | None
    detail: str = ""
    run_id: int | None = None


def _parse_iso_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _workflow_run_reference_time(run: Mapping[str, Any]) -> float | None:
    """Time that orders finished runs and starts their cooldown."""

    updated = _parse_iso_timestamp(run.get("updated_at"))
    return updated if updated is not None else _parse_iso_timestamp(run.get("created_at"))


def _workflow_run_matches_pr_head(
    run: Mapping[str, Any],
    *,
    pr_number: int,
    head_sha: str,
    head_branch: str = "",
) -> bool:
    """Return True if ``run`` is a ``workflow_dispatch`` for ``(pr_number, head_sha)``."""
    target_sha = str(head_sha or "").strip().lower()
    try:
        target_pr = int(pr_number)
    except (TypeError, ValueError):
        return False
    if target_pr <= 0 or not target_sha:
        return False
    run_event = str(run.get("event") or "").strip().lower()
    if run_event and run_event != "workflow_dispatch":
        return False
    run_head = str(run.get("head_sha") or "").strip().lower()
    if run_head and run_head != target_sha:
        return False
    title = str(run.get("display_title") or run.get("name") or "")
    pr_match = re.search(r"\bPR#(\d+)\b", title)
    if not pr_match or int(pr_match.group(1)) != target_pr:
        return False
    title_sha_match = re.search(r"\b([0-9a-f]{40})\b", title.lower())
    if title_sha_match and title_sha_match.group(1) != target_sha:
        return False
    if run_head != target_sha and not (
        title_sha_match and title_sha_match.group(1) == target_sha
    ):
        return False
    run_branch = str(run.get("head_branch") or "").strip()
    if run_branch.startswith("promote/"):
        return False
    if run_branch and head_branch and run_branch != head_branch:
        return False
    return True


def _branch_ci_workflow_id(
    runner: JsonRunner,
    *,
    repository: str,
) -> str | None:
    """Return the active Branch CI Gate workflow id, or None if absent.

    Repositories such as ``execute-plans`` do not expose ``Branch CI Gate``;
    returning None lets shared review-bridge callers skip full-CI dispatch
    cleanly while still failing closed on unreadable inventory or ambiguity.
    """

    payload = runner.run_json(
        ["gh", "api", f"repos/{repository}/actions/workflows?per_page=100"]
    )
    workflows = payload.get("workflows") if isinstance(payload, Mapping) else None
    if not isinstance(workflows, list):
        raise GitHubReviewBridgeError(
            "GitHub workflow inventory is unavailable for Branch CI dispatch"
        )
    candidates = [
        workflow
        for workflow in workflows
        if isinstance(workflow, Mapping)
        and str(workflow.get("name") or "").strip() in BRANCH_CI_WORKFLOW_NAMES
        and str(workflow.get("state") or "").strip().lower() == "active"
        and str(workflow.get("id") or "").strip().isdigit()
    ]
    if not candidates:
        return None
    if len(candidates) != 1:
        raise GitHubReviewBridgeError(
            "GitHub repository must expose at most one active "
            f"Branch CI Gate workflow; found {len(candidates)}"
        )
    return str(candidates[0]["id"])


def _list_branch_ci_runs(
    runner: JsonRunner, base_endpoint: str
) -> tuple[list[Mapping[str, Any]], str]:
    """Read every page of a runs listing: ``(runs, "")`` or ``([], problem)``."""

    runs: list[Mapping[str, Any]] = []
    seen_run_ids: set[int] = set()
    reported_total_count: int | None = None
    prev_page_runs: list[Mapping[str, Any]] | None = None
    no_progress_truncated = False
    hit_page_cap_without_total = False
    for page in range(1, FULL_CI_RUNS_MAX_PAGES + 1):
        endpoint = base_endpoint
        if page >= 2:
            endpoint = f"{base_endpoint}&page={page}"
        try:
            payload = runner.run_json(["gh", "api", endpoint])
        except Exception as exc:
            return [], f"Branch CI runs query failed (page {page}): {exc}"
        page_runs = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
        if not isinstance(page_runs, list):
            return [], f"Branch CI runs query returned malformed payload (page {page})"
        raw_total = payload.get("total_count")
        if raw_total is not None:
            if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0:
                return [], f"Branch CI runs query returned invalid total_count (page {page})"
            reported_total_count = (
                max(reported_total_count, raw_total)
                if reported_total_count is not None
                else raw_total
            )
        if not page_runs:
            break
        added_this_page = 0
        for item in page_runs:
            if not isinstance(item, Mapping):
                continue
            raw_id = item.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                if raw_id in seen_run_ids:
                    continue
                seen_run_ids.add(raw_id)
            elif isinstance(raw_id, str) and raw_id.isdigit():
                parsed_id = int(raw_id)
                if parsed_id in seen_run_ids:
                    continue
                seen_run_ids.add(parsed_id)
            runs.append(item)
            added_this_page += 1
        if page >= 2 and (added_this_page == 0 or page_runs == prev_page_runs):
            no_progress_truncated = True
            break
        prev_page_runs = page_runs
        if reported_total_count is not None:
            if len(runs) >= reported_total_count or page >= FULL_CI_RUNS_MAX_PAGES:
                break
        else:
            if len(page_runs) < FULL_CI_RUNS_PER_PAGE:
                break
            if page >= FULL_CI_RUNS_MAX_PAGES:
                hit_page_cap_without_total = True
                break
    is_truncated = (
        no_progress_truncated
        or hit_page_cap_without_total
        or (reported_total_count is not None and reported_total_count > len(runs))
    )
    if is_truncated:
        total_note = (
            f"{len(runs)} of {reported_total_count}"
            if reported_total_count is not None
            else f"{len(runs)}+, page cap {FULL_CI_RUNS_MAX_PAGES}"
        )
        return [], (
            f"Branch CI runs query was truncated ({total_note} runs); "
            "refusing to assume full CI state"
        )
    return runs, ""


def inspect_branch_ci_dispatch_state(
    runner: JsonRunner,
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    now: float | None = None,
    recent_min_interval_seconds: int = FULL_CI_DISPATCH_RECENT_MIN_INTERVAL_SECONDS,
) -> FullCiDispatchState:
    """Inspect whether full Branch CI Gate is already dispatched for ``(pr, head_sha)``.

    Distinguishes four states so callers never treat lookup failures or
    unconfirmed run states as "no run":
    - ``unsupported``: base != ``dev`` or repository has no active Branch CI Gate
    - ``dispatched``: active run (regardless of age), succeeded run, or
      confirmed terminal non-success run still inside the cooldown window
    - ``unknown``: workflow inventory/runs query failed, returned malformed or
      truncated JSON, or matched a run whose terminal state cannot be confirmed
    - ``not_dispatched``: query succeeded completely and confirmed no matching
      active, succeeded, recent-cooldown, or unconfirmed run
    """

    normalized = (
        binding if isinstance(binding, ReviewBinding) else ReviewBinding.from_mapping(binding)
    )
    if normalized.base != "dev":
        return FullCiDispatchState(
            status=FULL_CI_STATUS_UNSUPPORTED,
            detail=f"base {normalized.base!r} does not use dispatched full CI",
        )
    try:
        workflow_id = _branch_ci_workflow_id(runner, repository=repository)
    except Exception as exc:
        return FullCiDispatchState(
            status=FULL_CI_STATUS_UNKNOWN,
            detail=f"Branch CI workflow lookup failed: {exc}",
        )
    if workflow_id is None:
        return FullCiDispatchState(
            status=FULL_CI_STATUS_UNSUPPORTED,
            detail="repository has no active Branch CI Gate workflow",
        )
    runs, problem = _list_branch_ci_runs(
        runner,
        f"repos/{repository}/actions/workflows/{workflow_id}/runs"
        f"?event=workflow_dispatch&head_sha={normalized.head_sha}"
        f"&per_page={FULL_CI_RUNS_PER_PAGE}",
    )
    if problem:
        return FullCiDispatchState(
            status=FULL_CI_STATUS_UNKNOWN,
            detail=problem,
            workflow_id=workflow_id,
        )
    runs_snapshot = tuple(runs)
    current = time.time() if now is None else now
    active_matches: list[tuple[tuple[float, int, int], FullCiDispatchState]] = []
    terminal_matches: list[tuple[int, float | None, int | None, str, str]] = []
    unknown_matches: list[tuple[float | None, FullCiDispatchState]] = []
    for idx, run in enumerate(runs):
        if not isinstance(run, Mapping):
            continue
        if not _workflow_run_matches_pr_head(
            run,
            pr_number=normalized.pr,
            head_sha=normalized.head_sha,
            head_branch=normalized.head_branch,
        ):
            continue
        raw_id = run.get("id")
        run_id = int(raw_id) if isinstance(raw_id, (int, str)) and str(raw_id).isdigit() else None
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        created = _parse_iso_timestamp(run.get("created_at"))
        ref_ts = _workflow_run_reference_time(run)
        age = max(0.0, current - created) if created is not None else None
        if status in FULL_CI_DISPATCH_ACTIVE_STATUSES:
            age_note = f" ({int(age // 60)}m old)" if age is not None else ""
            sort_key = (
                ref_ts if ref_ts is not None else float("-inf"),
                run_id if run_id is not None else -1,
                -idx,
            )
            active_matches.append(
                (
                    sort_key,
                    FullCiDispatchState(
                        status=FULL_CI_STATUS_DISPATCHED,
                        detail=(
                            f"dispatched full CI run {run_id} for PR #{normalized.pr} "
                            f"({normalized.head_sha[:12]}) is {status}{age_note}"
                        ),
                        workflow_id=workflow_id,
                        run_id=run_id,
                        run_status=status,
                        run_conclusion="",
                        fetched_runs=runs_snapshot,
                    ),
                )
            )
            continue
        if status == "completed" and conclusion == "success":
            terminal_matches.append((-idx, ref_ts, run_id, conclusion, status))
            continue
        if (
            status == "completed"
            and conclusion in FULL_CI_DISPATCH_TERMINAL_RETRYABLE_CONCLUSIONS
        ):
            if ref_ts is None:
                unknown_matches.append(
                    (
                        None,
                        FullCiDispatchState(
                            status=FULL_CI_STATUS_UNKNOWN,
                            detail=(
                                f"full CI run {run_id} for PR #{normalized.pr} "
                                f"({normalized.head_sha[:12]}) ended as {conclusion} "
                                "without a usable timestamp; refusing to assume cooldown elapsed"
                            ),
                            workflow_id=workflow_id,
                            run_id=run_id,
                            run_status=status,
                            run_conclusion=conclusion,
                            fetched_runs=runs_snapshot,
                        ),
                    )
                )
                continue
            terminal_matches.append((-idx, ref_ts, run_id, conclusion, status))
            continue
        unknown_matches.append(
            (
                ref_ts,
                FullCiDispatchState(
                    status=FULL_CI_STATUS_UNKNOWN,
                    detail=(
                        f"full CI run {run_id} for PR #{normalized.pr} "
                        f"({normalized.head_sha[:12]}) has unconfirmed state "
                        f"(status={status or 'empty'}, conclusion={conclusion or 'empty'})"
                    ),
                    workflow_id=workflow_id,
                    run_id=run_id,
                    run_status=status,
                    run_conclusion=conclusion,
                    fetched_runs=runs_snapshot,
                ),
            )
        )
    if active_matches:
        return max(active_matches, key=lambda item: item[0])[1]
    latest_terminal: tuple[int, float | None, int | None, str, str] | None = None
    terminal_timestamps_complete = True
    if terminal_matches:
        if len(terminal_matches) > 1 and any(item[1] is None for item in terminal_matches):
            terminal_timestamps_complete = False
        else:
            latest_terminal = max(
                terminal_matches,
                key=lambda item: (
                    item[1] if item[1] is not None else float("-inf"),
                    item[2] if item[2] is not None else -1,
                    item[0],
                ),
            )
    if unknown_matches:
        newest_success_beats_unknown = (
            terminal_timestamps_complete
            and latest_terminal is not None
            and latest_terminal[3] == "success"
            and latest_terminal[1] is not None
            and all(u_ts is not None for u_ts, _ in unknown_matches)
            and latest_terminal[1] > max(u_ts for u_ts, _ in unknown_matches if u_ts is not None)
        )
        if not newest_success_beats_unknown:
            return unknown_matches[0][1]
    if terminal_matches:
        if not terminal_timestamps_complete or latest_terminal is None:
            return FullCiDispatchState(
                status=FULL_CI_STATUS_UNKNOWN,
                detail=(
                    f"multiple terminal full CI runs matched PR #{normalized.pr} "
                    f"({normalized.head_sha[:12]}) without usable timestamps; "
                    "refusing to determine latest outcome"
                ),
                workflow_id=workflow_id,
                fetched_runs=runs_snapshot,
            )
        _, latest_ts, latest_run_id, latest_conclusion, latest_status = latest_terminal
        if latest_conclusion == "success":
            return FullCiDispatchState(
                status=FULL_CI_STATUS_DISPATCHED,
                detail=(
                    f"dispatched full CI run {latest_run_id} for PR #{normalized.pr} "
                    f"({normalized.head_sha[:12]}) already succeeded"
                ),
                workflow_id=workflow_id,
                run_id=latest_run_id,
                run_status=latest_status,
                run_conclusion=latest_conclusion,
                fetched_runs=runs_snapshot,
            )
        if latest_ts is None:
            return FullCiDispatchState(
                status=FULL_CI_STATUS_UNKNOWN,
                detail=(
                    f"full CI run {latest_run_id} for PR #{normalized.pr} "
                    f"({normalized.head_sha[:12]}) ended as {latest_conclusion} "
                    "without a usable timestamp; refusing to assume cooldown elapsed"
                ),
                workflow_id=workflow_id,
                run_id=latest_run_id,
                run_status=latest_status,
                run_conclusion=latest_conclusion,
                fetched_runs=runs_snapshot,
            )
        ref_age = max(0.0, current - latest_ts)
        if ref_age < recent_min_interval_seconds:
            return FullCiDispatchState(
                status=FULL_CI_STATUS_DISPATCHED,
                detail=(
                    f"full CI run {latest_run_id} for PR #{normalized.pr} "
                    f"({normalized.head_sha[:12]}) ended as {latest_conclusion} "
                    f"{int(ref_age // 60)}m ago"
                ),
                workflow_id=workflow_id,
                run_id=latest_run_id,
                run_status=latest_status,
                run_conclusion=latest_conclusion,
                fetched_runs=runs_snapshot,
            )
        return FullCiDispatchState(
            status=FULL_CI_STATUS_NOT_DISPATCHED,
            detail=(
                f"confirmed no active/recent Branch CI dispatch for PR #{normalized.pr} "
                f"({normalized.head_sha[:12]}); latest run {latest_run_id} ended as "
                f"{latest_conclusion} {int(ref_age // 60)}m ago"
            ),
            workflow_id=workflow_id,
            run_id=latest_run_id,
            run_status=latest_status,
            run_conclusion=latest_conclusion,
            fetched_runs=runs_snapshot,
        )
    return FullCiDispatchState(
        status=FULL_CI_STATUS_NOT_DISPATCHED,
        detail=(
            f"confirmed no active/recent Branch CI dispatch for PR #{normalized.pr} "
            f"({normalized.head_sha[:12]})"
        ),
        workflow_id=workflow_id,
        fetched_runs=runs_snapshot,
    )


def _confirm_branch_ci_dispatch_absent(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    state: FullCiDispatchState,
) -> FullCiDispatchOutcome | None:
    """Re-read this head from the repository runs view just before a POST.

    One workflow-runs answer can omit a run, or list it before its PR title is
    set. Returns None only when this second read-only view lists every run
    ``state`` matched with the same identity, attempt, outcome and reference
    time, holds no other run of this PR, and leaves no run of this head and
    branch unidentified.
    """

    def unconfirmed(reason: str) -> FullCiDispatchOutcome:
        return FullCiDispatchOutcome(
            status="unknown",
            dispatched=False,
            detail=(
                f"pre-dispatch confirmation for PR #{binding.pr} "
                f"({binding.head_sha[:12]}): {reason}"
            ),
        )

    # A dispatched run is titled with its PR and/or head SHA.
    def identified(run: Mapping[str, Any]) -> bool:
        title = str(run.get("display_title") or run.get("name") or "")
        return bool(re.search(r"\bPR#\d+\b|\b[0-9a-fA-F]{40}\b", title))

    # A run of this head and branch with neither yet may be ours, whatever its
    # state: its identity is unknown, not someone else's.
    def undecided(run: Mapping[str, Any]) -> bool:
        return (
            str(run.get("event") or "workflow_dispatch") == "workflow_dispatch"
            and str(run.get("head_sha") or binding.head_sha).lower() == binding.head_sha
            and str(run.get("head_branch") or binding.head_branch) == binding.head_branch
            and not identified(run)
        )

    listed, problem = _list_branch_ci_runs(
        runner,
        f"repos/{repository}/actions/runs"
        f"?event=workflow_dispatch&head_sha={binding.head_sha}"
        f"&per_page={FULL_CI_RUNS_PER_PAGE}",
    )
    if problem:
        return unconfirmed(problem)

    def matches(run: Mapping[str, Any]) -> bool:
        return _workflow_run_matches_pr_head(
            run,
            pr_number=binding.pr,
            head_sha=binding.head_sha,
            head_branch=binding.head_branch,
        )

    def signature(run: Mapping[str, Any]) -> tuple[str, ...]:
        return (
            *(
                str(run.get(key) or "")
                for key in ("id", "run_attempt", "status", "conclusion")
            ),
            str(_workflow_run_reference_time(run)),
        )

    known = {
        signature(run)[0]: signature(run)
        for run in state.fetched_runs or ()
        if matches(run)
    }
    pending_ids = {str(run.get("id") or "") for run in state.fetched_runs or () if undecided(run)}
    seen_ids: set[str] = set()
    for run in listed:
        if str(run.get("workflow_id") or state.workflow_id) != state.workflow_id:
            continue
        current = signature(run)
        raw_id = current[0]
        seen_ids.add(raw_id)
        if identified(run):
            pending_ids.discard(raw_id)
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        live_or_green = status in FULL_CI_DISPATCH_ACTIVE_STATUSES or (
            status == "completed" and conclusion == "success"
        )
        if matches(run):
            if known.get(raw_id) == current:
                continue
            if live_or_green:
                return FullCiDispatchOutcome(
                    status="dispatched",
                    dispatched=True,
                    detail=(
                        f"full CI run {raw_id} for PR #{binding.pr} "
                        f"({binding.head_sha[:12]}) is {conclusion or status} in the "
                        "repository runs view; not dispatching again"
                    ),
                    run_id=int(raw_id) if raw_id.isdigit() else None,
                )
            return unconfirmed(f"run {raw_id} differs from the workflow runs view")
        if raw_id in known:
            return unconfirmed(f"run {raw_id} is no longer identified as this PR's")
        if undecided(run):
            return unconfirmed(f"run {raw_id} has no PR identity yet")
    if pending_ids:
        return unconfirmed(
            f"run {', '.join(sorted(pending_ids))} of the workflow runs view "
            "still cannot be told apart from this PR"
        )
    if known.keys() - seen_ids:
        return unconfirmed("a run of this head is missing from the repository runs view")
    return None


def dispatch_branch_ci_if_needed(
    runner: JsonRunner,
    *,
    repository: str,
    binding: Mapping[str, Any] | ReviewBinding,
    now: float | None = None,
    prechecked_state: FullCiDispatchState | None = None,
    recover: bool = False,
) -> FullCiDispatchOutcome:
    """Dispatch full ``Branch CI Gate`` only when confirmed ``not_dispatched``.

    Approvals, operator accepts and labels only start the first run of a
    ``(pr, head)``, so replaying them never re-runs it. ``recover`` is for the
    integrator, which classifies the earlier failure and bounds the retries.
    """

    normalized = (
        binding if isinstance(binding, ReviewBinding) else ReviewBinding.from_mapping(binding)
    )
    state = prechecked_state or inspect_branch_ci_dispatch_state(
        runner, repository=repository, binding=normalized, now=now
    )
    if state.status == FULL_CI_STATUS_UNSUPPORTED:
        return FullCiDispatchOutcome(
            status="unsupported",
            dispatched=None,
            detail=state.detail,
        )
    if state.status == FULL_CI_STATUS_DISPATCHED or (
        state.status == FULL_CI_STATUS_NOT_DISPATCHED
        and state.run_id is not None
        and not recover
    ):
        return FullCiDispatchOutcome(
            status="dispatched",
            dispatched=True,
            detail=state.detail,
            run_id=state.run_id,
        )
    if state.status == FULL_CI_STATUS_UNKNOWN:
        return FullCiDispatchOutcome(
            status="unknown",
            dispatched=False,
            detail=state.detail,
        )
    if not state.workflow_id:
        return FullCiDispatchOutcome(
            status="unknown",
            dispatched=False,
            detail="missing Branch CI workflow id after dispatch-state check",
        )
    held = _confirm_branch_ci_dispatch_absent(
        runner, repository=repository, binding=normalized, state=state
    )
    if held is not None:
        return held
    try:
        runner.run_json(
            [
                "gh",
                "api",
                "--method",
                "POST",
                f"repos/{repository}/actions/workflows/{state.workflow_id}/dispatches",
                "--input",
                "-",
            ],
            payload={
                "ref": normalized.head_branch,
                "inputs": {
                    "expected_head_sha": normalized.head_sha,
                    "pr_number": str(normalized.pr),
                    "base_ref": normalized.base,
                },
            },
        )
    except GitHubReviewBridgeError as exc:
        incompatible_reason = _incompatible_branch_ci_dispatch_reason(exc)
        if incompatible_reason is not None:
            return FullCiDispatchOutcome(
                status=FULL_CI_OUTCOME_INCOMPATIBLE_HEAD,
                dispatched=False,
                detail=(
                    f"PR #{normalized.pr} ({normalized.head_sha[:12]}) head branch "
                    f"{normalized.head_branch!r} carries an incompatible legacy "
                    f".github/workflows/branch-ci.yml ({incompatible_reason}, HTTP 422); "
                    f"refresh the PR branch from {normalized.base}, push a new head, "
                    "and re-handoff for review."
                ),
            )
        return FullCiDispatchOutcome(
            status="dispatch_failed",
            dispatched=False,
            detail=str(exc)[:600],
        )
    return FullCiDispatchOutcome(
        status="dispatched_now",
        dispatched=True,
        detail=(
            f"dispatched Branch CI Gate for PR #{normalized.pr} "
            f"({normalized.head_sha[:12]})"
        ),
    )


def _dispatch_branch_ci_workflow(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    required: bool = True,
    prechecked_state: FullCiDispatchState | None = None,
    recover: bool = False,
) -> bool:
    """Dispatch full ``Branch CI Gate`` on the exact PR head branch with dedup.

    Only applies to PRs targeting ``dev`` (``master`` PRs still run via the
    native ``pull_request`` trigger). Returns ``True`` when a dispatch POST
    succeeded or a matching run was already dispatched, ``False`` when the
    repo/base does not use dispatched full CI (or on error when
    ``required=False``), and raises on ``unknown`` / ``dispatch_failed`` when
    ``required=True``.
    """

    outcome = dispatch_branch_ci_if_needed(
        runner,
        repository=repository,
        binding=binding,
        prechecked_state=prechecked_state,
        recover=recover,
    )
    if outcome.status == "unsupported":
        return False
    if outcome.status in {"dispatched", "dispatched_now"}:
        return True
    if outcome.status == FULL_CI_OUTCOME_INCOMPATIBLE_HEAD:
        if required:
            raise IncompatibleBranchCiWorkflowError(outcome.detail)
        return False
    if required:
        raise GitHubReviewBridgeError(outcome.detail)
    return False


def _canonical_review_gate_workflow_id(
    runner: JsonRunner,
    *,
    repository: str,
) -> str:
    """Return the active canonical-gate workflow id for this repository.

    Pantheon and execute-plans intentionally use different workflow filenames.
    The protected check's display name is the shared contract, while a filename
    is repository-local implementation detail. Dispatching by GitHub's stable
    workflow id keeps a proof-tag retry on the same repository that owns the
    reviewed PR.
    """

    payload = runner.run_json(
        ["gh", "api", f"repos/{repository}/actions/workflows?per_page=100"]
    )
    workflows = payload.get("workflows") if isinstance(payload, Mapping) else None
    if not isinstance(workflows, list):
        raise GitHubReviewBridgeError(
            "GitHub workflow inventory is unavailable for canonical review dispatch"
        )
    candidates = [
        workflow
        for workflow in workflows
        if isinstance(workflow, Mapping)
        and str(workflow.get("name") or "").strip()
        in CANONICAL_REVIEW_GATE_WORKFLOW_NAMES
        and str(workflow.get("state") or "").strip().lower() == "active"
        and str(workflow.get("id") or "").strip().isdigit()
    ]
    if len(candidates) != 1:
        raise GitHubReviewBridgeError(
            "GitHub repository must expose exactly one active "
            f"canonical review-gate workflow; found {len(candidates)}"
        )
    return str(candidates[0]["id"])


def _dispatch_canonical_review_gate_workflow(
    runner: JsonRunner,
    *,
    repository: str,
    binding: ReviewBinding,
    required: bool = True,
) -> None:
    """Best-effort: wake the Canonical Review Gate workflow so it re-reads
    the tag just pushed and posts its own, correctly-attributed status.

    Pushing the review-proof tag is necessary but not sufficient. GitHub
    pins the "Pantheon canonical review gate" required context to whichever
    identity has historically posted it -- in practice, this workflow's own
    GITHUB_TOKEN-authenticated run. A status this process posts from a
    personal-token host (e.g. _submit_required_status, above) does not
    satisfy the required check even though it looks identical in a plain
    status listing -- verified empirically against a live PR: the status
    shows success, but GitHub's own mergeable_state stays blocked until the
    workflow itself runs again. None of that workflow's pull_request event
    types fire from a bare tag push, so dispatch it explicitly here.
    Dispatch against `binding.base` (the PR's base branch, e.g. "dev"), not
    `binding.head_branch`. GitHub's workflow-dispatch API validates that the
    workflow_dispatch trigger exists in the workflow file AS IT EXISTS ON THE
    TARGET REF being dispatched -- not on the default branch. A task branch
    created before this trigger existed (or during any later regression that
    dropped it, e.g. a stale-branch squash-merge reverting the file) does not
    carry it in its own history, so dispatching against that branch 422s with
    "Workflow does not have 'workflow_dispatch' trigger" even though the
    workflow definitively has that trigger on dev right now -- verified
    empirically against a live, indefinitely-stuck PR. The checked-out ref
    only supplies the script file to run; canonical_review_gate_ci.py acts
    entirely on the explicit --head-ref/--head-sha inputs below regardless of
    what commit is physically checked out, so targeting the base branch is
    always correct and always has the current trigger definition.

    Normal reviewer decisions treat dispatch as best-effort because their
    proof is already durable. A carried approval is different: it exists only
    to make the successor's required check re-evaluate, so its caller passes
    ``required=True`` and must fail closed if the dispatch cannot be made.
    """

    try:
        workflow_id = _canonical_review_gate_workflow_id(
            runner,
            repository=repository,
        )
        command = [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repository}/actions/workflows/{workflow_id}/dispatches",
            "--input",
            "-",
        ]
        payload = {
            "ref": binding.base,
            "inputs": {
                "head_ref": binding.head_branch,
                "head_sha": binding.head_sha,
            },
        }
        try:
            runner.run_json(command, payload=payload)
        except GitHubReviewBridgeError as exc:
            # execute-plans declares delivery_class as a required dispatch
            # input, whereas Pantheon's workflow derives it from the PR label.
            # Retry only for GitHub's explicit missing-input response; any
            # other dispatch error remains fail-closed for required callers.
            if (
                f"Required input '{WORKFLOW_DISPATCH_DELIVERY_CLASS_INPUT}' not provided"
                not in str(exc)
            ):
                raise
            payload["inputs"][WORKFLOW_DISPATCH_DELIVERY_CLASS_INPUT] = (
                WORKFLOW_DISPATCH_PRODUCT_DELIVERY_CLASS
            )
            runner.run_json(command, payload=payload)
    except GitHubReviewBridgeError:
        if required:
            raise


def validate_operator_acceptance_evidence(
    value: Mapping[str, Any],
    *,
    repository: str,
    actor: str,
    binding: Mapping[str, Any] | ReviewBinding,
    intent_nonce: str | None = None,
) -> dict[str, Any]:
    """Validate one durable, non-review Human/Ops exact-head acceptance.

    This is intentionally separate from ``validate_result_evidence``: a
    reviewer bridge result and an operator acceptance have different
    authority.  Treating the latter as a reviewer result would make the
    audit trail lie about what happened.
    """

    repository = _require_repository_slug(repository)
    accepted = binding if isinstance(binding, ReviewBinding) else ReviewBinding.from_mapping(binding)
    expected = {
        "repository": repository,
        "pr": accepted.pr,
        "head_sha": accepted.head_sha,
        "head_branch": accepted.head_branch,
        "base": accepted.base,
        "decision": OPERATOR_ACCEPT,
        "actor": "Human/Ops",
        "mode": "operator_exact_head",
    }
    try:
        observed_pr = int(value.get("pr") or 0)
    except (TypeError, ValueError) as exc:
        raise GitHubReviewBridgeError("operator acceptance has an invalid PR number") from exc
    observed = {
        "repository": str(value.get("repository") or "").strip(),
        "pr": observed_pr,
        "head_sha": str(value.get("head_sha") or "").strip().lower(),
        "head_branch": str(value.get("head_branch") or "").strip(),
        "base": str(value.get("base") or "").strip(),
        "decision": str(value.get("decision") or "").strip(),
        "actor": str(value.get("actor") or "").strip(),
        "mode": str(value.get("mode") or "").strip(),
    }
    if actor != "Human/Ops" or observed != expected:
        raise GitHubReviewBridgeError(
            f"operator acceptance exact-head mismatch: expected={expected!r} observed={observed!r}"
        )
    if intent_nonce is not None and str(value.get("intent_nonce") or "") != intent_nonce:
        raise GitHubReviewBridgeError("operator acceptance intent nonce mismatch")
    expected_ref = f"refs/tags/{operator_acceptance_proof_tag_name(head_sha=accepted.head_sha)}"
    if str(value.get("operator_acceptance_proof_ref") or "").strip() != expected_ref:
        raise GitHubReviewBridgeError("operator acceptance proof ref mismatch")
    frozen_base_sha = str(value.get("frozen_base_sha") or "").strip().lower()
    current_base_sha = str(value.get("current_base_sha") or "").strip().lower()
    if frozen_base_sha or current_base_sha:
        expected_frozen_base_sha = str(
            binding.get("base_sha") if isinstance(binding, Mapping) else ""
        ).strip().lower()
        if (
            not OID_RE.fullmatch(frozen_base_sha)
            or not OID_RE.fullmatch(current_base_sha)
            or (
                expected_frozen_base_sha
                and frozen_base_sha != expected_frozen_base_sha
            )
        ):
            raise GitHubReviewBridgeError("operator acceptance base evidence mismatch")
    return dict(value)


def bridge_operator_acceptance(
    *,
    repository: str,
    task_id: str,
    actor: str,
    message: str,
    binding: Mapping[str, Any] | ReviewBinding,
    intent_nonce: str = "",
    current_admission: ReviewAdmissionBinding | None = None,
    runner: JsonRunner | None = None,
) -> dict[str, Any]:
    """Publish an operator acceptance proof without creating a PR review.

    The caller has already revalidated the frozen review-admission binding.
    We still verify the PR's current exact identity before the GitHub write,
    then publish a distinct tag and re-dispatch the gate from the base branch.
    """

    repository = _require_repository_slug(repository)
    task_id = str(task_id or "").strip()
    if not task_id:
        raise GitHubReviewBridgeError("operator acceptance requires a task id")
    if actor != "Human/Ops":
        raise GitHubReviewBridgeError("operator acceptance requires Human/Ops")
    normalized = binding if isinstance(binding, ReviewBinding) else ReviewBinding.from_mapping(binding)
    nonce = str(intent_nonce or "").strip().lower()
    if nonce and not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise GitHubReviewBridgeError("operator acceptance intent nonce must be 32 lowercase hex")
    client = runner or GhJsonRunner()
    snapshot = _pr_snapshot(
        client,
        repository=repository,
        binding=normalized,
        allowed_states=frozenset({"OPEN"}),
    )
    proof = _push_review_proof_tag(
        client,
        repository=repository,
        binding=normalized,
        task_id=task_id,
        actor=actor,
        decision=OPERATOR_ACCEPT,
        message=message,
        intent_nonce=nonce,
    )
    _dispatch_canonical_review_gate_workflow(
        client,
        repository=repository,
        binding=normalized,
        required=True,
    )
    full_ci_dispatched: bool | None = None
    full_ci_dispatch_error = ""
    try:
        dispatched = _dispatch_branch_ci_workflow(
            client,
            repository=repository,
            binding=normalized,
            required=True,
        )
        if dispatched:
            full_ci_dispatched = True
    except GitHubReviewBridgeError as exc:
        full_ci_dispatched = False
        full_ci_dispatch_error = str(exc)[:600]
        print(
            f"warning: failed to dispatch full Branch CI Gate for PR #{normalized.pr} "
            f"({normalized.head_sha[:12]}): {full_ci_dispatch_error}",
            file=sys.stderr,
        )
    result = {
        "repository": repository,
        "pr": normalized.pr,
        "head_sha": normalized.head_sha,
        "head_branch": normalized.head_branch,
        "base": normalized.base,
        "decision": OPERATOR_ACCEPT,
        "actor": actor,
        "mode": "operator_exact_head",
        "operator_acceptance_proof_ref": str(proof.get("ref") or "") or None,
        "pr_url": str(snapshot.get("url") or "") or None,
        "recorded_at": _utc_now(),
        "intent_nonce": nonce,
    }
    if full_ci_dispatched is not None:
        result["full_ci_dispatched"] = full_ci_dispatched
    if full_ci_dispatch_error:
        result["full_ci_dispatch_error"] = full_ci_dispatch_error
    if current_admission is not None:
        frozen_base_sha = (
            str(binding.get("base_sha") or "").strip().lower()
            if isinstance(binding, Mapping)
            else ""
        )
        if not OID_RE.fullmatch(frozen_base_sha):
            raise GitHubReviewBridgeError(
                "operator acceptance requires frozen base evidence"
            )
        result.update(
            {
                "frozen_base_sha": frozen_base_sha,
                "current_base_sha": current_admission.base_sha,
            }
        )
    result = {key: value for key, value in result.items() if value not in (None, "")}
    validate_operator_acceptance_evidence(
        result,
        repository=repository,
        actor=actor,
        binding=binding,
        intent_nonce=nonce if nonce else None,
    )
    return result


def bridge_review_decision(
    *,
    repository: str,
    task_id: str,
    actor: str,
    decision: str,
    message: str,
    binding: Mapping[str, Any] | ReviewBinding,
    intent_nonce: str = "",
    identity: str = IDENTITY_INDEPENDENT,
    runner: JsonRunner | None = None,
) -> BridgeResult:
    """Record one governed decision on the exact GitHub PR head."""

    repository = _require_repository_slug(repository)
    task_id = str(task_id or "").strip()
    actor = str(actor or "").strip()
    decision = str(decision or "").strip().lower()
    if not task_id:
        raise GitHubReviewBridgeError("GitHub review bridge requires a task id")
    if not actor:
        raise GitHubReviewBridgeError("GitHub review bridge requires an actor")
    if decision not in DECISIONS:
        raise GitHubReviewBridgeError(
            f"GitHub review bridge decision must be one of {sorted(DECISIONS)}"
        )
    if not isinstance(identity, str) or identity not in IDENTITIES:
        raise GitHubReviewBridgeError(
            f"GitHub review bridge identity must be one of {sorted(IDENTITIES)}"
        )
    intent_nonce = str(intent_nonce or "").strip().lower()
    if intent_nonce and not re.fullmatch(r"[0-9a-f]{32}", intent_nonce):
        raise GitHubReviewBridgeError("review intent nonce must be 32 lowercase hex")
    normalized_binding = (
        binding
        if isinstance(binding, ReviewBinding)
        else ReviewBinding.from_mapping(binding)
    )
    runner = runner or GhJsonRunner()
    pr = _pr_snapshot(
        runner,
        repository=repository,
        binding=normalized_binding,
        allowed_states=frozenset({"OPEN"}),
    )
    pr_url = str(pr.get("url") or "").strip()
    marker = _review_marker(
        task_id=task_id,
        actor=actor,
        decision=decision,
        head_sha=normalized_binding.head_sha,
        intent_nonce=intent_nonce,
    )
    body = _review_body(
        task_id=task_id,
        actor=actor,
        decision=decision,
        head_sha=normalized_binding.head_sha,
        message=message,
        intent_nonce=intent_nonce,
    )

    review: dict[str, Any] | None = None
    review_error = ""
    try:
        review = _submit_review(
            runner,
            repository=repository,
            binding=normalized_binding,
            body=body,
            marker=marker,
            decision=decision,
            task_id=task_id,
            intent_nonce=intent_nonce,
            actor=actor,
            identity=identity,
        )
    except GitHubReviewBridgeError as exc:
        review_error = str(exc)[:600]

    if review is None:
        raise GitHubReviewBridgeError(
            "Governed task decision was not recorded as a GitHub review"
            + (f": {review_error}" if review_error else "")
        )

    # Push the git-native proof tag.
    proof_ref = _push_review_proof_tag(
        runner,
        repository=repository,
        binding=normalized_binding,
        task_id=task_id,
        actor=actor,
        decision=decision,
        message=message,
        intent_nonce=intent_nonce,
    )
    review_proof_ref = str(proof_ref.get("ref") or "") or None

    if decision in (APPROVE, REOPEN):
        _dispatch_canonical_review_gate_workflow(
            runner,
            repository=repository,
            binding=normalized_binding,
            required=True,
        )

    full_ci_dispatched: bool | None = None
    full_ci_dispatch_error = ""
    if decision == APPROVE:
        try:
            dispatched = _dispatch_branch_ci_workflow(
                runner,
                repository=repository,
                binding=normalized_binding,
                required=True,
            )
            if dispatched:
                full_ci_dispatched = True
        except GitHubReviewBridgeError as exc:
            full_ci_dispatched = False
            full_ci_dispatch_error = str(exc)[:600]
            print(
                f"warning: failed to dispatch full Branch CI Gate for PR #{normalized_binding.pr} "
                f"({normalized_binding.head_sha[:12]}): {full_ci_dispatch_error}",
                file=sys.stderr,
            )

    mode = "pull_request_review"

    result = BridgeResult(
        repository=repository,
        pr=normalized_binding.pr,
        head_sha=normalized_binding.head_sha,
        head_branch=normalized_binding.head_branch,
        base=normalized_binding.base,
        decision=decision,
        actor=actor,
        mode=mode,
        github_review_id=int(review.get("id")) if review and review.get("id") else None,
        status_id=None,
        status_context=None,
        status_state=None,
        review_proof_ref=review_proof_ref,
        pr_url=pr_url,
        recorded_at=_utc_now(),
        intent_nonce=intent_nonce,
        review_error="",
        full_ci_dispatched=full_ci_dispatched,
        full_ci_dispatch_error=full_ci_dispatch_error,
    )
    validate_result_evidence(
        result.as_dict(),
        repository=repository,
        actor=actor,
        decision=decision,
        binding=normalized_binding,
        intent_nonce=intent_nonce if intent_nonce else None,
    )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bridge a governed task decision to an exact GitHub PR head."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--decision", choices=sorted(DECISIONS), required=True)
    parser.add_argument("--message", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--head-branch", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--intent-nonce", default="")
    parser.add_argument("--identity", choices=sorted(IDENTITIES), default=IDENTITY_INDEPENDENT)
    return parser


def _build_dispatch_full_ci_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deduplicated dispatch of full Branch CI Gate for a PR head."
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--head-branch", required=True)
    parser.add_argument("--base", default="dev")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "dispatch-full-ci":
        dargs = _build_dispatch_full_ci_parser().parse_args(args_list[1:])
        repository = _require_repository_slug(dargs.repository)
        binding = ReviewBinding.from_mapping(
            {
                "pr": dargs.pr,
                "head_sha": dargs.head_sha,
                "head_branch": dargs.head_branch,
                "base": dargs.base,
            }
        )
        outcome = dispatch_branch_ci_if_needed(
            GhJsonRunner(),
            repository=repository,
            binding=binding,
        )
        print(
            json.dumps(
                {
                    "status": outcome.status,
                    "dispatched": outcome.dispatched,
                    "detail": outcome.detail,
                    "run_id": outcome.run_id,
                },
                sort_keys=True,
            )
        )
        if outcome.status in {
            "unknown",
            "dispatch_failed",
            FULL_CI_OUTCOME_INCOMPATIBLE_HEAD,
        }:
            print(f"::error::{outcome.detail}", file=sys.stderr)
            return 1
        return 0
    args = build_parser().parse_args(args_list)
    result = bridge_review_decision(
        repository=args.repository,
        task_id=args.task_id,
        actor=args.actor,
        decision=args.decision,
        message=args.message,
        binding={
            "pr": args.pr,
            "head_sha": args.head_sha,
            "head_branch": args.head_branch,
            "base": args.base,
        },
        intent_nonce=args.intent_nonce,
        identity=args.identity,
    )
    print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
