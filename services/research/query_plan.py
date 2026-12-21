"""Weekly, deterministic collector proposals. Application is a reviewed policy PR.

Only persona demand mandate/dataset fields enter vocabulary matching. Neither
fetched documents nor model output is an input. The collector has no write path
back to this store, and this module never writes fetch-policy.json.
"""
from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from services.research.research_demand import _parse as _parse_demand_time, is_demand_open

COLLECTOR_DIR = Path(__file__).resolve().parents[2] / "deploy" / "collector"
QUERY_VOCABULARY_PATH = COLLECTOR_DIR / "query_vocabulary.json"
FETCH_POLICY_PATH = COLLECTOR_DIR / "fetch-policy.json"
QUERY_SOURCE_IDS = ("collector-gdelt", "collector-paper-arxiv", "collector-paper-openalex")


class QueryPlanError(ValueError):
    pass


def _read_inputs():
    try:
        vocabulary_bytes = QUERY_VOCABULARY_PATH.read_bytes()
        policy_bytes = FETCH_POLICY_PATH.read_bytes()
        vocabulary, policy = json.loads(vocabulary_bytes), json.loads(policy_bytes)
        terms = vocabulary["terms"]
        if vocabulary["schema_version"] != "collector_query_vocabulary.v1" or not isinstance(terms, dict) or not terms:
            raise ValueError("invalid fixed vocabulary")
        for term, aliases in terms.items():
            if (not isinstance(term, str) or not term or any(c in term for c in '\"():*')
                    or not isinstance(aliases, list) or not aliases
                    or not all(isinstance(alias, str) and alias for alias in aliases)):
                raise ValueError("invalid fixed vocabulary entry")
        for sid in QUERY_SOURCE_IDS:
            current = policy["sources"][sid]["query_terms"]
            if (not isinstance(current, list) or not 1 <= len(current) <= 12
                    or not all(isinstance(t, str) and t in terms for t in current)
                    or len(set(current)) != len(current)):
                raise ValueError(f"invalid query_terms for {sid}")
        return terms, policy, policy_bytes, vocabulary_bytes
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise QueryPlanError("query proposal unavailable: missing or invalid committed vocabulary/policy") from exc


def _matches(alias: str, text: str) -> bool:
    # Latin aliases match whole words ("value" must not match "devalue").
    # Chinese aliases can be embedded in a sentence without word separators.
    if alias.isascii():
        return re.search(r"(?<!\w)" + re.escape(alias.casefold()) + r"(?!\w)", text) is not None
    return alias.casefold() in text


def build_proposal(
    tenant_id: str, demands: list[Mapping[str, Any]], *, now: datetime, week: str | None = None
) -> dict[str, Any] | None:
    open_demands = sorted((d for d in demands if d.get("tenant_id") == tenant_id and is_demand_open(d, now=now)),
                          key=lambda d: d["demand_id"])
    if not open_demands:
        return None
    terms, policy, policy_bytes, vocabulary_bytes = _read_inputs()
    matches: dict[str, list[str]] = {}
    for demand in open_demands:
        text = " ".join([str(demand.get("mandate") or ""), *demand.get("missing_datasets", [])]).casefold()
        for term, aliases in terms.items():
            if any(_matches(alias, text) for alias in aliases):
                matches.setdefault(term, []).append(demand["demand_id"])
    ranked = sorted(matches, key=lambda term: (-len(matches[term]), term))
    changes, patch = {}, []
    # Deep copy the policy; only the three API query_terms fields may change.
    candidate = json.loads(policy_bytes)
    for sid in QUERY_SOURCE_IDS:
        before = policy["sources"][sid]["query_terms"]
        after = before + [term for term in ranked if term not in before][:12 - len(before)]
        if before != after:
            changes[sid] = {"before": before, "after": after}
            path = f"/sources/{sid}/query_terms"
            patch.extend([{"op": "test", "path": path, "value": before},
                          {"op": "replace", "path": path, "value": after}])
            candidate["sources"][sid]["query_terms"] = after
    candidate_text = json.dumps(candidate, ensure_ascii=False, indent=2) + "\n" if changes else policy_bytes.decode()
    diff = "".join(difflib.unified_diff(policy_bytes.decode().splitlines(keepends=True), candidate_text.splitlines(keepends=True),
                                      fromfile="a/deploy/collector/fetch-policy.json", tofile="b/deploy/collector/fetch-policy.json"))
    year, week_num, _ = now.isocalendar()
    return {
        "schema_version": "collector_query_plan.v1", "week": week or f"{year}-W{week_num:02d}",
        "tenant_id": tenant_id, "demand_ids": [d["demand_id"] for d in open_demands],
        "matched_terms": matches, "changes": changes, "json_patch": patch, "fetch_policy_diff": diff,
        "policy_sha256": hashlib.sha256(policy_bytes).hexdigest(),
        "vocabulary_sha256": hashlib.sha256(vocabulary_bytes).hexdigest(),
        "status": "proposed" if changes else "no_change", "paper_only": True,
        "application": "Coordinator reviews this diff, rechecks open demands and the policy/vocabulary hashes, opens a fetch-policy.json PR, then deploys the merged policy. No automatic application.",
    }


