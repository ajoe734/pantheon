"""Authoritative ExperimentTask/ExperimentRun persistence boundary.

Alpha replication evaluates work in the research plane, but the durable
authority is the research-orchestrator service. This adapter records the
schema-backed domain payloads through that service's task/run APIs and verifies
them with independent GET readback before returning an acknowledgement.

The outer ``manual`` dispatch mode is a persistence transport for a result that
was already produced by the named research backend. It is never projected as
the producer mode, and production activation remains disabled.
"""

from __future__ import annotations

import inspect
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

from services.research.experiments.models import ExperimentRun, ExperimentTask
from services.service_token_file import configured_service_token
from services.research.strategy_spec.models import (
    ApprovedStrategySpecVerificationError,
    StrategySpec,
    verify_approved_immutable_strategy_spec,
)


_STUB_BACKEND_IDS = frozenset({
    "stub",
    "stub_backtest",
    "stub_statsmodels",
    "stub_quantlib",
    "stub_qlib",
    "fixture",
    "smoke",
    "handoff_only",
})

_FORBIDDEN_MUTATION_KEYS = frozenset({
    "mutate_strategy_approval",
    "approve_strategy",
    "promote_to_paper",
    "promote_to_live",
    "mutate_paper_pool",
    "paper_pool_mutation",
    "mutate_runtime_binding",
    "runtime_binding",
    "place_order",
    "submit_order",
    "broker_route",
    "capital_allocation",
    "direct_registry_write",
    "governance_write",
})


class ResearchAuthorityError(RuntimeError):
    """Raised when the research authority rejects or misreads a record."""

    def __init__(self, message: str, *, reason: str = "research_authority_rejected") -> None:
        self.reason = str(reason or "research_authority_rejected").strip()
        super().__init__(message)


JsonTransport = Callable[[str, str, Mapping[str, Any] | None], Any]


@dataclass(frozen=True)
class AuthoritativeTaskReceipt:
    authority_task_id: str
    task: ExperimentTask
    record: Mapping[str, Any]


@dataclass(frozen=True)
class AuthoritativeRunReceipt:
    authority_run_id: str
    run: ExperimentRun
    record: Mapping[str, Any]


@dataclass(frozen=True)
class AuthoritativeArtifactReceipt:
    authority_artifact_id: str
    run_id: str
    checksum: str
    record: Mapping[str, Any]


class ExperimentAuthority(Protocol):
    """Minimal authority contract consumed by the alpha worker."""

    def ensure_task(
        self,
        task: ExperimentTask,
        *,
        approval_decision_id: str,
        approver: str,
        approved_at: str,
        checksum: str,
    ) -> AuthoritativeTaskReceipt:
        """Persist and read back one immutable ExperimentTask intent."""

    def ensure_run(
        self,
        authority_task_id: str,
        run: ExperimentRun,
        *,
        approval_decision_id: str,
    ) -> AuthoritativeRunReceipt:
        """Persist and read back one non-stub ExperimentRun result."""

    def list_runs(
        self,
        *,
        tenant_id: str | None = None,
        strategy_spec_id: str | None = None,
    ) -> list[ExperimentRun]:
        """Read schema-backed ExperimentRuns from authority."""


