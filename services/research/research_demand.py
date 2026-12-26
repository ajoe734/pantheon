"""Persona-written research demands (research_demand.v1), kept by the research owner.

The persona's daily pool cycle writes a demand; this owner stores, de-duplicates,
serves, satisfies and expires it. Nothing here chooses candidates or creates
capital bindings. A demand is satisfied only by a member that joined the same
persona's pool after the demand was created, and expires 30 days after creation.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator

from services.knowledge.case_file import Caller, CaseFileError, Owners, Subject, compose_case_file
from services.research.retrieval_influence import (
    ResearchRetrievalInfluenceError, ResearchRetrievalInfluenceStore, demand_case_file_influence,
)

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "research_demand.v1.schema.json"
DEMAND_TTL = timedelta(days=30)
# A closed (expired or satisfied) demand keeps its readable receipts, but the heavy gate and artifact bodies
# of its template attempts are dropped after this long. One attempt is about 17 KB with them, under 1 KB without.
CLOSED_COMPACT_AFTER = timedelta(days=60)
_COMPACTED_ATTEMPT_KEYS = ("template_id", "family_id", "family_trial_count", "template_checksum", "demand_ref",
                           "persona_id", "tenant_id", "paper_only", "dataset_id", "boundary_symbols",
                           "symbols_without_inputs", "status", "registration", "registry_id", "baseline_ref",
                           "mechanism_status", "attempt_day", "reused_from", "summary")


MATCH_EVALUATION_LIMIT = 16


class DemandError(ValueError):
    pass


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))


def validate_demand(record: Mapping[str, Any]) -> None:
    errors = sorted(e.message for e in _validator().iter_errors(record))
    if errors:
        raise DemandError("; ".join(errors))


def is_demand_expired(row: Mapping[str, Any], *, now: datetime) -> bool:
    """Return True when an open demand has reached or passed its expiry instant."""
    return row.get("status") == "open" and _parse(row["expires_at"]) <= now


def is_demand_open(row: Mapping[str, Any], *, now: datetime) -> bool:
    """Return True when a demand is open and strictly before its expiry instant."""
    return row.get("status") == "open" and _parse(row["expires_at"]) > now


def _compact_attempts_copy(row: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return a copy of ``row`` with long-closed template attempts compacted, plus whether anything changed."""
    discovery = row.get("discovery")
    template_search = discovery.get("template_search") if isinstance(discovery, Mapping) else None
    attempts = template_search.get("attempts") if isinstance(template_search, Mapping) else None
    if not isinstance(attempts, Mapping):
        return dict(row), False
    compacted_attempts: dict[str, Any] = {}
    changed = False
    for key, attempt in attempts.items():
        if isinstance(attempt, Mapping) and ("gate" in attempt or "artifact" in attempt):
            compacted_attempts[key] = {**{k: attempt[k] for k in _COMPACTED_ATTEMPT_KEYS if k in attempt}, "compacted": True}
            changed = True
        else:
            compacted_attempts[key] = attempt
    if not changed:
        return dict(row), False
    projected = dict(row)
    projected["discovery"] = {**discovery, "template_search": {**template_search, "attempts": compacted_attempts}}
    return projected, True


def project_demand(row: Mapping[str, Any], *, now: datetime) -> tuple[dict[str, Any], bool]:
    """Pure read/write projection of expiry and closed-attempt compaction without mutating inputs or disk."""
    projected = dict(row)
    changed = False
    if is_demand_expired(projected, now=now):
        projected["status"] = "expired"
        changed = True
    if projected.get("status") != "open" and _parse(projected["expires_at"]) + CLOSED_COMPACT_AFTER <= now:
        projected, compacted = _compact_attempts_copy(projected)
        changed = changed or compacted
    return projected, changed


def _reopen_refused_matches(discovery: dict[str, Any], requests: Any) -> None:
    """Forget a ``no_eligible_template`` outcome once the same match arrives with different families.

    That refusal spent no family trial and judged only the families it was given. ``registered`` and
    ``gate_rejected`` outcomes come from real evaluations and stay final.
    """
    search = discovery.get("template_search")
    evaluations = search.get("match_evaluations") if isinstance(search, Mapping) else None
    if not evaluations or not isinstance(requests, list):
        return
    kept = dict(evaluations)
    for request in requests:
        if not isinstance(request, Mapping):
            continue
        outcome = kept.get(request.get("match_id"))
        families = {str(f).lower() for f in request.get("families") or [] if f}
        if (families and isinstance(outcome, Mapping) and outcome.get("status") == "no_eligible_template"
                and families != set(outcome.get("families") or [])):
            del kept[request["match_id"]]
    discovery["template_search"] = {**search, "match_evaluations": kept}