def _proposal_digest(proposal: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(proposal, sort_keys=True).encode()).hexdigest()


def _history_entry(old: Mapping[str, Any]) -> dict[str, Any]:
    plan = old["query_plan"]
    return {"revision": plan["revision"], "status": plan["status"], "demand_ids": plan["demand_ids"],
            "changes": plan["changes"], "fetch_policy_diff": plan["fetch_policy_diff"],
            "content_sha256": plan["content_sha256"], "updated_at": old["updated_at"]}


def withdraw_task_projection(old: Mapping[str, Any], *, updated_at: str) -> dict[str, Any]:
    """Return a withdrawn ``no_change`` task revision without mutating ``old`` or touching disk."""
    plan = dict(old["query_plan"], demand_ids=[], matched_terms={}, changes={}, json_patch=[], fetch_policy_diff="",
                status="no_change", revision=old["query_plan"]["revision"] + 1,
                withdrawn_reason="no open persona demand remains (satisfied or expired)")
    plan.pop("content_sha256", None)
    plan["content_sha256"] = _proposal_digest(plan)
    return dict(old, status="no_change", updated_at=updated_at, source_refs=[], query_plan=plan,
                history=[*old.get("history", []), _history_entry(old)])


def _next_task_revision(old: Mapping[str, Any], proposal: Mapping[str, Any], *, updated_at: str) -> dict[str, Any]:
    digest = _proposal_digest(proposal)
    if old["query_plan"].get("content_sha256") == digest:
        return dict(old)
    next_plan = dict(proposal, content_sha256=digest, revision=old["query_plan"]["revision"] + 1)
    return dict(
        old,
        status=next_plan["status"],
        updated_at=updated_at,
        source_refs=[{"type": "research_demand", "id": did} for did in next_plan["demand_ids"]],
        query_plan=next_plan,
        history=[*old.get("history", []), _history_entry(old)],
    )


def _projection_updated_at(
    old: Mapping[str, Any],
    tenant_demands: list[Mapping[str, Any]],
    recorded_ids: list[str],
    *,
    now: datetime,
) -> str:
    by_id = {d.get("demand_id"): d for d in tenant_demands if d.get("demand_id")}
    close_times: list[datetime] = []
    for did in recorded_ids:
        row = by_id.get(did)
        if not row or is_demand_open(row, now=now):
            continue
        ts_raw = row.get("satisfied_at") if row.get("status") == "satisfied" else row.get("expires_at")
        if isinstance(ts_raw, str) and ts_raw:
            close_times.append(_parse_demand_time(ts_raw))
    if not close_times:
        return now.isoformat()
    effective = max(close_times)
    old_updated_raw = old.get("updated_at")
    if isinstance(old_updated_raw, str) and old_updated_raw:
        effective = max(effective, _parse_demand_time(old_updated_raw))
    return effective.isoformat()


def project_query_plan_task(old: Mapping[str, Any], demands: list[Mapping[str, Any]], *, now: datetime) -> dict[str, Any]:
    """Pure read-time projection of demand expiry/closure against a stored query-plan task."""
    plan = old["query_plan"]
    recorded_ids = list(plan.get("demand_ids") or [])
    if not recorded_ids:
        return dict(old)
    tenant_id = old["tenant_id"]
    tenant_demands = [d for d in demands if d.get("tenant_id") == tenant_id]
    open_by_id = {d["demand_id"]: d for d in tenant_demands if is_demand_open(d, now=now)}
    remaining = [open_by_id[did] for did in recorded_ids if did in open_by_id]
    if len(remaining) == len(recorded_ids):
        return dict(old)
    updated_at = _projection_updated_at(old, tenant_demands, recorded_ids, now=now)
    if not remaining:
        return withdraw_task_projection(old, updated_at=updated_at)
    proposal = build_proposal(tenant_id, remaining, now=now, week=plan.get("week"))
    if proposal is None:
        return withdraw_task_projection(old, updated_at=updated_at)
    return _next_task_revision(old, proposal, updated_at=updated_at)