class ResearchAuthorityHttpClient:
    """HTTP client for the canonical research-orchestrator service."""

    def __init__(
        self,
        base_url: str,
        *,
        actor_id: str = "alpha-replication-worker",
        timeout_seconds: float = 10.0,
        transport: JsonTransport | None = None,
        auth_token: str | None = None,
        tenant_id: str | None = None,
    ) -> None:
        self._base_url = str(base_url or "").rstrip("/")
        if not self._base_url:
            raise ValueError("research authority base_url is required")
        self._actor_id = _required_text(actor_id, "actor_id")
        self._timeout_seconds = float(timeout_seconds)
        self._transport = transport or self._urlopen_transport
        self._auth_token = str(auth_token or "").strip() or None
        self._tenant_id = str(tenant_id or "").strip() or None

    def _resolve_auth_token(self) -> str:
        if self._auth_token:
            return self._auth_token
        for var in (
            "ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN",
            "RESEARCH_AUTHORITY_READ_TOKEN",
            "PANTHEON_RESEARCH_SERVICE_TOKEN",
            "RESEARCH_SERVICE_TOKEN",
        ):
            try:
                value = configured_service_token(var)
            except RuntimeError as exc:
                raise ResearchAuthorityError(
                    f"configured research authority credential {var} is unavailable",
                    reason="research_auth_credential_unavailable",
                ) from exc
            if value:
                return value
        return ""

    def _auth_headers(self, tenant_id: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        token = self._resolve_auth_token()
        if token:
            headers["Authorization"] = token if token.startswith("Bearer ") else f"Bearer {token}"
        resolved_tenant = str(
            tenant_id
            or self._tenant_id
            or os.getenv("PANTHEON_TENANT_ID")
            or os.getenv("PANTHEON_BFF_TENANT_ID")
            or ""
        ).strip()
        if resolved_tenant:
            headers["X-Tenant-Id"] = resolved_tenant
        return headers

    def ensure_task(
        self,
        task: ExperimentTask,
        *,
        approval_decision_id: str,
        approver: str,
        approved_at: str,
        checksum: str,
        strategy_spec: StrategySpec | Mapping[str, Any] | None = None,
    ) -> AuthoritativeTaskReceipt:
        tenant_id, strategy_spec_id = _required_scope(task)
        approval_id = _required_text(approval_decision_id, "approval_decision_id")
        clean_approver = _required_text(approver, "approver")
        clean_approved_at = _required_text(approved_at, "approved_at")
        clean_checksum = _required_text(checksum, "checksum")
        _reject_exploratory_or_mutation_metadata(task.metadata, label="ExperimentTask")
        if strategy_spec is not None:
            try:
                verify_approved_immutable_strategy_spec(
                    strategy_spec,
                    expected_checksum=clean_checksum,
                    approval_decision_id=approval_id,
                    approver=clean_approver,
                    approved_at=clean_approved_at,
                    strategy_spec_id=strategy_spec_id,
                    expected_tenant_id=tenant_id,
                )
            except ApprovedStrategySpecVerificationError as exc:
                raise ResearchAuthorityError(str(exc), reason=exc.reason) from exc
        body = {
            "title": f"Alpha replication for {strategy_spec_id}",
            "objective": "Revalidate one approved immutable StrategySpec in the research plane.",
            "source_refs": [
                {"type": "strategy_spec", "id": strategy_spec_id},
                {"type": "approval_decision", "id": approval_id},
            ],
            "constraints": {
                "record_type": "ExperimentTask",
                "tenant_id": tenant_id,
                "strategy_spec_id": strategy_spec_id,
                "approval_decision_id": approval_id,
                "approver": clean_approver,
                "approved_at": clean_approved_at,
                "strategy_spec_checksum": clean_checksum,
                "production_activation": "disabled",
                "experiment_task": task.to_dict(),
            },
            "actor_id": self._actor_id,
            "idempotency_key": task.idempotency_key,
            "created_at": task.created_at,
        }
        created = _mapping(
            self._request("POST", "/api/research-orchestrator/tasks", body, tenant_id=tenant_id),
            "create ExperimentTask response",
        )
        authority_task_id = _required_text(created.get("task_id"), "authority task_id")
        readback = _mapping(
            self._request(
                "GET",
                f"/api/research-orchestrator/tasks/{urllib.parse.quote(authority_task_id, safe='')}",
                None,
                tenant_id=tenant_id,
            ),
            "ExperimentTask readback",
        )
        readback_task = self._validate_task_record(
            readback,
            expected_task=task,
            approval_decision_id=approval_id,
        )
        return AuthoritativeTaskReceipt(
            authority_task_id=authority_task_id,
            task=readback_task,
            record=readback,
        )

    def ensure_run(
        self,
        authority_task_id: str,
        run: ExperimentRun,
        *,
        approval_decision_id: str,
    ) -> AuthoritativeRunReceipt:
        tenant_id, strategy_spec_id = _required_scope(run)
        task_id = _required_text(authority_task_id, "authority_task_id")
        approval_id = _required_text(approval_decision_id, "approval_decision_id")
        if str(run.backend_id or "").strip().lower() in _STUB_BACKEND_IDS:
            raise ResearchAuthorityError(
                f"stub backend {run.backend_id!r} cannot be persisted as an authoritative ExperimentRun",
                reason="stub_worker_forbidden",
            )
        run_meta = dict(run.metadata or {})
        if run_meta.get("stub") is True or run_meta.get("real_backend") is False:
            raise ResearchAuthorityError(
                "non-real or stub ExperimentRun cannot be persisted in Research Authority",
                reason="stub_worker_forbidden",
            )
        _reject_exploratory_or_mutation_metadata(run_meta, label="ExperimentRun")
        body = {
            "adapter": "manual",
            "requested_mode": "manual",
            "dispatch_mode": "manual",
            "input_refs": [
                {"type": "strategy_spec", "id": strategy_spec_id},
                {"type": "dataset", "id": run.dataset_version_id},
            ],
            "parameters": {
                "record_type": "ExperimentRun",
                "tenant_id": tenant_id,
                "strategy_spec_id": strategy_spec_id,
                "approval_decision_id": approval_id,
                "producer_backend": run.backend_id,
                "authority_transport": "manual_record",
                "experiment_run": run.to_dict(),
            },
            "actor_id": self._actor_id,
            "idempotency_key": _run_idempotency_key(run),
            "requested_at": run.created_at,
        }
        created = _mapping(
            self._request(
                "POST",
                f"/api/research-orchestrator/tasks/{urllib.parse.quote(task_id, safe='')}/runs",
                body,
                tenant_id=tenant_id,
            ),
            "create ExperimentRun response",
        )
        authority_run_id = _required_text(created.get("run_id"), "authority run_id")
        if str(created.get("status") or "").lower() not in {"completed", "failed"}:
            self._request(
                "POST",
                f"/api/research-orchestrator/runs/{urllib.parse.quote(authority_run_id, safe='')}/complete",
                {
                    "status": run.status,
                    "summary": f"Persisted authoritative {run.backend_id} ExperimentRun {run.run_id}.",
                    "actor_id": self._actor_id,
                    "completed_at": run.finished_at or run.updated_at or run.created_at,
                },
                tenant_id=tenant_id,
            )
        readback = _mapping(
            self._request(
                "GET",
                f"/api/research-orchestrator/runs/{urllib.parse.quote(authority_run_id, safe='')}",
                None,
                tenant_id=run.tenant_id,
            ),
            "ExperimentRun readback",
        )
        readback_run = self._validate_run_record(
            readback,
            expected_run=run,
            approval_decision_id=approval_id,
        )
        return AuthoritativeRunReceipt(
            authority_run_id=authority_run_id,
            run=readback_run,
            record=readback,
        )

    def ensure_artifact(
        self,
        authority_run_id: str,
        *,
        artifact_type: str,
        artifact_family: str,
        title: str,
        storage_ref: str | Mapping[str, Any],
        checksum: str,
        idempotency_key: str,
        tenant_id: str,
        metadata: Mapping[str, Any] | None = None,
        registry_hints: Mapping[str, Any] | None = None,
        created_at: str | None = None,
    ) -> AuthoritativeArtifactReceipt:
        """Persist one draft-only research artifact under an authoritative run and verify via GET readback."""
        run_id = _required_text(authority_run_id, "authority_run_id")
        clean_checksum = _required_text(checksum, "checksum")
        clean_tenant = _required_text(tenant_id, "tenant_id")
        clean_key = _required_text(idempotency_key, "idempotency_key")
        if isinstance(storage_ref, Mapping):
            sb = str(storage_ref.get("backend") or "object_store").strip()
            sp = str(storage_ref.get("path") or "").strip().lstrip("/")
            if not sp:
                raise ResearchAuthorityError("storage_ref.path is required")
            storage_ref_str = f"{sb}://{sp}"
        else:
            storage_ref_str = _required_text(storage_ref, "storage_ref")
        meta = dict(metadata or {})
        _reject_exploratory_or_mutation_metadata(meta, label="ResearchArtifact", allow_exploratory_flag=False)
        meta["tenant_id"] = clean_tenant
        body: dict[str, Any] = {
            "artifact_type": _required_text(artifact_type, "artifact_type"),
            "artifact_family": _required_text(artifact_family, "artifact_family"),
            "title": _required_text(title, "title"),
            "storage_ref": storage_ref_str,
            "checksum": clean_checksum,
            "registry_hints": {
                "artifact_type": _required_text(artifact_type, "artifact_type"),
                "artifact_state": "draft",
                "deployment_stage": "none",
                **dict(registry_hints or {}),
            },
            "metadata": meta,
            "actor_id": self._actor_id,
            "idempotency_key": clean_key,
        }
        if created_at:
            body["created_at"] = str(created_at)
        created = _mapping(
            self._request(
                "POST",
                f"/api/research-orchestrator/runs/{urllib.parse.quote(run_id, safe='')}/artifacts",
                body,
                tenant_id=clean_tenant,
            ),
            "create ResearchArtifact response",
        )
        artifact_id = _required_text(created.get("artifact_id"), "authority artifact_id")
        readback_list = self.get_run_artifacts(run_id, tenant_id=clean_tenant)
        matched = next(
            (item for item in readback_list if str(item.get("artifact_id") or "") == artifact_id),
            None,
        )
        if matched is None:
            raise ResearchAuthorityError(
                f"authority artifact '{artifact_id}' missing from GET readback for run '{run_id}'",
                reason="result_unverified",
            )
        if str(matched.get("checksum") or "") != clean_checksum:
            raise ResearchAuthorityError(
                "authority artifact checksum changed during readback",
                reason="result_unverified",
            )
        if str(matched.get("artifact_state") or "") != "draft" or str(matched.get("deployment_stage") or "") != "none":
            raise ResearchAuthorityError(
                "authority artifact violated draft-only / deployment_stage=none boundary",
                reason="research_governance_boundary_violation",
            )
        return AuthoritativeArtifactReceipt(
            authority_artifact_id=artifact_id,
            run_id=run_id,
            checksum=clean_checksum,
            record=matched,
        )

    def get_task(self, authority_task_id: str, *, tenant_id: str | None = None) -> Mapping[str, Any]:
        """Independent GET readback of one Research Authority task with optional tenant verification."""
        task_id = _required_text(authority_task_id, "authority_task_id")
        record = _mapping(
            self._request(
                "GET",
                f"/api/research-orchestrator/tasks/{urllib.parse.quote(task_id, safe='')}",
                None,
                tenant_id=tenant_id,
            ),
            "ExperimentTask GET readback",
        )
        if tenant_id is not None:
            constraints = record.get("constraints") if isinstance(record.get("constraints"), Mapping) else {}
            rec_tenant = str(constraints.get("tenant_id") or "").strip()
            if rec_tenant != str(tenant_id).strip():
                raise ResearchAuthorityError(
                    "authority task tenant_id mismatch during readback",
                    reason="tenant_isolation_denied",
                )
        return record

    def get_run(self, authority_run_id: str, *, tenant_id: str | None = None) -> Mapping[str, Any]:
        """Independent GET readback of one Research Authority run with optional tenant verification."""
        run_id = _required_text(authority_run_id, "authority_run_id")
        try:
            record = _mapping(
                self._request(
                    "GET",
                    f"/api/research-orchestrator/runs/{urllib.parse.quote(run_id, safe='')}",
                    None,
                    tenant_id=tenant_id,
                ),
                "ExperimentRun GET readback",
            )
        except ResearchAuthorityError as exc:
            if tenant_id is not None and ("HTTP 403" in str(exc) or "HTTP 404" in str(exc)):
                raise ResearchAuthorityError(
                    "authority run tenant_id mismatch during readback",
                    reason="tenant_isolation_denied",
                ) from exc
            raise
        if tenant_id is not None:
            params = record.get("parameters") if isinstance(record.get("parameters"), Mapping) else {}
            rec_tenant = str(params.get("tenant_id") or record.get("tenant_id") or "").strip()
            if rec_tenant != str(tenant_id).strip():
                raise ResearchAuthorityError(
                    "authority run tenant_id mismatch during readback",
                    reason="tenant_isolation_denied",
                )
        return record

    def get_run_artifacts(
        self,
        authority_run_id: str,
        *,
        tenant_id: str | None = None,
    ) -> list[Mapping[str, Any]]:
        """Independent GET readback of persisted artifacts for one authoritative run."""
        run_id = _required_text(authority_run_id, "authority_run_id")
        payload = self._request(
            "GET",
            f"/api/research-orchestrator/runs/{urllib.parse.quote(run_id, safe='')}/artifacts",
            None,
            tenant_id=tenant_id,
        )
        if not isinstance(payload, list):
            raise ResearchAuthorityError("ExperimentRun artifacts readback must be an array")
        out: list[Mapping[str, Any]] = []
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            if tenant_id is not None:
                meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
                rec_tenant = str(meta.get("tenant_id") or "").strip()
                if rec_tenant != str(tenant_id).strip():
                    raise ResearchAuthorityError(
                        "authority artifact tenant_id mismatch during readback",
                        reason="tenant_isolation_denied",
                    )
            out.append(item)
        return out

    def list_runs(
        self,
        *,
        tenant_id: str | None = None,
        strategy_spec_id: str | None = None,
    ) -> list[ExperimentRun]:
        payload = self._request("GET", "/api/research-orchestrator/runs", None, tenant_id=tenant_id)
        if not isinstance(payload, list):
            raise ResearchAuthorityError("ExperimentRun list readback must be an array")
        results: list[ExperimentRun] = []
        for raw in payload:
            if not isinstance(raw, Mapping):
                continue
            parameters = raw.get("parameters")
            if not isinstance(parameters, Mapping) or parameters.get("record_type") != "ExperimentRun":
                continue
            if tenant_id is not None and parameters.get("tenant_id") != tenant_id:
                continue
            if strategy_spec_id is not None and parameters.get("strategy_spec_id") != strategy_spec_id:
                continue
            domain_payload = parameters.get("experiment_run")
            if isinstance(domain_payload, Mapping):
                results.append(ExperimentRun.from_dict(domain_payload))
        return results

    def _validate_task_record(
        self,
        record: Mapping[str, Any],
        *,
        expected_task: ExperimentTask,
        approval_decision_id: str,
    ) -> ExperimentTask:
        constraints = record.get("constraints")
        if not isinstance(constraints, Mapping):
            raise ResearchAuthorityError("authority task is missing constraints")
        if constraints.get("record_type") != "ExperimentTask":
            raise ResearchAuthorityError("authority task is not an ExperimentTask record")
        if constraints.get("production_activation") != "disabled":
            raise ResearchAuthorityError("authority task must keep production activation disabled")
        if constraints.get("approval_decision_id") != approval_decision_id:
            raise ResearchAuthorityError("authority task approval decision changed during readback")
        payload = constraints.get("experiment_task")
        if not isinstance(payload, Mapping):
            raise ResearchAuthorityError("authority task is missing experiment_task payload")
        actual = ExperimentTask.from_dict(payload)
        _assert_same_identity(actual, expected_task)
        if actual.to_dict() != expected_task.to_dict():
            raise ResearchAuthorityError("authority ExperimentTask payload differs from submitted immutable intent")
        return actual

    def _validate_run_record(
        self,
        record: Mapping[str, Any],
        *,
        expected_run: ExperimentRun,
        approval_decision_id: str,
    ) -> ExperimentRun:
        if str(record.get("production_activation") or "") != "disabled":
            raise ResearchAuthorityError("authority run must keep production activation disabled")
        if str(record.get("adapter") or "") == "stub":
            raise ResearchAuthorityError("stub authority runs are not accepted")
        parameters = record.get("parameters")
        if not isinstance(parameters, Mapping):
            raise ResearchAuthorityError("authority run is missing parameters")
        if parameters.get("record_type") != "ExperimentRun":
            raise ResearchAuthorityError("authority run is not an ExperimentRun record")
        if parameters.get("approval_decision_id") != approval_decision_id:
            raise ResearchAuthorityError("authority run approval decision changed during readback")
        if parameters.get("producer_backend") in (None, "", "stub"):
            raise ResearchAuthorityError("authority run must name a non-stub producer backend")
        payload = parameters.get("experiment_run")
        if not isinstance(payload, Mapping):
            raise ResearchAuthorityError("authority run is missing experiment_run payload")
        actual = ExperimentRun.from_dict(payload)
        _assert_same_identity(actual, expected_run)
        if str(record.get("status") or "").lower() != actual.status:
            raise ResearchAuthorityError("authority run status differs from ExperimentRun status")
        return actual

    def _request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        *,
        tenant_id: str | None = None,
    ) -> Any:
        try:
            headers = self._auth_headers(tenant_id=tenant_id)
            accepted = inspect.signature(self._transport).parameters
            if "headers" in accepted or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()
            ):
                return self._transport(method, path, body, headers=headers)
            return self._transport(method, path, body)
        except ResearchAuthorityError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport errors are boundary failures.
            raise ResearchAuthorityError(f"research authority {method} {path} failed: {exc}") from exc

    def _urlopen_transport(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        data = None if body is None else json.dumps(body, sort_keys=True).encode("utf-8")
        req_headers = dict(headers) if headers else {}
        if data is not None:
            req_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise ResearchAuthorityError(
                f"research authority {method} {path} returned HTTP {exc.code}: {detail}"
            ) from exc


def _run_idempotency_key(run: ExperimentRun) -> str:
    metadata = dict(run.metadata)
    value = metadata.get("idempotency_key")
    return _required_text(value or f"authority:{run.tenant_id}:{run.run_id}", "run idempotency key")


def _required_scope(value: ExperimentTask | ExperimentRun) -> tuple[str, str]:
    return (
        _required_text(value.tenant_id, "tenant_id"),
        _required_text(value.strategy_spec_id, "strategy_spec_id"),
    )


def _assert_same_identity(
    actual: ExperimentTask | ExperimentRun,
    expected: ExperimentTask | ExperimentRun,
) -> None:
    for field_name in (
        "tenant_id",
        "strategy_spec_id",
        "strategy_id",
        "strategy_spec_version",
        "task_id",
    ):
        if getattr(actual, field_name) != getattr(expected, field_name):
            raise ResearchAuthorityError(f"authority {field_name} changed during readback")
    if isinstance(actual, ExperimentRun) and isinstance(expected, ExperimentRun):
        if actual.run_id != expected.run_id:
            raise ResearchAuthorityError("authority run_id changed during readback")


def _required_text(value: Any, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ResearchAuthorityError(f"{field_name} is required")
    return text


def _reject_exploratory_or_mutation_metadata(
    metadata: Mapping[str, Any] | None,
    *,
    label: str,
    allow_exploratory_flag: bool = False,
) -> None:
    if not isinstance(metadata, Mapping):
        return
    if not allow_exploratory_flag:
        if str(metadata.get("research_mode") or "").strip().lower() == "exploratory":
            raise ResearchAuthorityError(
                f"{label} marked exploratory cannot enter formal Experiment Authority; route to Seed Review instead",
                reason="exploratory_cannot_enter_formal_experiment",
            )
        if metadata.get("exploratory_only") is True or metadata.get("formal_experiment_allowed") is False:
            raise ResearchAuthorityError(
                f"{label} is exploratory-only and forbidden from formal Experiment Authority",
                reason="exploratory_cannot_enter_formal_experiment",
            )
    for key, val in metadata.items():
        clean_key = str(key).strip().lower()
        if clean_key in _FORBIDDEN_MUTATION_KEYS and val not in (None, False, "", 0):
            raise ResearchAuthorityError(
                f"{label} contains forbidden mutation directive {clean_key!r}; Research Authority is read/evidence-only",
                reason="forbidden_capability",
            )


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ResearchAuthorityError(f"{label} must be an object")
    return value


__all__ = [
    "AuthoritativeArtifactReceipt",
    "AuthoritativeRunReceipt",
    "AuthoritativeTaskReceipt",
    "ExperimentAuthority",
    "ResearchAuthorityError",
    "ResearchAuthorityHttpClient",
]
