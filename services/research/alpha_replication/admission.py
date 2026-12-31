"""Tenant-scoped ReplicationAdmission store.

Provides durable, reviewed admission for StrategySpecs to enter the Alpha Replication loop.
Seed files or unreviewed discovery cannot directly trigger replication; only explicit,
reviewed ReplicationAdmission records are admitted into the queue.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


def _utc_now(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _require_text(value: Any, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field_name} is required")
    return text


def _admission_key(entry: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(entry.get("tenant_id") or ""),
        str(entry.get("strategy_spec_id") or entry.get("registry_id") or ""),
    )


class ReplicationAdmissionStore:
    """Process-safe durable store for reviewed ReplicationAdmission records."""

    def __init__(self, data_dir: str | Path) -> None:
        self._data_dir = Path(data_dir)
        self._path = self._data_dir / "replication_admissions.jsonl"
        self._legacy_json_path = self._data_dir / "admissions.json"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self._path.with_suffix(".lock")
        self._lock = threading.Lock()

    @contextmanager
    def _lock_context(self):
        with self._lock:
            with self._lock_path.open("w", encoding="utf-8") as lock_handle:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def create_admission(
        self,
        payload: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record an explicit, reviewed ReplicationAdmission.

        Duplicate admissions for the same (tenant_id, strategy_spec_id) return the existing entry
        if binding fields match, or raise ValueError if immutable review parameters conflict.
        """
        tenant_id = _require_text(payload.get("tenant_id"), "tenant_id")
        strategy_spec_id = _require_text(
            payload.get("strategy_spec_id") or payload.get("registry_id"),
            "strategy_spec_id",
        )
        strategy_id = _require_text(payload.get("strategy_id"), "strategy_id")
        spec_version = _require_text(
            payload.get("spec_version") or payload.get("strategy_spec_version") or payload.get("version"),
            "spec_version",
        )
        checksum = _require_text(payload.get("checksum"), "checksum")
        approval_decision_id = _require_text(
            payload.get("approval_decision_id"),
            "approval_decision_id",
        )
        approver = _require_text(payload.get("approver"), "approver")
        requested_by = _require_text(
            payload.get("requested_by") or payload.get("approver"),
            "requested_by",
        )
        mode = str(payload.get("mode") or "initial").strip().lower()
        if mode not in ("initial", "revalidation"):
            raise ValueError(f"Invalid admission mode: {mode!r}; must be 'initial' or 'revalidation'")

        review_ref = str(payload.get("review_ref") or f"review://{approval_decision_id}").strip()
        timestamp = _utc_now(now)

        with self._lock_context():
            entries = self._read()
            for entry in entries:
                if _admission_key(entry) == (tenant_id, strategy_spec_id):
                    # Check for binding conflicts
                    if (
                        entry.get("strategy_id") != strategy_id
                        or entry.get("spec_version") != spec_version
                        or entry.get("checksum") != checksum
                        or entry.get("approval_decision_id") != approval_decision_id
                    ):
                        raise ValueError(
                            f"ReplicationAdmission binding conflict for tenant_id={tenant_id!r}, "
                            f"strategy_spec_id={strategy_spec_id!r}"
                        )
                    return dict(entry)

            admission_id = str(payload.get("admission_id") or f"adm-{uuid.uuid4().hex[:12]}")
            new_entry: dict[str, Any] = {
                "admission_id": admission_id,
                "tenant_id": tenant_id,
                "strategy_spec_id": strategy_spec_id,
                "strategy_id": strategy_id,
                "spec_version": spec_version,
                "checksum": checksum,
                "approval_decision_id": approval_decision_id,
                "approver": approver,
                "approved_at": str(payload.get("approved_at") or timestamp),
                "requested_by": requested_by,
                "review_ref": review_ref,
                "mode": mode,
                "status": "admitted",
                "created_at": timestamp,
            }
            entries.append(new_entry)
            self._rewrite_durable(entries)
            return dict(new_entry)

    def get_admission(self, tenant_id: str, strategy_spec_id: str) -> dict[str, Any] | None:
        with self._lock_context():
            entries = self._read()
            target = (_require_text(tenant_id, "tenant_id"), _require_text(strategy_spec_id, "strategy_spec_id"))
            for entry in entries:
                if _admission_key(entry) == target:
                    return dict(entry)
            return None

    def list_admissions(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock_context():
            entries = self._read()
            if tenant_id is not None:
                entries = [e for e in entries if e.get("tenant_id") == tenant_id]
            return [dict(e) for e in entries]

    def tenant_snapshot(self, tenant_id: str) -> tuple[set[str], list[dict[str, Any]]]:
        """Read source identities and admissions at one cut, before queue joins."""
        tenant_id = _require_text(tenant_id, "tenant_id")
        with self._lock_context():
            entries = self._read()
        specs = {_require_text(e.get("strategy_spec_id"), "strategy_spec_id")
                 for e in entries if e.get("tenant_id") == tenant_id}
        return specs, [dict(e) for e in entries if e.get("tenant_id") == tenant_id]

    def _read(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        if self._path.exists():
            for line in self._path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                payload = json.loads(line)
                if isinstance(payload, dict):
                    entries.append(payload)
                    seen.add(_admission_key(payload))
        if self._legacy_json_path.exists():
            raw = self._legacy_json_path.read_text(encoding="utf-8").strip()
            if raw:
                parsed = json.loads(raw)
                items = (
                    list(parsed.values())
                    if isinstance(parsed, dict)
                    else (parsed if isinstance(parsed, list) else [])
                )
                for item in items:
                    if isinstance(item, dict):
                        key = _admission_key(item)
                        if key not in seen:
                            entries.append(item)
                            seen.add(key)
        return entries

    def _rewrite_durable(self, entries: list[dict[str, Any]]) -> None:
        content = "\n".join(
            json.dumps(entry, ensure_ascii=True, sort_keys=True) for entry in entries
        ) + "\n"
        temp_path = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
        try:
            with temp_path.open("w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._path)
            directory_fd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception as exc:
            raise RuntimeError(f"Failed to write admission entries: {exc}") from exc
        finally:
            if temp_path.exists():
                temp_path.unlink()


class CardAdmissionError(RuntimeError):
    """A card-derived StrategySpec could not be admitted or its pass registered."""


def _card_wiring(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    spec = (entry.get("metadata") or {}).get("strategy_spec") or {}
    wiring = (spec.get("metadata") or {}).get("card_wiring")
    return wiring if isinstance(wiring, Mapping) else {}


def _card_strategy_inputs(entry_or_spec: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
    """Extract ``strategy_logic.inputs`` from a card Registry entry or StrategySpec."""
    if not isinstance(entry_or_spec, Mapping):
        return ()
    meta = entry_or_spec.get("metadata")
    spec = (
        meta.get("strategy_spec")
        if isinstance(meta, Mapping) and isinstance(meta.get("strategy_spec"), Mapping)
        else entry_or_spec
    )
    artifact = spec.get("strategy_artifact")
    if not isinstance(artifact, Mapping):
        spec_meta = spec.get("metadata")
        artifact = spec_meta.get("strategy_artifact") if isinstance(spec_meta, Mapping) else None
    logic = artifact.get("strategy_logic") if isinstance(artifact, Mapping) else None
    inputs = logic.get("inputs") if isinstance(logic, Mapping) else None
    return inputs if isinstance(inputs, Sequence) and not isinstance(inputs, (str, bytes)) else ()


def card_unserved_datasets(entry_or_spec: Mapping[str, Any]) -> tuple[str, ...]:
    """Sorted unique datasets in a card's ``strategy_logic.inputs`` not carried by the gate market."""
    from services.research import template_demand_search as tds

    return tds.unserved_gate_market_datasets(_card_strategy_inputs(entry_or_spec))


def card_fundamental_coverage_gaps(
    entry_or_spec: Mapping[str, Any],
    market: Mapping[str, Any] | None,
    *,
    dataset: Mapping[str, Any] | None = None,
    load_mixed: bool = False,
) -> list[dict[str, Any]]:
    """Check loaded coverage without extra I/O during the controller's post-admission tally."""
    from services.research import template_demand_search as tds

    return tds.gate_market_fundamental_coverage_gaps(
        _card_strategy_inputs(entry_or_spec),
        market,
        dataset=dataset,
        load_mixed=load_mixed,
    )


def card_fundamental_coverage_reason(
    entry_or_spec: Mapping[str, Any],
    market: Mapping[str, Any] | None,
    *,
    dataset: Mapping[str, Any] | None = None,
) -> str | None:
    """Formatted ``needs_data:...`` reason when any fundamental input lacks pre-IS coverage of every filer."""
    from services.research import template_demand_search as tds

    return tds.format_fundamental_coverage_reason(
        card_fundamental_coverage_gaps(entry_or_spec, market, dataset=dataset, load_mixed=True)
    )


def needs_data_missing_datasets(reason: str) -> list[str]:
    """Extract unique sorted dataset names from either static or coverage ``needs_data:...`` reasons."""
    text = str(reason or "").strip()
    if not text.startswith("needs_data:"):
        return []
    datasets: set[str] = set()
    for raw_clause in text.split(";"):
        clause = raw_clause.strip()
        if not clause:
            continue
        if clause.startswith("needs_data:"):
            clause = clause.removeprefix("needs_data:").strip()
        head = clause.split(":", 1)[0].strip()
        if not head:
            continue
        for part in head.split(","):
            token = part.strip()
            if not token:
                continue
            ds = token.split(".", 1)[0].strip()
            if ds:
                datasets.add(ds)
    return sorted(datasets)


class CardSpecAdmissionOwner:
    """Research-owned admission of a card-derived StrategySpec (paper research only).

    Design D03 / SD-RESEARCH-ADMISSION-AUTHORITY-20261115 (standing decision P-4:
    inside paper, adding strategies needs no approval): Research creates the
    ReplicationAdmission only for a spec whose card wiring is ``gate_ready`` AND
    that the existing discovery scorer (``matcher``) matched to an open persona
    demand. The approval is a real Governance decision proposed by the research
    proposer principal and decided by the distinct automated paper gate principal
    through ``registrar`` (the template path's owner-call plumbing). Unmatched
    specs stay drafts; no human item is created and nothing is approved without
    the Governance decision.
    """

    def __init__(self, *, registrar: Any, store: ReplicationAdmissionStore,
                 matcher: Callable[[Mapping[str, Any], Mapping[str, Any]], bool],
                 readiness: Callable[[Mapping[str, Any], Mapping[str, Any]], str | None] | None = None) -> None:
        if registrar.proposer_id == registrar.gate_id:
            raise CardAdmissionError("proposer_and_gate_principals_must_differ")
        self._r, self._store, self._matcher = registrar, store, matcher
        # readiness(entry, demand) -> None when the card can be evaluated now, else a readable reason. Asked after
        # the demand match and before the Governance proposal, so no card is approved while its data is unavailable.
        self._readiness = readiness

    def admit(self, entry: Mapping[str, Any], demands: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        registry_id = str(entry.get("registry_id") or "")
        wiring = _card_wiring(entry)
        if entry.get("artifact_type") != "strategy_spec" or wiring.get("status") != "gate_ready":
            return {"status": "draft", "reason": str(wiring.get("reason") or "not_card_gate_ready"),
                    "registry_id": registry_id}
        missing_datasets = card_unserved_datasets(entry)
        if missing_datasets:
            return {
                "status": "draft",
                "reason": "needs_data:" + ",".join(missing_datasets),
                "registry_id": registry_id,
            }
        tenant_id = str((entry.get("metadata") or {}).get("tenant_id") or "")
        demand = next((d for d in demands
                       if d.get("tenant_id") == tenant_id and self._matcher(entry, d)), None)
        if demand is None:
            return {"status": "draft", "reason": "no_open_demand_match", "registry_id": registry_id}
        # A card whose stored binding cannot re-derive its artifact would be rejected at registration, after
        # Governance and queue writes. Hold it here; "held" (not "draft") keeps it visible in the tick results.
        spec_meta = ((entry.get("metadata") or {}).get("strategy_spec") or {}).get("metadata") or {}
        try:
            verify_card_artifact_identity(entry, spec_meta.get("strategy_artifact") or {})
        except CardAdmissionError as exc:
            return {"status": "held", "reason": str(exc), "registry_id": registry_id}
        existing = self._store.get_admission(tenant_id, registry_id)
        if existing is not None:
            return {"status": "admitted", "admission": existing, "registry_id": registry_id}
        if self._readiness is not None:
            not_ready = self._readiness(entry, demand)
            if not_ready:
                status = "draft" if str(not_ready).startswith("needs_data:") else "deferred"
                return {"status": status, "reason": not_ready, "registry_id": registry_id}
        else:
            not_ready = card_fundamental_coverage_reason(entry, None)
            if not_ready:
                return {"status": "draft", "reason": not_ready, "registry_id": registry_id}

        import hashlib, urllib.parse
        r = self._r
        checksum = str(entry["checksum"])
        approval_id = "apv-card-" + hashlib.sha256(
            f"{tenant_id}:{demand['demand_id']}:{registry_id}:{checksum}".encode()).hexdigest()[:24]
        approval_url = f"{r.governance_url}/api/governance/approvals/{urllib.parse.quote(approval_id, safe='')}"
        spec_url = f"{r.registry_url}/api/registry/strategy-specs/{urllib.parse.quote(registry_id, safe='')}"

        if entry.get("artifact_state") == "draft":
            advanced = r.owner_call(
                step="advance_card_spec_candidate", service="registry", method="POST",
                url=f"{spec_url}/advance", tenant_id=tenant_id, token_variable="RESEARCH_REGISTRY_SERVICE_TOKEN",
                body={"target_state": "candidate", "expected_artifact_state": "draft",
                      "expected_version": entry["version"], "expected_updated_at": entry.get("updated_at"),
                      "command_key": approval_id + ":candidate"})
            entry = (advanced or {}).get("entry") or entry
        approval = r._read_optional(step="read_card_approval", service="governance", url=approval_url,
                                    tenant_id=tenant_id, token_variable=r._proposer_token_var())
        if approval is None:
            approval = r.owner_call(
                step="propose_card_approval", service="governance", method="POST",
                url=f"{r.governance_url}/api/governance/approvals", tenant_id=tenant_id,
                token_variable=r._proposer_token_var(), extra_headers={"Idempotency-Key": f"propose:{approval_id}"},
                body={"decision_id": approval_id, "expected_version": 0, "tenant_id": tenant_id,
                      "target_type": "registry_entry", "target_id": registry_id, "target_version": entry["version"],
                      "risk_level": "low", "persona_id": demand["persona_id"], "owner_user_id": r.proposer_id,
                      "proposal_id": demand["demand_id"], "proposal_revision": 1,
                      "proposal_content_digest": checksum, "validation_result_digest": checksum,
                      "candidate_digest": checksum,
                      "expires_at": (datetime.now(timezone.utc) + timedelta(hours=72)).isoformat()})
        for step in ("review", "decide"):
            if approval.get("decision_state") == "decided":
                break
            if step == "review" and approval.get("decision_state") == "under_review":
                continue
            body: dict[str, Any] = {"actor_role": "automated_gate", "actor_id": r.gate_id,
                                    "expected_version": approval["version"]}
            if step == "decide":
                body.update(outcome="approved", candidate_digest=checksum, expires_at=approval["expires_at"],
                            rationale=f"Card-derived spec matched to open demand {demand['demand_id']} (paper research only)",
                            evidence_refs=[{"ref_type": "registry_entry", "ref_id": registry_id},
                                           {"ref_type": "research_demand", "ref_id": demand["demand_id"]}])
            approval = r.owner_call(step=f"{step}_card_approval", service="governance", method="POST",
                                    url=f"{approval_url}/{step}", tenant_id=tenant_id,
                                    token_variable=r._gate_token_var(),
                                    extra_headers={"Idempotency-Key": f"{step}:{approval_id}"}, body=body)
        if approval.get("decision_state") != "decided" or approval.get("decision") != "approved":
            raise CardAdmissionError("governance_approval_not_decided_approved")
        advanced = r.owner_call(
            step="advance_card_spec_approved", service="registry", method="POST", url=f"{spec_url}/advance",
            tenant_id=tenant_id, token_variable="RESEARCH_REGISTRY_SERVICE_TOKEN",
            body={"target_state": "approved", "approval_decision_id": approval_id,
                  "expected_artifact_state": "candidate", "expected_version": entry["version"],
                  "expected_updated_at": entry.get("updated_at"), "command_key": approval_id})
        approved = (advanced or {}).get("entry") or {}
        if approved.get("artifact_state") != "approved":
            raise CardAdmissionError("registry_spec_not_approved")
        admission = self._store.create_admission({
            "tenant_id": tenant_id, "strategy_spec_id": registry_id, "strategy_id": approved["strategy_id"],
            "spec_version": approved["version"], "checksum": approved["checksum"],
            "approval_decision_id": str(approved.get("approval_decision_id") or approval_id),
            "approver": str(approved.get("approver") or r.gate_id), "requested_by": r.proposer_id,
            "approved_at": approved.get("approved_at"), "mode": "initial"})
        with self._store._lock_context():
            rows = self._store._read()
            for row in rows:
                if row.get("tenant_id") == tenant_id and row.get("strategy_spec_id") == registry_id:
                    row.update(persona_id=demand["persona_id"], demand_ref=demand["demand_id"])
                    admission = dict(row)
            self._store._rewrite_durable(rows)
        return {"status": "admitted", "admission": admission, "registry_id": registry_id,
                "demand_ref": demand["demand_id"], "newly_admitted": True}


_CARD_EVALUATIONS = "card_backtest_evaluations.json"
_CARD_REGISTERED = "card_registered_runs.json"
# Only a passed run that is not yet registered keeps its full evaluation here; one tick evaluates at most one
# card, so this bound is a backstop (oldest entries beyond it are dropped, a bounded loss: that pass can be
# re-evaluated by an operator replay), never the normal cleanup.
MAX_PENDING_CARD_EVALUATIONS = 10  # one passed evaluation is about 3.6 MiB: at most about 36 MiB


def _locked_json_update(path: Path, mutate: Callable[[dict[str, Any]], Any]) -> Any:
    lock = path.with_suffix(".lock")
    with lock.open("w", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            result = mutate(rows)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rows, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
            return result
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def persist_card_evaluation(data_dir: str | Path, evaluation: Mapping[str, Any]) -> None:
    """Keep the full evaluation of a PASSED card-derived run until it is registered (the run store keeps a digest)."""
    run_id = str(evaluation.get("backtest_run_id") or "")
    if not run_id:
        return

    def mutate(rows: dict[str, Any]) -> None:
        rows.pop(run_id, None)  # re-inserted last: insertion order is age
        rows[run_id] = json.loads(json.dumps(dict(evaluation), default=str))
        while len(rows) > MAX_PENDING_CARD_EVALUATIONS:
            rows.pop(next(iter(rows)))

    _locked_json_update(Path(data_dir) / _CARD_EVALUATIONS, mutate)


def discard_card_evaluation(data_dir: str | Path, run_id: str) -> None:
    """Drop a registered run's evaluation and remember that the run is registered (a few bytes per pass)."""
    def forget(rows: dict[str, Any]) -> None:
        rows.pop(run_id, None)

    _locked_json_update(Path(data_dir) / _CARD_EVALUATIONS, forget)
    _locked_json_update(Path(data_dir) / _CARD_REGISTERED, lambda rows: rows.__setitem__(run_id, True))


def card_run_registered(data_dir: str | Path, run_id: str) -> bool:
    path = Path(data_dir) / _CARD_REGISTERED
    return bool(path.exists() and json.loads(path.read_text(encoding="utf-8")).get(run_id))


def load_card_evaluation(data_dir: str | Path, run_id: str) -> dict[str, Any] | None:
    path = Path(data_dir) / _CARD_EVALUATIONS
    if not path.exists():
        return None
    row = json.loads(path.read_text(encoding="utf-8")).get(run_id)
    return dict(row) if isinstance(row, dict) else None


def _nonempty_str_list(value: Any) -> list[str] | None:
    """Return a copy of ``value`` iff it is a non-empty sequence of trimmed non-blank strings."""
    if not isinstance(value, (list, tuple)) or not value:
        return None
    if not all(isinstance(item, str) and item.strip() and item == item.strip() for item in value):
        return None
    return list(value)


def _canonical_card_json(value: Any) -> str:
    """Type-sensitive canonical JSON serialization (e.g. 10 and 10.0 differ)."""
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CardAdmissionError("card_identity_artifact_source_mismatch") from exc


def verify_card_artifact_identity(entry: Mapping[str, Any], artifact: Mapping[str, Any]) -> None:
    """Reject a card artifact whose identity is not the compiler's derivation for this entry.

    Digest consistency alone is not enough: artifact_id, strategy_id,
    lineage.source_strategy_spec_id, governed binding symbols/refs, and the full
    type-sensitive canonical JSON of the compiler-derived artifact must match.
    """
    if not isinstance(artifact, Mapping):
        raise CardAdmissionError("card_identity_inputs_missing")
    raw_sid = entry.get("strategy_id")
    if not isinstance(raw_sid, str) or not raw_sid.strip() or raw_sid != raw_sid.strip():
        raise CardAdmissionError("card_identity_strategy_id_missing")
    strategy_id = raw_sid
    spec = (entry.get("metadata") or {}).get("strategy_spec") or {}
    spec_sid = spec.get("strategy_id") if isinstance(spec, Mapping) else None
    if not isinstance(spec_sid, str) or not spec_sid.strip():
        raise CardAdmissionError("card_identity_spec_strategy_id_missing")
    if spec_sid != strategy_id:
        raise CardAdmissionError("card_identity_spec_strategy_mismatch")
    if artifact.get("strategy_id") != strategy_id:
        raise CardAdmissionError("card_identity_strategy_id_mismatch")
    lineage = artifact.get("lineage")
    if not isinstance(lineage, Mapping) or lineage.get("source_strategy_spec_id") != strategy_id:
        raise CardAdmissionError("card_identity_source_strategy_spec_mismatch")
    logic, params = artifact.get("strategy_logic"), artifact.get("parameters")
    data_source = params.get("data_source") if isinstance(params, Mapping) else None
    if (
        not isinstance(logic, Mapping)
        or not isinstance(params, Mapping)
        or not isinstance(data_source, str)
        or not data_source.strip()
    ):
        raise CardAdmissionError("card_identity_inputs_missing")
    spec_meta = spec.get("metadata") if isinstance(spec, Mapping) else None
    rule = spec_meta.get("factor_rule_v1") if isinstance(spec_meta, Mapping) else None
    binding = spec_meta.get("backtest_dataset") if isinstance(spec_meta, Mapping) else None
    dataset_id = binding.get("dataset_id") if isinstance(binding, Mapping) else None
    if (
        not isinstance(rule, Mapping)
        or not isinstance(binding, Mapping)
        or not isinstance(dataset_id, str)
        or not dataset_id.strip()
    ):
        raise CardAdmissionError("card_identity_source_rule_missing")
    if dataset_id != data_source:
        raise CardAdmissionError("card_identity_dataset_mismatch")
    symbols = _nonempty_str_list(binding.get("symbols"))
    if symbols is None:
        raise CardAdmissionError("card_identity_binding_symbols_missing")
    boundary = binding.get("market_boundary")
    if isinstance(boundary, Mapping) and "bound_symbols" in boundary:
        if type(boundary["bound_symbols"]) is not int or boundary["bound_symbols"] != len(symbols):
            raise CardAdmissionError("card_identity_binding_symbols_mismatch")
    source_dataset_refs = _nonempty_str_list(binding.get("source_dataset_refs"))
    if source_dataset_refs is None:
        raise CardAdmissionError("card_identity_source_dataset_refs_missing")
    bar_frequency = binding.get("bar_frequency")
    if bar_frequency is not None and (not isinstance(bar_frequency, str) or not bar_frequency.strip()):
        raise CardAdmissionError("card_identity_source_rule_invalid")
    provenance = spec.get("provenance") if isinstance(spec, Mapping) else None
    raw_source_refs = provenance.get("source_refs") if isinstance(provenance, Mapping) else None
    source_ids = tuple(raw_source_refs) if isinstance(raw_source_refs, (list, tuple)) else ()
    # Re-derive the expected artifact from the registered source rule and governed binding
    # with the compiler's own function; the submitted artifact must match it.
    from services.research.strategy_spec.conversion import (
        build_card_strategy_artifact,
        card_rule_artifact_id,
        card_rule_identity,
    )

    try:
        expected = build_card_strategy_artifact(
            rule,
            strategy_id=strategy_id,
            dataset_binding={
                "dataset_id": dataset_id,
                "symbols": symbols,
                "bar_frequency": bar_frequency,
                "source_dataset_refs": source_dataset_refs,
            },
            source_ids=source_ids,
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise CardAdmissionError("card_identity_source_rule_invalid") from exc
    submitted_id = card_rule_artifact_id(card_rule_identity(strategy_id, logic, params, data_source))
    if artifact.get("artifact_id") != expected["artifact_id"] or submitted_id != expected["artifact_id"]:
        raise CardAdmissionError("card_identity_artifact_id_mismatch")
    if _canonical_card_json(artifact) != _canonical_card_json(expected):
        raise CardAdmissionError("card_identity_artifact_source_mismatch")


def register_card_pass(*, registrar: Any, entry: Mapping[str, Any], demand: Mapping[str, Any],
                       run_metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Register a gate-passed card candidate through the template path's function.

    ``entry`` is the approved Registry StrategySpec; ``run_metadata`` is the
    completed ExperimentRun metadata (carries the gate response and run id).
    """
    gate = run_metadata.get("replication_gate")
    spec = (entry.get("metadata") or {}).get("strategy_spec") or {}
    meta = spec.get("metadata") or {}
    artifact = meta.get("strategy_artifact")
    if not isinstance(gate, Mapping) or not isinstance(artifact, Mapping):
        raise CardAdmissionError("gate_proof_or_artifact_missing")
    verify_card_artifact_identity(entry, artifact)
    inputs = (artifact.get("strategy_logic") or {}).get("inputs") or []
    family = str(gate.get("family_id") or (run_metadata.get("backtest_summary") or {}).get("family_id")
                 or f"card:{entry['strategy_id']}")
    receipt = {"status": "admitted", "gate": dict(gate), "family_id": family}
    run_id = str(run_metadata.get("backtest_run_id") or "")
    evaluation = load_card_evaluation(registrar.data_dir, run_id) if run_id else None
    if evaluation is None:
        raise CardAdmissionError("card_backtest_evaluation_missing")
    # The persisted evaluation must be the exact run the gate's own store recorded.
    from services.research.replication.gate import BacktestRunStore

    stored = registrar.backtest_run_store.get(run_id)
    if not stored or stored.get("evaluation_digest") != BacktestRunStore.evaluation_digest(evaluation):
        raise CardAdmissionError("card_backtest_evaluation_digest_mismatch")
    return registrar.register_passed_attempt(
        demand=demand, template={"template_id": str(artifact["artifact_id"]), "inputs": inputs},
        artifact=artifact, receipt=receipt, backtest_evaluation=evaluation)


def evaluate_template_candidate(*, gate, artifact, dataset, demand, family_id, source_ref, timestamp):
    """Submit a compiled template to the existing §10 content-admission gate.

    This grants no StrategySpec review, queue approval, baseline or pool membership.
    The gate runs and records its own backtest of the exact compiled artifact.
    """
    from services.registry.strategy_artifact import strategy_artifact_checksum, validate_strategy_artifact
    from services.research.replication.gate_schema import ReplicationRequest

    validate_strategy_artifact(artifact)
    dataset = {**dataset, "strategy_id": artifact["strategy_id"]}
    request = ReplicationRequest(
        candidate_id=artifact["artifact_id"], source_task_id=demand["demand_id"],
        research_handoff={
            "source_metadata": {"api_endpoint": source_ref, "retrieved_at": timestamp,
                                "governance_context": "Persona-written research demand; paper research only"},
            "family_id": family_id, "strategy_artifact": artifact, "backtest_dataset": dataset,
            "normalized_findings": {
                "strategy_spec": {"strategy_id": artifact["strategy_id"]},
                "replication_notes": "Registered template compiled without changing its signal; tested after Taiwan costs.",
                "evaluation_hypotheses": "Positive deflated out-of-sample Sharpe with consistent walk-forward sign.",
            },
        },
        proposed_strategy_spec={
            "name": artifact["strategy_id"], "description": "Demand-driven registered alpha template",
            "signals": artifact["strategy_logic"], "parameters": artifact["parameters"],
            "strategy_artifact": artifact,
            "governance": {"policy_id": "template-demand-paper-research", "approval_required": True},
        },
        metadata={"tenant_id": demand["tenant_id"], "persona_id": demand["persona_id"],
                  "demand_ref": demand["demand_id"], "dataset_version_id": dataset["dataset_id"],
                  "strategy_artifact_checksum": strategy_artifact_checksum(artifact)},
        timestamp=timestamp,
    )
    return gate.evaluate_candidate(request)


def _require_proof(condition: bool) -> None:
    if not condition:
        raise ValueError("incomplete Alpha gate evidence")


def _identity(row: Mapping[str, Any], **expected: Any) -> None:
    """Require actual producer fields, without coercing a flag or a missing ID."""
    for key, wanted in expected.items():
        value = row[key]
        _require_proof(type(value) is type(wanted) and value == wanted)


def _proof_id(value: Any) -> str:
    _require_proof(isinstance(value, str) and bool(value) and value.strip() == value)
    return value


def _check_stamps(admission, *rows):
    """Additional stamps may corroborate the required identities, never contradict them."""
    for row in rows:
        for key in ("tenant_id", "tenantId", "owner_tenant", "strategy_spec_id", "strategy_id",
                    "admission_id", "approval_decision_id", "strategy_spec_checksum"):
            field = {"tenantId": "tenant_id", "owner_tenant": "tenant_id",
                     "strategy_spec_checksum": "checksum"}.get(key, key)
            if key in row:
                _require_proof(row[key] == admission[field])
        _require_proof(not any(row.get(k) for k in (
            "stub", "synthetic", "synthetic_data", "synthetic_notice", "synthetic_series_profile",
            "fixture", "manual_override", "exploratory_only",
        )) and row.get("real_backend", True) is True)


def _passing_backtest(gate, candidate, task_id, backtest_id, record):
    """Check the serialized ReplicationResponse without re-evaluating or charging a trial."""
    from services.research.replication.gate_config import AdmissionRules, GateConfig
    from services.research.replication.mechanism_tests import MECHANISM_CONTRADICTED
    from services.research.rebaseline_next_open import SYNTHETIC_DATASET_IDS, SYNTHETIC_SOURCE_REFS

    _identity(gate, candidate_id=candidate, admission_status="admitted", replication_status="passed")
    _proof_id(gate["gate_run_id"])
    _require_proof(gate.get("passed", True) is True)
    metadata = gate["metadata"]
    _identity(metadata, source_task_id=task_id, passed_all_required=True)
    _require_proof(metadata["mechanism_status"] != MECHANISM_CONTRADICTED)
    results = gate["results"]
    by_id = {r["criterion_id"]: r for r in results}
    config = GateConfig()
    required = {c.criterion_id: by_id[c.criterion_id]["passed"] for c in config.get_required_criteria()}
    optional = {c.criterion_id: by_id[c.criterion_id]["passed"] for c in config.get_optional_criteria()}
    _require_proof(len(by_id) == len(results)
                   and set(by_id) == required.keys() | optional.keys() | {"mechanism_stage"}
                   and all(type(r["passed"]) is bool for r in results)
                   and by_id["mechanism_stage"]["passed"] is True
                   and AdmissionRules.evaluate_admission(required, optional)[0])
    _identity(metadata, mechanism=by_id["mechanism_stage"]["details"])
    _identity(metadata["mechanism"], mechanism_status=metadata["mechanism_status"])
    details = by_id["real_backtest_validation"]["details"]
    _identity(details, status="passed", failed_checks=[], backtest_run_id=backtest_id,
              artifact_ref=f"vectorbt://backtest-runs/{backtest_id}")
    _require_proof(_canonical_card_json(metadata["backtest_summary"]) == _canonical_card_json(details))
    _identity(details["history_check"], sufficient=True)
    _identity(details["transaction_costs"], applied_on_every_fill=True)
    checks = details["checks"]
    _require_proof(set(checks) == {
        "sharpe_values_finite", "oos_sharpe_positive_after_costs",
        "oos_sharpe_exceeds_deflated_threshold", "oos_sharpe_beats_buy_and_hold",
        "oos_max_drawdown_within_mandate", "oos_minimum_round_trips_met",
        "walk_forward_consistent_across_folds",
    } and all(v is True for v in checks.values()))
    _identity(record, status="completed", backtest_run_id=backtest_id, artifact_ref=details["artifact_ref"])
    _require_proof(re.fullmatch(r"sha256:[0-9a-f]{64}", record["evaluation_digest"]))
    refs = _nonempty_str_list(record["source_dataset_refs"])
    dataset = _proof_id(record["dataset_id"])
    _require_proof(refs and dataset not in SYNTHETIC_DATASET_IDS and not set(refs) <= SYNTHETIC_SOURCE_REFS
                   and not any(marker in ref.lower() for ref in [dataset, *refs]
                               for marker in ("synthetic", "fixture")))
    return details


def _experiment_pass(adm, queue, tasks, runs, loops, backtests, registry):
    from services.research.experiment_orchestrator.authority import (
        ResearchAuthorityError, _reject_exploratory_or_mutation_metadata,
    )
    from services.research.alpha_replication.revalidation_worker import (
        DEFAULT_BACKEND_ID, DEFAULT_BACKEND_SELECTION_POLICY_ID, DEFAULT_RUNTIME_ENV,
        DEFAULT_TASK_TYPE, SAFE_DISPATCH_MODES, _short_hash,
    )
    from services.research.experiments.models import (
        ExperimentRun, ExperimentTask, validate_experiment_run_against_task,
    )

    tenant, spec_id = adm["tenant_id"], adm["strategy_spec_id"]
    approval, checksum = adm["approval_decision_id"], adm["checksum"]
    # The queue counts failed attempts, then records the successful pair last.
    replay, failures = queue["replay_count"], queue["attempt_count"]
    _require_proof(all(type(n) is int and n >= 0 for n in (replay, failures)))
    attempt = failures + 1
    run_id = "erun-alpha-" + _short_hash(tenant, spec_id, str(replay), str(attempt))
    task_id = _proof_id(queue["experiment_task_id"])
    outer_task_id = _proof_id(queue["authority_task_id"])
    for key in ("authority_run_ids", "experiment_run_ids"):
        ids = _nonempty_str_list(queue[key])
        _require_proof(ids and len(set(ids)) == len(ids))
    outer_id = queue["authority_run_ids"][-1]
    _require_proof(queue["experiment_run_ids"][-1] == run_id)
    # A manual transport envelope is writable independently of the worker. Its
    # IDs must also occur in the worker's own terminal acknowledgement.
    loop = loops[f"{tenant}:{spec_id}"]
    worker = _proof_id(loop["owner_worker_identity"])
    _identity(loop, loop_id="alpha_replication", tenant_id=tenant, strategy_spec_id=spec_id,
              strategy_id=adm["strategy_id"], terminal_output_id=run_id,
              trigger_id=queue.get("admission_id") or approval)
    _identity(loop["terminal_output_details"], approval_id=approval, experiment_run_id=run_id,
              research_authority_task_id=outer_task_id, research_authority_run_id=outer_id)

    outer_task, outer = tasks[outer_task_id], runs[outer_id]
    constraints, params = outer_task["constraints"], outer["parameters"]
    task = ExperimentTask.from_dict(constraints["experiment_task"])
    run = ExperimentRun.from_dict(params["experiment_run"])
    _require_proof(not validate_experiment_run_against_task(run, task))
    meta = run.metadata
    try:
        _reject_exploratory_or_mutation_metadata(task.metadata, label="ExperimentTask")
        _reject_exploratory_or_mutation_metadata(meta, label="ExperimentRun")
    except ResearchAuthorityError as exc:
        raise ValueError("invalid experiment metadata") from exc
    for field in ("persona_id", "sponsor_persona_id", "research_demand", "pool_member"):
        _require_proof(task.metadata.get(field) == meta.get(field))
    gate = meta["replication_gate"]
    bt = f"bt-{run_id}"
    record = backtests[bt]
    _check_stamps(adm, loop, outer_task, outer, constraints, params, task.metadata, meta, gate,
                  gate["metadata"], record, outer_task.get("metadata", {}), outer.get("metadata", {}))
    review = dict(approval_decision_id=approval, strategy_spec_checksum=checksum,
                  production_activation="disabled")
    _identity(outer_task, task_id=outer_task_id, id=outer_task_id, created_by=worker, status="completed",
              idempotency_key=task.idempotency_key, source_refs=[
                  {"type": "strategy_spec", "id": spec_id}, {"type": "approval_decision", "id": approval}])
    _identity(constraints, record_type="ExperimentTask", tenant_id=tenant, strategy_spec_id=spec_id,
              approver=adm["approver"], approved_at=adm["approved_at"], **review)
    _identity(task.metadata, research_authority_required=True, approver=adm["approver"],
              approved_at=adm["approved_at"], **review)
    _identity(constraints["experiment_task"], task_id=task_id, tenant_id=tenant, strategy_spec_id=spec_id,
              strategy_id=adm["strategy_id"], strategy_spec_version=adm["spec_version"],
              backend_id=DEFAULT_BACKEND_ID, backend_selection_policy_id=DEFAULT_BACKEND_SELECTION_POLICY_ID,
              task_type=DEFAULT_TASK_TYPE, requested_by=worker, status="ready")
    run_key = f"alpha-run:{tenant}:{spec_id}:{replay}:{attempt}"
    _identity(outer, run_id=outer_id, id=outer_id, task_id=outer_task_id, tenant_id=tenant,
              root_run_id=outer_id, parent_run_id=None, status="completed", created_by=worker,
              adapter="manual", dispatch_mode="manual", requested_mode="manual",
              idempotency_key=run_key, production_activation="disabled", input_refs=[
                  {"type": "strategy_spec", "id": spec_id}, {"type": "dataset", "id": task.dataset_version_id}],
              artifact_refs=[{"artifact_type": "backtest_run", "uri": f"backtest://{bt}"}])
    _identity(params, record_type="ExperimentRun", tenant_id=tenant, strategy_spec_id=spec_id,
              approval_decision_id=approval, producer_backend=DEFAULT_BACKEND_ID, authority_transport="manual_record")
    _identity(params["experiment_run"], run_id=run_id, task_id=task_id, status="completed",
              runtime_env=DEFAULT_RUNTIME_ENV, input_manifest_ref=f"registry://{spec_id}?checksum={checksum}",
              output_manifest_ref=f"research-authority://experiment-runs/{run_id}", artifact_refs=[f"backtest://{bt}"])
    _identity(meta, dispatch_mode="authoritative", worker_id=worker, attempt_number=attempt,
              replay_count=replay, idempotency_key=run_key, backtest_run_id=bt, **review)
    _require_proof(meta["configured_mode"] in SAFE_DISPATCH_MODES)
    details = _passing_backtest(gate, run_id, task_id, bt, record)
    _check_stamps(adm, details)
    _identity(meta, backtest_summary=details, mechanism_status=gate["metadata"]["mechanism_status"])
    _identity(meta["promotion_gate_entry"]["evaluation_summary"], backtest_run_id=bt,
              out_of_sample_sharpe_ratio=details["out_of_sample_sharpe_ratio"],
              max_drawdown=details["out_of_sample_max_drawdown"], round_trips=details["out_of_sample_round_trips"])
    draft = meta["promotion_gate_entry"]
    _identity(draft, checksum=checksum, strategy_id=adm["strategy_id"], replication_success=True)
    _identity(draft["replication_proof"], gate_run_id=gate["gate_run_id"], admission_status="admitted",
              backtest_run_id=bt, replication_results=gate["results"], evaluation_summary=draft["evaluation_summary"])
    _identity(draft["lineage"], source_candidate_id=run_id, source_run_ids=[bt], source_gate_run=gate["gate_run_id"])
    _identity(meta["promotion_request"], candidate_id=run_id, gate_run_id=gate["gate_run_id"],
              replication_proof=draft["replication_proof"], lineage=draft["lineage"])

    _verify_experiment_spec(adm, task, meta, record, registry("strategy-specs", spec_id))


def _verify_experiment_spec(adm, task, meta, record, entry):
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.alpha_replication.revalidation_worker import _is_card_spec, _lifted_value, _short_hash
    from services.research.rebaseline_next_open import is_synthetic_or_fixture_dataset

    tenant, spec_id = adm["tenant_id"], adm["strategy_spec_id"]
    approval, checksum = adm["approval_decision_id"], adm["checksum"]
    # Registry hashes the supplied JSON, not a normalized StrategySpec model.
    _identity(entry, registry_id=spec_id, owner_tenant=tenant, artifact_type="strategy_spec", artifact_state="approved",
              strategy_id=adm["strategy_id"], version=adm["spec_version"], checksum=checksum,
              approval_decision_id=approval, approver=adm["approver"], approved_at=adm["approved_at"])
    _identity(entry["metadata"], tenant_id=tenant)
    spec = entry["metadata"]["strategy_spec"]
    _identity(spec, strategy_id=adm["strategy_id"])
    _check_stamps(adm, entry, entry["metadata"], spec, spec.get("metadata", {}))
    _require_proof("sha256:" + hashlib.sha256(_canonical_card_json(spec).encode()).hexdigest() == checksum)
    artifact = _lifted_value(spec, "strategy_artifact")
    dataset = _lifted_value(spec, "backtest_dataset")
    _require_proof(not spec.get("skip_backtest") and "backtest_evaluation" not in spec)
    task_parts = [tenant, spec_id]
    if _is_card_spec(spec):
        task_parts.append(task.dataset_version_id)
        verify_card_artifact_identity(entry, artifact)
    _require_proof(task.task_id == "etask-alpha-" + _short_hash(*task_parts)
                   and task.idempotency_key == "alpha-task:" + ":".join(task_parts))
    _identity(artifact, strategy_id=adm["strategy_id"])
    _check_stamps(adm, dataset, artifact)
    _identity(record, dataset_id=task.dataset_version_id, artifact_checksum=strategy_artifact_checksum(artifact))
    _require_proof(_lifted_value(spec, "strategy_artifact_checksum") in (None, record["artifact_checksum"]))
    if dataset.get("records"):
        _require_proof(is_synthetic_or_fixture_dataset(dataset) is None)
        _identity(dataset, dataset_id=record["dataset_id"], source_dataset_refs=record["source_dataset_refs"])
    elif "dataset_provenance" in meta:
        _identity(meta["dataset_provenance"], evaluated_snapshot_id=record["dataset_id"])
    else:
        _identity(dataset, dataset_id=record["dataset_id"])


def _template_pass(adm, queue, template, owners, backtests, registry):
    from services.evolution.approved_baselines import resolve_member_baseline
    from services.registry.promotion.gate import real_backtest_verdict_digest
    from services.registry.strategy_artifact import strategy_artifact_checksum

    demand, attempt_id, receipt = template
    reg, artifact, gate = receipt["registration"], receipt["artifact"], receipt["gate"]
    tenant, spec_id = adm["tenant_id"], adm["strategy_spec_id"]
    persona, demand_id = _proof_id(demand["persona_id"]), _proof_id(demand["demand_id"])
    scope = dict(tenant_id=tenant, persona_id=persona, demand_ref=demand_id)
    bt = _proof_id(reg["backtest_run_id"])
    approval, checksum = adm["approval_decision_id"], adm["checksum"]
    expected_admission = "adm-tpl-" + hashlib.sha256(f"{tenant}:{demand_id}:{spec_id}".encode()).hexdigest()[:16]
    _identity(demand, tenant_id=tenant)
    _identity(adm, **scope, admission_id=expected_admission, requested_by="persona-pool-cycle")
    _identity(queue, **scope, authority_task_id=f"demand:{demand_id}", experiment_task_id=f"demand:{demand_id}",
              experiment_run_ids=[bt], authority_run_ids=[bt], replay_count=0)
    _identity(artifact, artifact_id=attempt_id, strategy_id=adm["strategy_id"], version=adm["spec_version"])
    _require_proof(attempt_id == spec_id and strategy_artifact_checksum(artifact) == checksum)
    _identity(receipt, **scope, status="admitted", registry_id=attempt_id, baseline_ref=approval, paper_only=True)
    _identity(reg, **scope, status="approved", registry_id=attempt_id, baseline_ref=approval, paper_only=True,
              approval_decision_id=approval, admission_id=expected_admission, checksum=checksum,
              source_strategy_spec_id=spec_id)
    record, owner = backtests[bt], owners[bt]
    _identity(record, dataset_id=receipt["dataset_id"], artifact_checksum=checksum)
    _identity(artifact["lineage"], source_strategy_spec_id=spec_id, source_run_ids=[demand_id],
              source_dataset_refs=record["source_dataset_refs"])
    _identity(owner, tenant_id=tenant, decision_id=demand_id)
    details = _passing_backtest(gate, attempt_id, demand_id, bt, record)
    _check_stamps(adm, demand, receipt, reg, gate, gate["metadata"], details, record, owner)
    _identity(owner["gate_verdict"], admission_status="admitted", family_id=details["family_id"],
              trial_count=details["trial_count"], mandate_max_drawdown=details["mandate_max_drawdown"],
              verdict_digest=real_backtest_verdict_digest(details))

    entry = registry("strategy-artifacts", attempt_id)
    _identity(entry, registry_id=attempt_id, owner_tenant=tenant, approval_decision_id=approval,
              artifact_type="execution_bundle", strategy_id=adm["strategy_id"], version=adm["spec_version"],
              producer_run_id=bt)
    _identity(entry["metadata"], **scope, template_id=receipt["template_id"], family_id=receipt["family_id"],
              strategy_artifact=artifact)
    _identity(entry["evaluation_summary"], persona_id=persona, demand_ref=demand_id,
              template_id=receipt["template_id"], family_id=receipt["family_id"])
    _require_proof((entry.get("approved_at") or entry["updated_at"]) == adm["approved_at"]
                   and entry.get("approver") in (None, adm["approver"]))
    proof = entry["replication_proof"]
    _check_stamps(adm, entry, entry["metadata"], proof, proof["owner_verified_binding"])
    _identity(proof, replication_results=gate["results"],
              **{k: v for k, v in gate.items() if k != "results"})
    _identity(proof["owner_verified_binding"], evaluation_digest=record["evaluation_digest"],
              gate_verdict=owner["gate_verdict"])
    baseline = resolve_member_baseline(tenant_id=tenant, persona_id=persona, artifact_ref=attempt_id,
                                       checksum=checksum, entry=entry)
    _identity(baseline, status="approved", baseline_key=reg["baseline_key"], backtest_run_id=bt)


class AlphaGateReadback:
    """Request-local, read-only proof joins. Never use a synthetic queue projection as evidence."""

    def __init__(self, tenant_id, data_dir, store, registry):
        self.tenant_id = tenant_id
        self.data_dir = data_dir
        self.store = store
        self.registry = registry
        self.snapshots = {}

    def _snapshot(self, name):
        if name not in self.snapshots:
            try:
                if name == "tasks":
                    rows = self.store.task_snapshot()
                elif name == "runs":
                    rows = self.store.run_snapshot()
                else:
                    rows = json.loads((self.data_dir / f"{name}.json").read_text(encoding="utf-8"))
            except (ValueError, OSError):
                rows = {}
            self.snapshots[name] = rows if isinstance(rows, dict) else {}
        return self.snapshots[name]

    def passed(self, admission, queue, template):
        try:
            _identity(admission, tenant_id=self.tenant_id, status="admitted")
            _proof_id(admission["admission_id"])
            pins = {key: _proof_id(admission[key]) for key in (
                "tenant_id", "strategy_spec_id", "strategy_id", "spec_version", "checksum",
                "approval_decision_id", "approver", "approved_at",
            )}
            _identity(queue, **pins, status="completed", lifecycle_state="approved",
                      last_revalidation_status="completed")
            _check_stamps(admission, admission, queue)
            _require_proof(not queue.get("rejection_reason") and not queue.get("deferred_reason"))
            backtests = self._snapshot("backtest_runs")
            if template:
                _template_pass(admission, queue, template, self._snapshot("backtest_run_owners"),
                               backtests, self.registry)
            else:
                loops = self._snapshot("alpha_revalidation_loop_records")
                if not loops or not backtests:
                    return False
                _experiment_pass(admission, queue, self._snapshot("tasks"), self._snapshot("runs"),
                                 loops, backtests, self.registry)
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, CardAdmissionError):
            return False
        return True


__all__ = ["AlphaGateReadback", "CardAdmissionError", "CardSpecAdmissionOwner", "ReplicationAdmissionStore",
           "card_fundamental_coverage_gaps", "card_fundamental_coverage_reason",
           "card_run_registered", "card_unserved_datasets", "discard_card_evaluation",
           "evaluate_template_candidate", "load_card_evaluation", "needs_data_missing_datasets",
           "persist_card_evaluation", "register_card_pass", "verify_card_artifact_identity"]