class QueryPlanStore:
    """One durable proposal per tenant/ISO week; refresh as that week's demands change.

    Identical inputs are idempotent across daily cycle runs/restarts. A changed
    proposal has a new content hash and revision and needs a fresh policy review.
    Read-only task projections cannot be dispatched as research executions.
    """

    def __init__(self, path: Path | str, *, now=None):
        self.path = Path(path)
        self._now = now or (lambda: datetime.now(timezone.utc))

    def _load(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def refresh(self, tenant_id: str, demands: list[Mapping[str, Any]]) -> dict[str, Any] | None:
        now = self._now()
        proposal = build_proposal(tenant_id, demands, now=now)
        if proposal is None:
            return self._withdraw(tenant_id, now)
        digest = _proposal_digest(proposal)
        task_id = "collector-query-plan-" + hashlib.sha256(tenant_id.encode()).hexdigest()[:20] + "-" + proposal["week"]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = self._load()
            changed = False
            for tid, other in list(records.items()):
                if tid == task_id or other.get("tenant_id") != tenant_id:
                    continue
                projected = project_query_plan_task(other, demands, now=now)
                if projected["query_plan"]["revision"] != other["query_plan"]["revision"]:
                    records[tid] = dict(projected, updated_at=now.isoformat())
                    changed = True
            old = records.get(task_id)
            if old and old["query_plan"]["content_sha256"] == digest:
                if changed:
                    self._write(records)
                return old
            timestamp = now.isoformat()
            if old:
                task = _next_task_revision(old, proposal, updated_at=timestamp)
            else:
                proposal_with_meta = dict(proposal, content_sha256=digest, revision=1)
                task = {
                    "id": task_id, "task_id": task_id, "tenant_id": tenant_id, "task_type": "collector_query_plan",
                    "title": f"Collector query proposal {proposal['week']}",
                    "objective": "Review the exact collector API fetch-policy diff from open persona demands.",
                    "status": proposal_with_meta["status"], "created_by": "persona-demand-cycle",
                    "created_at": timestamp, "updated_at": timestamp,
                    "source_refs": [{"type": "research_demand", "id": did} for did in proposal_with_meta["demand_ids"]],
                    "query_plan": proposal_with_meta,
                }
            records[task_id] = task
            self._write(records)
            return task

    def _write(self, records):
        fd, temporary = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(records, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _withdraw(self, tenant_id: str, now: datetime) -> dict[str, Any] | None:
        """No open demand remains: publish a no-change revision with no demand-derived patch.

        Applies to every still-active proposal of the tenant (any ISO week); the previous
        revision (demand ids, diff) is kept under ``history`` as evidence.
        """
        if not self.path.exists():
            return None
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = self._load()
            latest, changed = None, False
            timestamp = now.isoformat()
            for task_id, old in records.items():
                if old["tenant_id"] != tenant_id:
                    continue
                latest = old
                if not old["query_plan"]["demand_ids"]:
                    continue
                latest = records[task_id] = withdraw_task_projection(old, updated_at=timestamp)
                changed = True
            if changed:
                self._write(records)
            return latest

    def project_task(self, task: Mapping[str, Any], demands: list[Mapping[str, Any]]) -> dict[str, Any]:
        """Project demand expiry onto ``task`` purely in memory."""
        return project_query_plan_task(task, demands, now=self._now())

    def tenants(self) -> list[str]:
        return sorted({t["tenant_id"] for t in self._load().values()})

    def task_snapshot(self) -> dict[str, Any]:
        records = self._load()
        if not isinstance(records, dict):
            raise QueryPlanError("Invalid collector task map")
        return records

    def list_tasks(self):
        return list(self.task_snapshot().values())

    def get_task(self, task_id: str):
        return self._load().get(task_id)