class ResearchDemandStore:
    """Tenant-partitioned JSON document store with a cross-process lock."""

    def __init__(self, path: Path | str, *, now=None, influence_store=None) -> None:
        self.path = Path(path)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.influence_store = influence_store or ResearchRetrievalInfluenceStore(self.path.parent)

    def _attach_case_file(self, record: dict[str, Any]) -> None:
        """Compose as the configured service; request bodies cannot supply identity or citations."""
        case_file, reason = None, None
        families = record["tried_families"]
        try:
            if not families:
                raise CaseFileError("strategy_families_missing")
            case_file = compose_case_file(
                Subject(decision_type="research_demand", tenant_id=record["tenant_id"],
                        persona_id=record["persona_id"], strategy_family=families[0],
                        strategy_families=tuple(families), missing_datasets=tuple(record["missing_datasets"])),
                Caller(actor_id=os.getenv("RESEARCH_CASE_FILE_ACTOR_ID", ""),
                       actor_roles=tuple(r.strip() for r in os.getenv("RESEARCH_CASE_FILE_ACTOR_ROLES", "").split(",")
                                         if r.strip()), session_id=record["demand_id"],
                       # The research-owned demand record being persisted.
                       source_event_id=record["demand_id"]),
                # Dedicated read-only Search principal (falls back to the default key only if it is not configured);
                # the evolution executor composes through its own Owners.from_env() and gains nothing.
                Owners.from_env(token_keys={"search": "RESEARCH_CASE_FILE_SEARCH_READ_TOKEN"}), now=self._now,
            )
            influence = demand_case_file_influence(record, case_file)
        except (CaseFileError, ResearchRetrievalInfluenceError) as exc:
            reason = "case_file_" + exc.reason if isinstance(exc, CaseFileError) else str(exc)
            case_file = None
            influence = demand_case_file_influence(record, None, unavailable_reason=reason)
        except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
            reason = f"case_file_composition_failed:{type(exc).__name__}"
            case_file = None
            influence = demand_case_file_influence(record, None, unavailable_reason=reason)
        record.update(case_file=case_file,
                      case_file_id=case_file["case_file_id"] if case_file else None,
                      case_file_digest=case_file["digest"] if case_file else None,
                      case_file_unavailable_reason=reason,
                      retrieval_influence_id=influence.retrieval_id, retrieval_influence=influence.to_dict(),
                      retrieval_influence_unavailable_reason=None)
        # The demand retains the canonical snapshot even if the secondary
        # influence index cannot be written. Never silently drop that failure.
        try:
            self.influence_store.create_record(influence)
        except OSError as exc:
            record["retrieval_influence_unavailable_reason"] = f"influence_store_unavailable:{type(exc).__name__}"

    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(self.path.suffix + ".lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def _load(self) -> list[dict[str, Any]]:
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return []
        return json.loads(text) if text.strip() else []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(rows, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def _expire(self, rows: list[dict[str, Any]]) -> bool:
        changed = False
        now = self._now()
        for i, row in enumerate(rows):
            projected, row_changed = project_demand(row, now=now)
            if row_changed:
                rows[i] = projected
                changed = True
        return changed

    @staticmethod
    def _compact_attempts(row: dict[str, Any]) -> bool:
        """Drop the gate and artifact bodies of a long closed demand's attempts; keep the readable receipt."""
        attempts = ((row.get("discovery") or {}).get("template_search") or {}).get("attempts")
        changed = False
        for key, attempt in (attempts or {}).items():
            if isinstance(attempt, dict) and ("gate" in attempt or "artifact" in attempt):
                attempts[key] = {**{k: attempt[k] for k in _COMPACTED_ATTEMPT_KEYS if k in attempt}, "compacted": True}
                changed = True
        return changed

    def open(self, tenant_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """Create a demand unless this persona already has an open one for the same short measure."""
        now = self._now()
        persona_id, measure = str(body.get("persona_id") or ""), str(body.get("short_measure") or "")
        digest = hashlib.sha256(json.dumps([tenant_id, persona_id, measure, _iso(now)]).encode()).hexdigest()[:20]
        record = {
            "schema_version": "research_demand.v1", "demand_id": "rd-" + digest,
            "tenant_id": tenant_id, "persona_id": persona_id,
            "mandate": body.get("mandate"), "missing_datasets": list(body.get("missing_datasets") or []),
            "tried_families": sorted(set(body.get("tried_families") or [])),
            "short_measure": measure, "pool_version": body.get("pool_version"),
            "evidence_ref": body.get("evidence_ref"), "status": "open",
            "created_at": _iso(now), "expires_at": _iso(now + DEMAND_TTL),
            "satisfied_at": None, "satisfied_by": None,
        }
        validate_demand(record)
        lock = self._locked()
        try:
            rows = self._load()
            changed = self._expire(rows)
            for row in rows:
                if (row["tenant_id"], row["persona_id"], row["short_measure"], row["status"]) == \
                        (tenant_id, persona_id, measure, "open"):
                    if changed:
                        self._save(rows)
                    return {**row, "created": False}
            self._attach_case_file(record)
            validate_demand(record)
            rows.append(record)
            self._save(rows)
            return {**record, "created": True}
        finally:
            lock.close()

    def list(self, tenant_id: str, persona_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        now = self._now()
        rows = [project_demand(r, now=now)[0] for r in self._load()]
        return [r for r in rows if r["tenant_id"] == tenant_id
                and (persona_id is None or r["persona_id"] == persona_id)
                and (status is None or r["status"] == status)]

    def reconcile(self, tenant_id: str, persona_id: str, members: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Satisfy open demands from members that joined after the demand; expire old ones."""
        lock = self._locked()
        try:
            rows = self._load()
            changed = self._expire(rows)
            for row in rows:
                if (row["tenant_id"], row["persona_id"], row["status"]) != (tenant_id, persona_id, "open"):
                    continue
                joined = [m for m in members if m.get("joined_at") and _parse(m["joined_at"]) > _parse(row["created_at"])]
                if joined:
                    first = min(joined, key=lambda m: _parse(m["joined_at"]))
                    row.update(status="satisfied", satisfied_at=_iso(self._now()), satisfied_by=first["artifact_ref"])
                    changed = True
            if changed:
                self._save(rows)
            return [r for r in rows if r["tenant_id"] == tenant_id and r["persona_id"] == persona_id]
        finally:
            lock.close()

    def record_discovery(self, tenant_id: str, demand_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
        """Record one discovery run on an open demand.

        ``record`` carries ``run_at``, ``matched``/``excluded`` counts, an optional ``reason`` and
        ``actions`` (receipts). An action already recorded for the same ``(match_id, action)`` is
        kept as first recorded, so a later run never repeats or overwrites an executed receipt.
        """
        lock = self._locked()
        try:
            rows = self._load()
            changed = self._expire(rows)
            for row in rows:
                if row["tenant_id"] != tenant_id or row["demand_id"] != demand_id:
                    continue
                if row["status"] != "open":
                    if changed:
                        self._save(rows)
                    raise DemandError(f"demand {demand_id} is {row['status']}, not open")
                known = dict(row.get("discovery") or {})
                actions = list(known.get("actions") or [])
                index = {(a.get("match_id"), a.get("action")): i for i, a in enumerate(actions)}
                run_at = record.get("run_at")
                for action in record.get("actions") or []:
                    key = (action.get("match_id"), action.get("action"))
                    attempt = {"run_at": run_at, "status": action.get("status"), "reason": action.get("reason")}
                    if key not in index:
                        index[key] = len(actions)
                        actions.append({**action, "attempts": [attempt]})
                        continue
                    kept = actions[index[key]]
                    history = list(kept.get("attempts") or [{"run_at": None, "status": kept.get("status"), "reason": kept.get("reason")}])
                    if kept.get("status") != "failed":
                        continue  # an executed receipt is authoritative: never repeated, never overwritten
                    # a failed attempt stays in the history; a later outcome (success or failure) becomes current
                    actions[index[key]] = {**action, "attempts": history + [attempt]}
                _reopen_refused_matches(known, record.get("match_requests"))
                row["discovery"] = {
                    **known,
                    "actions": actions,
                    "last_run": {k: v for k, v in record.items() if k != "actions"},
                    "run_count": int(known.get("run_count") or 0) + 1,
                }
                validate_demand(row)
                self._save(rows)
                return dict(row)
            if changed:
                self._save(rows)
            raise DemandError(f"demand {demand_id} not found")
        finally:
            lock.close()

    def record_template_search(self, tenant_id: str, demand_id: str, record: Mapping[str, Any],
                               *, tried_families=()) -> dict[str, Any]:
        """Merge template receipts independently of external-text discovery actions."""
        lock = self._locked()
        try:
            rows = self._load()
            changed = self._expire(rows)
            for row in rows:
                if (row["tenant_id"], row["demand_id"]) != (tenant_id, demand_id):
                    continue
                if row["status"] != "open":
                    if changed:
                        self._save(rows)
                    raise DemandError(f"demand {demand_id} is {row['status']}, not open")
                discovery = dict(row.get("discovery") or {})
                previous = discovery.get("template_search") or {}
                attempts = dict(previous.get("attempts") or {})
                attempts.update(record.get("attempts") or {})
                merged = {**record, "attempts": attempts}
                evaluations = {**(previous.get("match_evaluations") or {}), **(record.get("match_evaluations") or {})}
                if evaluations:  # bounded: only the newest outcomes of a demand are kept
                    merged["match_evaluations"] = dict(list(evaluations.items())[-MATCH_EVALUATION_LIMIT:])
                discovery["template_search"] = merged
                # This run may have started before the latest discovery: its refusals must not come back.
                _reopen_refused_matches(discovery, (discovery.get("last_run") or {}).get("match_requests"))
                row["discovery"] = discovery
                row["tried_families"] = sorted(set(row["tried_families"]) | set(tried_families))
                validate_demand(row)
                self._save(rows)
                return dict(row)
            if changed:
                self._save(rows)
            raise DemandError(f"demand {demand_id} not found")
        finally:
            lock.close()
