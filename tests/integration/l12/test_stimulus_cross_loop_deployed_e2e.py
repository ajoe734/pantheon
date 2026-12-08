"""Stimulus-driven deployed closure gate for the twelve canonical loops.

Unlike the retained prebuilt-ID verifier, this gate starts all three domain
E2E suites itself.  Those suites create new records through their deployed
HTTP owners and emit temporary reports.  The parent gate accepts only reports
created during this parent run, normalizes their trigger/terminal/authority/
next-consumer evidence, and accepts the current Management loop-health
readback produced by that same Runtime run.  No test imports a product store
or creates a loop state store.

The gate is opt-in because it writes bounded paper-only proof records and
restarts the isolated runtime worker while validating a functional failure.
Set ``PANTHEON_L12_STIMULUS_CROSS_LOOP_E2E=1`` along with the existing domain
suite configuration, ``PANTHEON_L12_STIMULUS_EXPECTED_SHA``, and a temporary
``PANTHEON_L12_STIMULUS_EVIDENCE_OUTPUT`` path.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Protocol

try:
    import pytest
except ModuleNotFoundError:  # pragma: no cover - stdlib-only workflow scripts import shared authorities
    class _MissingPytestMark:
        @staticmethod
        def skipif(*_args: Any, **_kwargs: Any) -> Callable[[Any], Any]:
            def _decorator(fn: Any) -> Any:
                return fn

            return _decorator

    pytest = SimpleNamespace(mark=_MissingPytestMark())  # type: ignore[assignment]


TASK_ID = "PFG-L12-TRUTH-CROSSLOOP-20260820"
HARNESS_ROOT = Path(__file__).resolve().parents[3]
REPO_ROOT = (
    HARNESS_ROOT
    if (HARNESS_ROOT / ".git").exists() or not (Path.cwd() / ".git").exists()
    else Path.cwd().resolve()
)
LEGACY_VERIFIER = "tests/integration/l12/test_current_cross_loop_deployed_e2e.py"
DOMAIN_SUITES = {
    "research": "tests/integration/l12/test_current_research_loops_deployed_e2e.py",
    "human": "tests/integration/l12/test_current_human_learning_deployed_e2e.py",
    "runtime": "tests/integration/l12/test_current_runtime_loops_deployed_e2e.py",
}
LOOP_CASES = (
    ("source_ingestion", "research", "source_ingestion"),
    ("strategy_distillation", "research", "strategy_distillation"),
    ("alpha_replication", "research", "alpha_replication"),
    ("persona_teaching", "research", "persona_teaching"),
    ("agora_interaction_evidence", "human", "agora_interaction_evidence"),
    ("human_imitation_shadow_evaluation", "human", "imitation_research_handoff"),
    ("consultation", "human", "consultation_governance_handoff"),
    ("promotion_deployment", "runtime", "loop_08_promotion_deployment"),
    ("capital_pool_execution", "runtime", "loop_09_capital_artifact_execution"),
    ("telemetry_reconciliation", "runtime", "loop_10_telemetry_reconciliation_incident"),
    ("evolution", "runtime", "loop_11_evolution_decision"),
    ("bff_health_monitoring", "runtime", "loop_12_bff_typed_health"),
)
CANONICAL_LOOP_IDS = tuple(case[0] for case in LOOP_CASES)
_CANONICAL_LOOP_SET = frozenset(CANONICAL_LOOP_IDS)
_CANONICAL_LOOP_DOMAINS = {loop_id: domain for loop_id, domain, _ in LOOP_CASES}


class StimulusProofError(AssertionError):
    """A domain owner, evidence report, or Management readback was incomplete."""


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise StimulusProofError(f"{name} is required for the stimulus closure gate")
    return value


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _report_cases(domain: str, report: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    if domain == "runtime":
        cases = report.get("cases")
        if not isinstance(cases, Mapping):
            raise StimulusProofError("runtime report has no case mapping")
        return {
            str(case_id): value
            for case_id, value in cases.items()
            if isinstance(value, Mapping)
        }
    cases = report.get("cases") or report.get("case_results")
    if not isinstance(cases, list):
        raise StimulusProofError(f"{domain} report has no ordered case list")
    normalized: dict[str, Mapping[str, Any]] = {}
    for case in cases:
        if isinstance(case, Mapping) and str(case.get("loop_id") or "").strip():
            normalized[str(case["loop_id"])] = case
    return normalized


def _required_mapping(value: Any, *, boundary: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise StimulusProofError(f"{boundary} must be a non-empty object")
    return value


def _required_identity(value: Any, *, boundary: str) -> Any:
    if isinstance(value, Mapping):
        if not value:
            raise StimulusProofError(f"{boundary} must not be empty")
        return dict(value)
    if str(value or "").strip():
        return str(value)
    raise StimulusProofError(f"{boundary} must not be empty")


def _normalize_case(
    *,
    loop_id: str,
    domain: str,
    source_case: Mapping[str, Any],
) -> dict[str, Any]:
    """Normalize owner evidence without importing any product authority."""

    is_runtime = domain == "runtime"
    trigger = _required_identity(
        source_case.get("trigger_id") if is_runtime else source_case.get("trigger"),
        boundary=f"{loop_id} trigger",
    )
    terminal = _required_identity(
        source_case.get("terminal_output_id") if is_runtime else source_case.get("terminal_output"),
        boundary=f"{loop_id} terminal output",
    )
    authority = _required_mapping(
        source_case.get("authority_readback"),
        boundary=f"{loop_id} authority readback",
    )
    next_receipt = _required_mapping(
        source_case.get("next_consumer_readback") if is_runtime else source_case.get("next_consumer"),
        boundary=f"{loop_id} next receipt",
    )
    owner = _required_mapping(
        source_case.get("owner_worker_identity") if is_runtime else source_case.get("owner"),
        boundary=f"{loop_id} owner observation",
    )
    return {
        "authority_readback": dict(authority),
        "domain": domain,
        "loop_id": loop_id,
        "next_receipt": dict(next_receipt),
        "owner_observation": dict(owner),
        "terminal_output": terminal,
        "trigger": trigger,
    }


@dataclass(frozen=True)
class Settings:
    expected_sha: str
    evidence_output: Path
    timeout_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        expected_sha = _required_env("PANTHEON_L12_STIMULUS_EXPECTED_SHA")
        if len(expected_sha) != 40 or any(char not in "0123456789abcdef" for char in expected_sha):
            raise StimulusProofError(
                "PANTHEON_L12_STIMULUS_EXPECTED_SHA must be a lowercase 40-character SHA"
            )
        output = Path(_required_env("PANTHEON_L12_STIMULUS_EVIDENCE_OUTPUT")).resolve()
        if "docs/deployment/evidence" in output.as_posix():
            raise StimulusProofError(
                "the closure gate writes a temporary report; checked-in evidence is owner-managed"
            )
        timeout_seconds = float(os.getenv("PANTHEON_L12_STIMULUS_TIMEOUT_SECONDS", "1800"))
        if timeout_seconds <= 0 or timeout_seconds > 3600:
            raise StimulusProofError("stimulus timeout must be greater than zero and at most 3600 seconds")
        return cls(
            expected_sha=expected_sha,
            evidence_output=output,
            timeout_seconds=timeout_seconds,
        )


@dataclass
class Evidence:
    settings: Settings
    run_id: str
    started_at: str = field(default_factory=_utc_now)
    domain_suites: dict[str, dict[str, Any]] = field(default_factory=dict)
    loops: list[dict[str, Any]] = field(default_factory=list)
    management: dict[str, Any] = field(default_factory=dict)
    status: str = "running"
    first_failed_boundary: str | None = None
    error: str | None = None
    hosted: dict[str, Any] | None = None

    def write(self) -> None:
        payload = {
            "code_disposition": {
                "legacy_prebuilt_identity_verifier": {
                    "path": LEGACY_VERIFIER,
                    "status": "retained_readback_verifier_not_closure_gate",
                },
                "loop_truth": {
                    "status": "uses_existing_loop_control_and_bff_projection",
                    "new_loop_state_store": False,
                    "static_catalog_runtime_or_task_claims": False,
                },
            },
            "completed_at": _utc_now(),
            "domain_suites": self.domain_suites,
            "error": self.error,
            "expected_sha": self.settings.expected_sha,
            "first_failed_boundary": self.first_failed_boundary,
            "live_capital_enabled": False,
            "loops": self.loops,
            "management": self.management,
            "run_id": self.run_id,
            "schema_version": "pantheon.product_functional_closure.stimulus_cross_loop_e2e.v1",
            "started_at": self.started_at,
            "status": self.status,
            "task_id": TASK_ID,
        }
        if self.hosted is not None:
            payload["hosted"] = self.hosted
        self.settings.evidence_output.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            dir=self.settings.evidence_output.parent,
            prefix=f".{self.settings.evidence_output.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.settings.evidence_output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class StimulusDrivenClosureGate:
    """Run fresh owner stimuli, then project their current Management truth."""

    def __init__(self, settings: Settings, *, run_id: str | None = None) -> None:
        self.settings = settings
        self.run_id = run_id or f"{TASK_ID.lower()}-{uuid.uuid4().hex[:12]}"
        self.evidence = Evidence(settings=settings, run_id=self.run_id)
        self._reports: dict[str, Mapping[str, Any]] = {}

    def _run_domain_suite(
        self,
        domain: str,
        report_path: Path,
        *,
        extra_env: Mapping[str, str] | None = None,
        accepted_statuses: tuple[str, ...] = ("passed",),
    ) -> None:
        report_path.unlink(missing_ok=True)
        env = os.environ.copy()
        env.update(
            {
                "PANTHEON_L12_CROSS_LOOP_RUN_ID": self.run_id,
                "PANTHEON_L12_EXPECTED_SHA": self.settings.expected_sha,
                "PANTHEON_L12_REPORT_PATH": str(report_path),
            }
        )
        if domain == "research":
            env["PANTHEON_L12_RESEARCH_E2E"] = "1"
        elif domain == "human":
            env["PANTHEON_L12_HUMAN_LEARNING_E2E"] = "1"
        elif domain == "runtime":
            env["PANTHEON_L12_DEPLOYED_E2E"] = "1"
            env["PANTHEON_L12_EVIDENCE_OUTPUT"] = str(report_path)
        else:  # pragma: no cover - fixed internal dispatch table
            raise StimulusProofError(f"unknown domain suite {domain!r}")

        env.update(extra_env or {})
        harness_root_raw = os.getenv("PANTHEON_L12_HARNESS_ROOT", "").strip()
        harness_root = Path(harness_root_raw).resolve() if harness_root_raw else HARNESS_ROOT
        staged_suite = harness_root / DOMAIN_SUITES[domain]
        if harness_root != REPO_ROOT and staged_suite.is_file():
            pytest_cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(staged_suite)]
        else:
            pytest_cmd = [sys.executable, "-m", "pytest", "-q", DOMAIN_SUITES[domain]]
        started_at = _utc_now()
        completed = subprocess.run(
            pytest_cmd,
            cwd=REPO_ROOT,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=self.settings.timeout_seconds,
        )
        if completed.returncode != 0:
            # The report lives in a TemporaryDirectory that is removed on exit,
            # so carry the child's output in the error to keep failures diagnosable.
            raise StimulusProofError(
                f"{domain} stimulus suite exited {completed.returncode}\n"
                f"--- stdout tail ---\n{completed.stdout[-8000:]}\n"
                f"--- stderr tail ---\n{completed.stderr[-4000:]}"
            )
        if not report_path.is_file():
            raise StimulusProofError(f"{domain} stimulus suite did not create a report")
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StimulusProofError(f"{domain} stimulus report is invalid") from exc
        if not isinstance(report, Mapping) or report.get("status") not in accepted_statuses:
            raise StimulusProofError(f"{domain} stimulus report did not pass")
        report_sha = str(report.get("git_sha") or report.get("expected_sha") or "")
        if report_sha != self.settings.expected_sha:
            raise StimulusProofError(
                f"{domain} report SHA {report_sha!r} does not match expected deployed SHA"
            )
        self._reports[domain] = report
        self.evidence.domain_suites[domain] = {
            "report_sha256": _sha256(report_path),
            "report_status": report.get("status"),
            "started_by_parent_at": started_at,
            "suite": DOMAIN_SUITES[domain],
        }

    def _collect_loop_evidence(self) -> None:
        for loop_id, domain, case_key in LOOP_CASES:
            source_case = _report_cases(domain, self._reports[domain]).get(case_key)
            if source_case is None:
                raise StimulusProofError(
                    f"{domain} report does not contain the required {case_key} case"
                )
            self.evidence.loops.append(
                _normalize_case(
                    loop_id=loop_id,
                    domain=domain,
                    source_case=source_case,
                )
            )
        if tuple(item["loop_id"] for item in self.evidence.loops) != CANONICAL_LOOP_IDS:
            raise StimulusProofError("stimulus evidence did not normalize all twelve canonical loops")

    def _management_readback(self) -> None:
        loop12_case = _report_cases("runtime", self._reports["runtime"]).get(
            "loop_12_bff_typed_health"
        )
        if not isinstance(loop12_case, Mapping):
            raise StimulusProofError("runtime report lacks the BFF Management readback case")
        management_readback = _required_mapping(
            (loop12_case.get("next_consumer_readback") or {}).get("management_loop_health"),
            boundary="BFF Management loop-health readback",
        )
        rows = _required_mapping(
            management_readback.get("rows"),
            boundary="BFF Management loop-health rows",
        )
        if (
            management_readback.get("endpoint") != "/bff/v5/loop-health"
            or tuple(sorted(management_readback.get("canonical_loop_ids") or []))
            != tuple(sorted(CANONICAL_LOOP_IDS))
            or tuple(sorted(rows)) != tuple(sorted(CANONICAL_LOOP_IDS))
        ):
            raise StimulusProofError("Management loop-health does not contain exactly twelve canonical rows")
        observations = {
            loop_id: dict(_required_mapping(row, boundary=f"Management row {loop_id}"))
            for loop_id, row in rows.items()
        }
        negative = _report_cases("runtime", self._reports["runtime"]).get(
            "negative_typed_worker_failure"
        )
        if not isinstance(negative, Mapping):
            raise StimulusProofError("runtime report lacks the functional worker-failure case")
        failure_readback = _required_mapping(
            negative.get("authority_readback"),
            boundary="runtime functional worker failure readback",
        )
        if failure_readback.get("ok") is not False:
            raise StimulusProofError("runtime functional worker failure was not visible to BFF")
        failure_attribution = _required_mapping(
            (negative.get("next_consumer_readback") or {}).get("failure_attribution"),
            boundary="BFF worker-failure loop attribution",
        )
        # Component probe failures never manufacture a canonical loop-health
        # row (management_read_models/loop_truth.py; ACG-04-008 removed the
        # cross-loop map) and nothing writes a capital_pool_execution
        # controller record.  The Loop 12 record names the failing target and
        # the probe registry declares that target a Capital worker.
        failure_registry = failure_readback.get("registry") or {}
        if (
            failure_attribution.get("loop_id") != "bff_health_monitoring"
            or failure_attribution.get("status") != "degraded"
            or "paper-fleet-reconciler" not in str(failure_attribution.get("summary") or "")
            or failure_registry.get("component_kind") != "capital-worker-api"
        ):
            raise StimulusProofError(
                "BFF did not attribute the functional paper-fleet failure to the Capital worker"
            )
        self.evidence.management = {
            "canonical_loop_count": len(rows),
            "endpoint": management_readback.get("endpoint"),
            "functional_worker_failure": {
                "reporting_loop": failure_attribution.get("loop_id"),
                "target": "paper-fleet-reconciler",
                "target_component_kind": failure_registry.get("component_kind"),
                "target_ok": failure_readback.get("ok"),
                "summary": failure_attribution.get("summary"),
            },
            "rows": observations,
        }

    def run(self) -> Evidence:
        try:
            with tempfile.TemporaryDirectory(prefix="pantheon-l12-stimulus-") as temp_dir:
                root = Path(temp_dir)
                for domain in ("research", "human", "runtime"):
                    self._run_domain_suite(domain, root / f"{domain}-report.json")
                self._collect_loop_evidence()
                self._management_readback()
            self.evidence.status = "passed"
            return self.evidence
        except Exception as exc:
            self.evidence.status = "failed"
            self.evidence.first_failed_boundary = next(
                (
                    domain
                    for domain in ("research", "human", "runtime", "management")
                    if domain not in self.evidence.domain_suites
                ),
                "normalization",
            )
            self.evidence.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self.evidence.write()


# --------------------------------------------------------------------------
# Hosted chain phases (PANTHEON_L12_HOSTED_CHAIN=1).  The same parent launches
# the same domain suites; hosted adds a stable chain id, one requested phase,
# owner-verified predecessors and E_close retirement.  Owner GETs are truth;
# receipt files are lookup hints only.  Default isolated behaviour is unchanged.
# --------------------------------------------------------------------------

HOSTED_FLAG = "PANTHEON_L12_HOSTED_CHAIN"
HOSTED_PHASES = ("A_research", "B_learning", "C_promote", "D_observe", "E_close")
HOSTED_IDS_PATH_ENV = "PANTHEON_L12_HOSTED_CHAIN_IDS_PATH"
HOSTED_PHASE_SUITE = {
    "A_research": "research",
    "B_learning": "human",
    "C_promote": "runtime",
    "D_observe": "runtime",
}
HOSTED_PHASE_LOOPS = {
    "A_research": CANONICAL_LOOP_IDS[0:4],
    "B_learning": CANONICAL_LOOP_IDS[4:7],
    "C_promote": CANONICAL_LOOP_IDS[7:9],
    "D_observe": CANONICAL_LOOP_IDS[9:12],
}
HOSTED_PHASE_STATUSES = ("completed", "paused", "failed")
HOSTED_RECEIPT_SCHEMA = "pantheon.hosted_all12.stimulus_phase_receipt.v1"
HOSTED_ACCEPTED_IDENTITY_ENV = "PANTHEON_L12_HOSTED_CHAIN_ACCEPTED_IDENTITY"
HOSTED_PRIOR_ACCEPTED_IDENTITY_ENV = "PANTHEON_L12_HOSTED_CHAIN_PRIOR_ACCEPTED_IDENTITY"
_CHAIN_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{7,63}$")
_HEX_SHA40_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_ACCEPTED_DEPLOYMENT_STATES = frozenset({"accepted", "functional-accepted"})
_WRAPPER_KEYS = ("entry", "binding", "pool", "plan", "approval", "capital_pool")


class OwnerClient(Protocol):
    def request(
        self,
        service: str,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]: ...


class UrllibOwnerClient:
    """Plain HTTP owner access under the real executing identity from env."""

    def __init__(
        self,
        urls: Mapping[str, str],
        token: str,
        actor_id: str = "",
        roles: tuple[str, ...] = (),
        service_headers: Mapping[str, Mapping[str, str]] | None = None,
        capital_authorization: Callable[[], str] | None = None,
        tenant_id: str = "",
        bff_bearer: str = "",
    ) -> None:
        self.urls = dict(urls)
        # Hosted Capital is reached only through the product BFF (reads, and the capital-only retire
        # entry) with the executor's own session; no service token is signed or borrowed.
        self.bff_bearer = bff_bearer
        # Capital tokens live ~120s: one genuine token is fetched per request, never held.
        self.capital_authorization = capital_authorization
        self.tenant_id = tenant_id
        self.token = token
        # Services whose existing owner auth is not the generic bearer (Training,
        # Research, Consultation) read under their own configured headers.
        self.service_headers = {k: dict(v) for k, v in (service_headers or {}).items()}
        # Identity the token really carries; owners reject any other actor/role.
        self.actor_id, self.roles = actor_id, tuple(roles)

    @classmethod
    def from_env(cls) -> "UrllibOwnerClient":
        services = ("registry", "governance", "capital", "deployment", "runtime")
        urls = {
            name: _required_env(f"PANTHEON_L12_{name.upper()}_URL").rstrip("/")
            for name in services
        }
        bff_url = os.getenv("PANTHEON_L12_BFF_URL", "").strip().rstrip("/")
        bff_bearer = os.getenv("PANTHEON_L12_BFF_BEARER", "").strip().removeprefix("Bearer ").strip()
        if bff_url and bff_bearer:
            urls["bff"] = bff_url
        roles = tuple(
            r.strip()
            for r in os.getenv("PANTHEON_L12_HOSTED_OWNER_ROLES", "").split(",")
            if r.strip()
        )
        tenant = _required_env("PANTHEON_L12_TENANT_ID")

        def tenant_headers(tenant_id: str) -> dict[str, str]:
            return {
                "X-Tenant-Id": tenant_id,
                "X-Pantheon-Tenant": tenant_id,
                "X-Pantheon-Tenant-Id": tenant_id,
            }

        def bearer(name: str) -> dict[str, str]:
            token = os.getenv(name, "").strip()
            return {"Authorization": token if token.startswith("Bearer ") else f"Bearer {token}"} if token else {}

        service_headers: dict[str, dict[str, str]] = {}
        for service, env_name in (("training", "TRAINING"), ("research", "RESEARCH"), ("consultation", "CONSULTATION")):
            url = os.getenv(f"PANTHEON_L12_{env_name}_URL", "").strip().rstrip("/")
            if not url:
                continue  # unreadable later: the runner pauses with concrete evidence
            urls[service] = url
        if "training" in urls:
            service_headers["training"] = {
                **bearer("PANTHEON_L12_TRAINING_TOKEN"),
                "X-Tenant-Id": tenant,
                "X-Pantheon-Service": "training-session-preview-worker",
            }
        if "research" in urls:
            service_headers["research"] = tenant_headers(tenant)
        if "consultation" in urls:
            consult_tenant = os.getenv("PANTHEON_L12_CONSULTATION_TENANT_ID", "").strip() or tenant
            service_headers["consultation"] = {
                **bearer("PANTHEON_L12_CONSULTATION_TOKEN"),
                **tenant_headers(consult_tenant),
            }
        capital_authorization = None
        if os.getenv("PANTHEON_L12_COMPOSE_PROJECT", "").strip():
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from l12_owner_auth import capital_authorization as hosted_capital_authorization

            capital_authorization = hosted_capital_authorization
        return cls(
            urls,
            _required_env("PANTHEON_L12_HOSTED_OWNER_TOKEN"),
            os.getenv("PANTHEON_L12_HOSTED_OWNER_ACTOR_ID", "").strip(),
            roles,
            service_headers,
            capital_authorization,
            tenant,
            bff_bearer if "bff" in urls else "",
        )

    def _bff_capital(self) -> bool:
        return self.capital_authorization is not None and "bff" in self.urls and bool(self.bff_bearer)

    def _bff_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.bff_bearer}"}
        if self.tenant_id:
            headers["X-Tenant-Id"] = self.tenant_id
        return headers

    def retire_chain_paper_capital(
        self, persona_id: str, pool_id: str, binding_id: str, chain_id: str | None = None
    ) -> int:
        """Retire only the chain's Capital binding then pool via the BFF capital-only entry."""
        status, _ = self._send(
            "bff",
            "POST",
            f"/bff/personas/{urllib.parse.quote(persona_id, safe='')}/provisioning/paper-capital/retire",
            {"capital_pool_id": pool_id, "binding_id": binding_id, **({"chain_id": chain_id} if chain_id else {})},
            self._bff_headers(),
            None,
        )
        return status

    def _capital_read_via_bff(self, path: str) -> tuple[int, Any]:
        bindings, pools = "/api/bindings/", "/api/capital-pools/"
        if path.startswith(bindings):
            bff_path, key = f"/api/v1/bindings/{path[len(bindings):]}", "binding"
        elif path.startswith(pools):
            bff_path, key = f"/api/v1/capital-pools/{path[len(pools):]}", "pool"
        else:
            raise StimulusProofError(f"Capital read {path} has no BFF read route")
        status, payload = self._send("bff", "GET", bff_path, None, self._bff_headers(), None)
        data = payload.get("data") if isinstance(payload, Mapping) else None
        return status, ({key: data} if status == 200 and isinstance(data, Mapping) else payload)

    def _capital_request_auth(self) -> tuple[dict[str, str], str, tuple[str, ...]]:
        """Fresh Capital headers plus the (actor, roles) that token really carries."""
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from l12_owner_auth import capital_identity

        authorization = self.capital_authorization()  # type: ignore[misc]
        actor, service = capital_identity(authorization)
        headers = {"Authorization": authorization, "X-Pantheon-Service": service}
        if self.tenant_id:
            headers["X-Tenant-Id"] = self.tenant_id
        # The same roles Hosted C names under this Capital principal.
        return headers, actor, ("capital.admin", "persona.admin")

    def identity_for(self, service: str) -> tuple[str, tuple[str, ...]]:
        """Actor/roles an owner compares a mutation body against (Capital: its own principal)."""
        if service == "capital" and self.capital_authorization is not None:
            _headers, actor, roles = self._capital_request_auth()
            return actor, roles
        return self.actor_id, self.roles

    def request(
        self,
        service: str,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]:
        if service == "capital" and self._bff_capital():
            if method != "GET":
                raise StimulusProofError("hosted Capital writes go only through the BFF capital-only entry")
            return self._capital_read_via_bff(path)
        if service not in self.urls:
            raise StimulusProofError(f"no owner URL configured for {service}")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        if self.tenant_id:
            headers["X-Tenant-Id"] = self.tenant_id  # owners enforce the tenant boundary on this header
        if service == "capital" and self.capital_authorization is not None:
            headers = {"Accept": "application/json", **self._capital_request_auth()[0]}
        elif service in self.service_headers:
            headers = {"Accept": "application/json", **self.service_headers[service]}
        return self._send(service, method, path, body, headers, idempotency_key)

    def _send(
        self,
        service: str,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        headers: dict[str, str],
        idempotency_key: str | None,
    ) -> tuple[int, Any]:
        headers = dict(headers)
        data = None
        if body is not None:
            data = _canonical_json(dict(body)).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(
            f"{self.urls[service]}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw, status = response.read().decode("utf-8"), response.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read().decode("utf-8", errors="replace"), exc.code
        except (urllib.error.URLError, OSError) as exc:
            raise StimulusProofError(f"{method} {service}{path} transport failed: {exc}") from exc
        try:
            return status, (json.loads(raw) if raw else {})
        except json.JSONDecodeError:
            return status, {"raw": raw}


def _registry_retire_body(record: Mapping[str, Any], chain_id: str, *_identity: Any) -> dict[str, Any]:
    # Registry advance is a CAS on the entry the caller just read.
    return {
        "target_state": "retired",
        "command_key": f"{chain_id}-e-close-registry",
        "expected_artifact_state": record.get("artifact_state"),
        "expected_version": record.get("version"),
        "expected_updated_at": record.get("updated_at"),
    }


def _execution_artifact_retire_body(record: Mapping[str, Any], chain_id: str, *_identity: Any) -> dict[str, Any]:
    # Same CAS as the Spec, but a distinct command key: it retires a different Registry entry.
    return {**_registry_retire_body(record, chain_id), "command_key": f"{chain_id}-e-close-execution-artifact"}


def _capital_status_body(
    status: str, roles: tuple[str, ...]
) -> Callable[[Mapping[str, Any], str, str, tuple[str, ...]], dict[str, Any] | None]:
    # Capital binds actor_id to the authenticated actor and needs a granted role.
    def build(_record: Mapping[str, Any], _chain: str, actor_id: str, granted: tuple[str, ...]):
        role = next((r for r in roles if r in granted), None)
        if not actor_id or role is None:
            return None
        return {"actor_id": actor_id, "actor_role": role, "status": status}

    return build


@dataclass(frozen=True)
class OwnerRecordSpec:
    """Existing owner read (and retirement, when the owner has one)."""

    service: str
    read_path: str
    retire_method: str | None = None
    retire_path: str | None = None
    retire_body: Callable[..., dict[str, Any] | None] | None = None
    retired_states: tuple[str, ...] = ()


# Retirement order matters: dependants retire before their authority -- the runtime binding,
# then the Capital binding, then the pool; runtime/plan before artifact.
RECORD_SPECS: dict[str, OwnerRecordSpec] = {
    "runtime_binding_id": OwnerRecordSpec(
        "runtime", "/api/runtime-bindings/{id}", "POST", "/api/runtime-bindings/{id}/retire",
        lambda *_a: {},  # runtime retire reads only an optional retired_at
        ("retired", "inactive"),
    ),
    "plan_id": OwnerRecordSpec(
        "deployment", "/api/deployment/plans/{id}", "POST", "/api/deployment/plans/{id}/status",
        lambda *_a: {"status": "aborted"},
        # failed/rejected plans have no transition left: nothing to retire
        ("aborted", "failed", "rejected"),
    ),
    "capital_binding_id": OwnerRecordSpec(
        "capital", "/api/bindings/{id}", "PATCH", "/api/bindings/{id}/status",
        _capital_status_body("revoked", ("persona.admin", "operator")), ("revoked",),
    ),
    "capital_pool_id": OwnerRecordSpec(
        "capital", "/api/capital-pools/{id}", "PATCH", "/api/capital-pools/{id}/status",
        _capital_status_body("archived", ("capital.admin", "operator")), ("archived",),
    ),
    # The distinct execution artifact derived from the Spec retires before the Spec it came from.
    "execution_artifact_id": OwnerRecordSpec(
        "registry", "/api/registry/strategy-artifacts/{id}", "POST",
        "/api/registry/strategy-artifacts/{id}/advance", _execution_artifact_retire_body, ("retired",),
    ),
    "registry_id": OwnerRecordSpec(
        "registry", "/api/registry/strategy-specs/{id}", "POST",
        "/api/registry/strategy-specs/{id}/advance", _registry_retire_body, ("retired",),
    ),
}
APPROVAL_READ = "/api/governance/approvals/{id}"
APPROVAL_REVOKE = "/api/governance/approvals/{id}/revoke"
H1_REVOKE_ROLES = ("risk_owner", "governance_committee")  # governance REVOKE_AUTHORITY
# Only H1 is a Governance approval; H2-H4 are recorded consents carried as references.
GOVERNANCE_DECISIONS = ("H1",)
_STATE_KEYS = ("status", "artifact_state", "state")


def _unwrap(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    for key in _WRAPPER_KEYS:
        inner = payload.get(key)
        if isinstance(inner, Mapping):
            return inner
    return payload


def _record_tenant(record: Mapping[str, Any]) -> str:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    for candidate in (record.get("tenant_id"), metadata.get("tenant_id"), record.get("owner_tenant")):
        if str(candidate or "").strip():
            return str(candidate)
    return ""


def _record_chain(record: Mapping[str, Any]) -> str:
    for holder in (record.get("metadata"), record.get("labels"), record):
        if isinstance(holder, Mapping) and str(holder.get("chain_id") or "").strip():
            return str(holder["chain_id"])
    return ""


def _decision_id(value: Any) -> str:
    """Shared packets carry decisions as objects with ``decision_id`` (strings tolerated)."""

    if isinstance(value, Mapping):
        value = value.get("decision_id")
    return str(value or "").strip()


def _typed_id(kind: str, value: Any) -> str:
    """Resource values are nonsecret scalars. Only real owner endpoint IDs (those
    interpolated into owner paths) get path-safety rules; other values such as the
    opaque H2 consent record_ref only need to be nonempty scalars."""

    if isinstance(value, (Mapping, list, tuple)) or isinstance(value, bool):
        raise StimulusProofError(f"resource id {kind} must be a scalar owner id")
    text = str(value or "").strip()
    if not text:
        raise StimulusProofError(f"resource id {kind} is empty")
    if kind in RECORD_SPECS and any(ch.isspace() or ch in "/?#" for ch in text):
        raise StimulusProofError(f"resource id {kind} is not a valid owner id")
    return text


FLEET_PATH = "/api/runtime-fleet/desired-state?stage=paper&include_excluded=true"


def _fleet_snapshot(payload: Any) -> dict[str, Any] | None:
    """Existing Runtime owner read: active count and desired binding ids."""

    if not isinstance(payload, Mapping) or not isinstance(payload.get("bindings"), list):
        return None
    ids = sorted(
        str(item["binding_id"])
        for item in payload["bindings"]
        if isinstance(item, Mapping) and item.get("binding_id")
    )
    active = payload.get("active_count")
    if not isinstance(active, int):
        return None
    return {"active_count": active, "binding_ids": ids}


def _record_state(record: Mapping[str, Any]) -> str:
    for key in _STATE_KEYS:
        if str(record.get(key) or "").strip():
            return str(record[key]).lower()
    return ""


def _parse_iso_utc(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_accepted_pair(identity: Any, *, label: str) -> dict[str, str]:
    """Validate an accepted hosted FE/BFF identity mapping and return exact SHAs."""
    if not isinstance(identity, Mapping):
        raise StimulusProofError(f"{label}: accepted FE/BFF identity must be a JSON object")
    if "_malformed_accepted_identity_error" in identity:
        raise StimulusProofError(str(identity["_malformed_accepted_identity_error"]))
    backend = identity.get("accepted_backend_sha")
    frontend = identity.get("accepted_frontend_sha")
    if not (isinstance(backend, str) and _HEX_SHA40_PATTERN.match(backend)):
        raise StimulusProofError(
            f"{label}: accepted_backend_sha must be a lowercase 40-character SHA"
        )
    if not (isinstance(frontend, str) and _HEX_SHA40_PATTERN.match(frontend)):
        raise StimulusProofError(
            f"{label}: accepted_frontend_sha must be a lowercase 40-character SHA"
        )
    reported = identity.get("bff_reported_source_commit_sha")
    if reported is not None and (not isinstance(reported, str) or reported != backend):
        raise StimulusProofError(
            f"{label}: bff_reported_source_commit_sha {reported!r} != accepted_backend_sha {backend!r}"
        )
    state = identity.get("deployment_state")
    if state is not None and (not isinstance(state, str) or state not in _ACCEPTED_DEPLOYMENT_STATES):
        raise StimulusProofError(
            f"{label}: deployment_state {state!r} is not an accepted hosted state"
        )
    return {
        "accepted_backend_sha": backend,
        "accepted_frontend_sha": frontend,
    }


_parse_accepted_pair = parse_accepted_pair

# ---------------------------------------------------------------------------
# Formal product verdict of the exact served FE/BFF pair.  A completed release
# workflow and the FE releaseAdmission are deployment identity only; a hosted
# chain segment additionally needs the existing dev-acceptance-stage verdict
# (pantheon.dev-acceptance-verdict.v1, acceptance == "passed") of that same
# controller run and attempt.  The helpers below are offline and pure: the
# workflow feeds them the read-only Actions API answers.
# ---------------------------------------------------------------------------
FORMAL_VERDICT_SCHEMA = "pantheon.dev-acceptance-verdict.v1"
FORMAL_VERDICT_PASSED = "passed"
FORMAL_VERDICT_WORKFLOW = "nonprod-deploy.yml"
FORMAL_VERDICT_ARTIFACT_PREFIX = "dev-acceptance-verdict-"
FORMAL_VERDICT_FILE = "acceptance-verdict.json"
_FORMAL_RUN_ID_PATTERN = re.compile(r"^[1-9][0-9]{0,19}$")
_FORMAL_KEYS = (
    "repository",
    "workflow",
    "run_id",
    "run_attempt",
    "artifact_id",
    "artifact_name",
    "acceptance",
    "schema_version",
)


def _formal_error(message: str) -> StimulusProofError:
    return StimulusProofError(f"formal acceptance verdict: {message}")


def _formal_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _formal_error(f"{label} {value!r} is not a positive integer")
    return value


def read_formal_verdict_from_artifact_zip(data: bytes) -> Mapping[str, Any]:
    """Read the single verdict JSON from an Actions artifact zip (no other member is trusted)."""
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [n for n in archive.namelist() if n == FORMAL_VERDICT_FILE]
            if len(names) != 1:
                raise _formal_error(f"artifact does not hold exactly one {FORMAL_VERDICT_FILE}")
            if archive.getinfo(FORMAL_VERDICT_FILE).file_size > 4_000_000:
                raise _formal_error("verdict file is implausibly large")
            loaded = json.loads(archive.read(FORMAL_VERDICT_FILE).decode("utf-8"))
    except (zipfile.BadZipFile, ValueError, UnicodeDecodeError) as exc:
        raise _formal_error(f"artifact is malformed: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise _formal_error("verdict must be a JSON object")
    return loaded


def formal_controller_run_id(manifest: Any) -> str:
    """The controller run id named by the served FE manifest's releaseAdmission."""
    admission = manifest.get("releaseAdmission") if isinstance(manifest, Mapping) else None
    controller = admission.get("controller") if isinstance(admission, Mapping) else None
    run_id = controller.get("runId") if isinstance(controller, Mapping) else None
    if not (isinstance(run_id, str) and _FORMAL_RUN_ID_PATTERN.match(run_id)):
        raise _formal_error(f"served FE releaseAdmission controller runId {run_id!r} is missing or not numeric")
    return run_id


def verify_formal_acceptance_verdict(
    *,
    manifest: Mapping[str, Any],
    run: Any,
    artifacts: Any,
    verdict: Any,
    repository: str,
    accepted_backend_sha: str,
    accepted_frontend_sha: str,
) -> dict[str, Any]:
    """Return the formal_acceptance record, or raise StimulusProofError.

    manifest: the served FE deployment.json (releaseAdmission.controller names the run).
    run: GET /repos/{repository}/actions/runs/{run_id}.
    artifacts: GET /repos/{repository}/actions/runs/{run_id}/artifacts.
    verdict: the parsed acceptance-verdict.json of the single matching artifact.
    """
    run_id = formal_controller_run_id(manifest)
    admission = manifest["releaseAdmission"]
    controller = admission["controller"]
    if controller.get("repository") != repository:
        raise _formal_error(f"controller repository {controller.get('repository')!r} is not the trusted {repository!r}")
    if controller.get("workflow") != FORMAL_VERDICT_WORKFLOW:
        raise _formal_error(f"controller workflow {controller.get('workflow')!r} is not {FORMAL_VERDICT_WORKFLOW!r}")
    for label, value in (("backend", accepted_backend_sha), ("frontend", accepted_frontend_sha)):
        if not (isinstance(value, str) and _HEX_SHA40_PATTERN.match(value)):
            raise _formal_error(f"served {label} SHA is not an exact commit")
    adm_be = admission.get("backend")
    adm_fe = admission.get("frontend")
    if (
        not isinstance(adm_be, Mapping)
        or not isinstance(adm_fe, Mapping)
        or (adm_be.get("commitSha"), adm_fe.get("commitSha")) != (accepted_backend_sha, accepted_frontend_sha)
    ):
        raise _formal_error("releaseAdmission pair differs from the served FE/BFF pair")

    if not isinstance(run, Mapping) or str(run.get("id")) != run_id:
        raise _formal_error("Actions run record is missing or is not the controller run")
    run_repo = run.get("repository")
    if not isinstance(run_repo, Mapping) or run_repo.get("full_name") != repository:
        raise _formal_error(f"Actions run does not belong to {repository!r}")
    path = run.get("path")
    if not isinstance(path, str) or path.split("@", 1)[0] != f".github/workflows/{FORMAL_VERDICT_WORKFLOW}":
        raise _formal_error(f"Actions run workflow path {path!r} is not the trusted release workflow")
    if run.get("status") != "completed":
        raise _formal_error(f"controller run status {run.get('status')!r} is not completed")
    attempt = _formal_positive_int(run.get("run_attempt"), "controller run_attempt")
    artifact_name = f"{FORMAL_VERDICT_ARTIFACT_PREFIX}{run_id}-{attempt}"

    listed = artifacts.get("artifacts") if isinstance(artifacts, Mapping) else None
    if not isinstance(listed, list):
        raise _formal_error("artifact listing is malformed")
    matching = [a for a in listed if isinstance(a, Mapping) and a.get("name") == artifact_name]
    if not matching:
        raise _formal_error(f"verdict artifact {artifact_name} is missing for the expected run attempt")
    if len(matching) != 1:
        raise _formal_error(f"verdict artifact {artifact_name} is ambiguous ({len(matching)} matches)")
    artifact = matching[0]
    if artifact.get("expired") is not False:
        raise _formal_error(f"verdict artifact {artifact_name} is expired")
    artifact_id = _formal_positive_int(artifact.get("id"), "artifact id")
    workflow_run = artifact.get("workflow_run")
    if not isinstance(workflow_run, Mapping) or str(workflow_run.get("id")) != run_id:
        raise _formal_error("verdict artifact does not belong to the controller run")

    if not isinstance(verdict, Mapping):
        raise _formal_error("verdict is missing or not a JSON object")
    if verdict.get("schemaVersion") != FORMAL_VERDICT_SCHEMA:
        raise _formal_error(f"verdict schemaVersion {verdict.get('schemaVersion')!r} is not {FORMAL_VERDICT_SCHEMA!r}")
    evidence_run = verdict.get("evidenceRun")
    if not isinstance(evidence_run, Mapping) or (
        str(evidence_run.get("runId")) != run_id or str(evidence_run.get("runAttempt")) != str(attempt)
    ):
        raise _formal_error("verdict evidenceRun is not the controller run and attempt")
    deployment = verdict.get("deployment")
    if not isinstance(deployment, Mapping) or (
        deployment.get("backendSha"),
        deployment.get("frontendSha"),
    ) != (accepted_backend_sha, accepted_frontend_sha):
        raise _formal_error("verdict deployment pair differs from the served FE/BFF pair")
    acceptance = verdict.get("acceptance")
    if acceptance != FORMAL_VERDICT_PASSED:
        raise _formal_error(f"acceptance is {acceptance!r}, not {FORMAL_VERDICT_PASSED!r}")
    if verdict.get("failed"):
        raise _formal_error("verdict is passed but still lists failed checks")
    return {
        "repository": repository,
        "workflow": FORMAL_VERDICT_WORKFLOW,
        "run_id": run_id,
        "run_attempt": attempt,
        "artifact_id": artifact_id,
        "artifact_name": artifact_name,
        "acceptance": FORMAL_VERDICT_PASSED,
        "schema_version": FORMAL_VERDICT_SCHEMA,
    }


def parse_formal_acceptance(identity: Any, *, label: str) -> dict[str, Any]:
    """Validate the formal_acceptance block bound into an accepted-identity sidecar."""
    pair = parse_accepted_pair(identity, label=label)
    record = identity.get("formal_acceptance")
    if not isinstance(record, Mapping):
        raise StimulusProofError(f"{label}: formal acceptance verdict is missing from the accepted identity")
    if set(record) != set(_FORMAL_KEYS):
        raise StimulusProofError(f"{label}: formal_acceptance keys are malformed")
    run_id, attempt = record.get("run_id"), record.get("run_attempt")
    if not (isinstance(run_id, str) and _FORMAL_RUN_ID_PATTERN.match(run_id)):
        raise StimulusProofError(f"{label}: formal_acceptance run_id is malformed")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
        raise StimulusProofError(f"{label}: formal_acceptance run_attempt is malformed")
    if record.get("workflow") != FORMAL_VERDICT_WORKFLOW or record.get("schema_version") != FORMAL_VERDICT_SCHEMA:
        raise StimulusProofError(f"{label}: formal_acceptance workflow or schema is not the trusted one")
    if record.get("acceptance") != FORMAL_VERDICT_PASSED:
        raise StimulusProofError(f"{label}: formal_acceptance is {record.get('acceptance')!r}, not passed")
    if record.get("artifact_name") != f"{FORMAL_VERDICT_ARTIFACT_PREFIX}{run_id}-{attempt}":
        raise StimulusProofError(f"{label}: formal_acceptance artifact does not match its run and attempt")
    if isinstance(record.get("artifact_id"), bool) or not isinstance(record.get("artifact_id"), int) or record["artifact_id"] <= 0:
        raise StimulusProofError(f"{label}: formal_acceptance artifact_id is malformed")
    if not isinstance(record.get("repository"), str) or not record["repository"]:
        raise StimulusProofError(f"{label}: formal_acceptance repository is malformed")
    return {**pair, "formal_acceptance": dict(record)}


def _formal_identity_key(parsed: Mapping[str, Any]) -> tuple[Any, ...]:
    record = parsed["formal_acceptance"]
    return (
        record["repository"],
        record["run_id"],
        record["run_attempt"],
        record["artifact_id"],
    )


def validate_normalized_loop_receipt(
    item: Any, *, expected_loop_id: str | None = None
) -> tuple[str | None, list[str]]:
    """Validate an imported/claimed loop receipt against the _normalize_case output shape."""
    if not isinstance(item, Mapping):
        return None, ["loop receipt must be a JSON object"]
    lid = item.get("loop_id")
    if not isinstance(lid, str) or not lid or lid != lid.strip():
        return None, [f"invalid loop_id {lid!r}"]
    if lid not in _CANONICAL_LOOP_SET:
        return None, [f"noncanonical loop_id {lid!r}"]
    if expected_loop_id is not None and lid != expected_loop_id:
        return lid, [f"loop {expected_loop_id!r} receipt loop_id {lid!r} does not match key"]
    errors: list[str] = []
    domain = item.get("domain")
    if not isinstance(domain, str) or not domain.strip():
        errors.append(f"{lid}: domain must be a non-empty string")
    for field_name in ("trigger", "terminal_output"):
        value = item.get(field_name)
        if isinstance(value, Mapping):
            if not value:
                errors.append(f"{lid}: {field_name} must not be empty")
        elif isinstance(value, str):
            if not value.strip():
                errors.append(f"{lid}: {field_name} must not be empty")
        else:
            errors.append(f"{lid}: {field_name} must be a non-empty string or object")
    for field_name in ("authority_readback", "next_receipt", "owner_observation"):
        value = item.get(field_name)
        if not isinstance(value, Mapping) or not value:
            errors.append(f"{lid}: {field_name} must be a non-empty object")
    return lid, errors


_validate_normalized_loop_receipt = validate_normalized_loop_receipt


def qualify_hosted_loop_receipts(
    raw_loops: Any,
    *,
    require_complete: bool = False,
    require_canonical_order: bool = False,
    allow_none: bool = False,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Classify hosted.loops from CANONICAL_LOOP_IDS and the _normalize_case receipt shape.

    Single shared authority used by workflow predecessor admission, HostedChainRunner
    predecessor loading, and workflow segment-result.json final classification.
    """
    if raw_loops is None and allow_none:
        return {}, []
    if not isinstance(raw_loops, list):
        return {}, ["hosted.loops must be a list"]

    seen_ids: set[str] = set()
    qualifying: dict[str, dict[str, Any]] = {}
    observed_order: list[str] = []
    errors: list[str] = []

    def _record_error(message: str) -> None:
        if message not in errors:
            errors.append(message)

    for item in raw_loops:
        lid, item_errors = validate_normalized_loop_receipt(item)
        if lid is None:
            for err in item_errors:
                _record_error(err)
            continue
        if lid in seen_ids:
            _record_error(f"duplicate receipt for loop_id {lid!r}")
            continue
        seen_ids.add(lid)
        if item_errors:
            for err in item_errors:
                _record_error(err)
            continue
        qualifying[lid] = dict(item)
        observed_order.append(lid)

    if require_complete:
        missing = [lid for lid in CANONICAL_LOOP_IDS if lid not in qualifying]
        if missing:
            _record_error(f"missing canonical loops: {missing}")
        elif require_canonical_order and tuple(observed_order) != CANONICAL_LOOP_IDS:
            _record_error("hosted.loops must appear in exact canonical loop order")

    return qualifying, errors


def _validate_prior_pair_identity(
    *,
    prior_receipt: Mapping[str, Any],
    expected_backend_sha: str,
    current_identity: Mapping[str, str] | None,
    prior_accepted_identity: Any,
    require_pair: bool,
) -> tuple[bool | None, str | None]:
    """Verify a prior receipt and its accepted-identity sidecar match the current FE/BFF pair."""
    hosted = prior_receipt.get("hosted")
    if hosted is not None and not isinstance(hosted, Mapping):
        return False, "prior receipt hosted payload must be a JSON object"
    hosted_map: Mapping[str, Any] = hosted if isinstance(hosted, Mapping) else {}

    prior_verified = hosted_map.get("pair_identity_verified")
    prior_mismatch = hosted_map.get("pair_identity_mismatch")
    if prior_verified is not None and not isinstance(prior_verified, bool):
        return False, "prior receipt pair_identity_verified must be a boolean"
    if prior_mismatch is not None and (not isinstance(prior_mismatch, str) or prior_mismatch.strip()):
        detail = prior_mismatch.strip() if isinstance(prior_mismatch, str) else f"malformed pair_identity_mismatch {prior_mismatch!r}"
        return False, detail
    if prior_verified is False:
        return False, "prior receipt pair_identity_verified is false"

    prior_expected_sha = prior_receipt.get("expected_sha")
    if prior_expected_sha is not None:
        if not (isinstance(prior_expected_sha, str) and _HEX_SHA40_PATTERN.match(prior_expected_sha)):
            return False, f"prior receipt expected_sha {prior_expected_sha!r} is malformed"
        if prior_expected_sha != expected_backend_sha:
            return (
                False,
                f"prior receipt backend SHA {prior_expected_sha!r} does not match current backend SHA {expected_backend_sha!r}",
            )

    embedded_identity = hosted_map.get("accepted_identity")
    raw_phases = hosted_map.get("phases")
    if raw_phases is not None and not isinstance(raw_phases, Mapping):
        return False, "prior receipt hosted.phases must be a JSON object"
    phases: Mapping[str, Any] = raw_phases if isinstance(raw_phases, Mapping) else {}
    phase_identities_present = any(
        isinstance(val, Mapping) and "accepted_identity" in val for val in phases.values()
    )
    needs_pair_check = bool(
        require_pair
        or current_identity is not None
        or prior_accepted_identity is not None
        or embedded_identity is not None
        or phase_identities_present
    )
    if not needs_pair_check:
        return None, None

    if current_identity is None:
        return False, "current accepted FE/BFF identity is missing"

    sidecar_pair: dict[str, str] | None = None
    if prior_accepted_identity is not None:
        try:
            sidecar_pair = _parse_accepted_pair(prior_accepted_identity, label="prior accepted identity")
        except StimulusProofError as exc:
            return False, str(exc)

    embedded_pair: dict[str, str] | None = None
    if embedded_identity is not None:
        try:
            embedded_pair = _parse_accepted_pair(embedded_identity, label="prior receipt accepted_identity")
        except StimulusProofError as exc:
            return False, str(exc)

    if sidecar_pair is None and embedded_pair is None:
        return False, "prior receipt lacks accepted FE/BFF identity"
    if sidecar_pair is not None and embedded_pair is not None and sidecar_pair != embedded_pair:
        return (
            False,
            f"prior receipt accepted_identity {embedded_pair} disagrees with prior accepted-identity sidecar {sidecar_pair}",
        )

    prior_pair = sidecar_pair or embedded_pair
    assert prior_pair is not None
    if prior_expected_sha is not None and prior_pair["accepted_backend_sha"] != prior_expected_sha:
        return (
            False,
            f"prior receipt expected_sha {prior_expected_sha!r} disagrees with prior accepted backend SHA {prior_pair['accepted_backend_sha']!r}",
        )
    if prior_pair["accepted_backend_sha"] != current_identity["accepted_backend_sha"]:
        return (
            False,
            f"prior receipt backend SHA {prior_pair['accepted_backend_sha']!r} does not match current accepted backend SHA {current_identity['accepted_backend_sha']!r}",
        )
    if prior_pair["accepted_frontend_sha"] != current_identity["accepted_frontend_sha"]:
        return (
            False,
            f"prior receipt frontend SHA {prior_pair['accepted_frontend_sha']!r} does not match current accepted frontend SHA {current_identity['accepted_frontend_sha']!r}",
        )

    raw_loops = hosted_map.get("loops")
    if isinstance(raw_loops, list) and raw_loops and not phases:
        return False, "prior receipt carries loop evidence without phase provenance"

    for phase_name, phase_record in sorted(phases.items(), key=lambda kv: str(kv[0])):
        if not isinstance(phase_record, Mapping):
            return False, f"prior phase {phase_name} record must be a JSON object"
        raw_phase_id = phase_record.get("accepted_identity")
        if raw_phase_id is None:
            return False, f"prior phase {phase_name} lacks accepted_identity"
        try:
            phase_pair = _parse_accepted_pair(
                raw_phase_id,
                label=f"prior phase {phase_name} accepted_identity",
            )
        except StimulusProofError as exc:
            return False, str(exc)
        if phase_pair != dict(current_identity):
            return (
                False,
                f"prior phase {phase_name} FE/BFF pair {phase_pair} does not match current accepted pair {dict(current_identity)}",
            )

    return True, None


class HostedChainRunner:
    """Run one requested phase, resuming from owner truth instead of receipts."""

    def __init__(
        self,
        settings: Settings,
        *,
        chain_id: str,
        phase: str,
        tenant_id: str,
        owner: OwnerClient,
        prior_receipt: Mapping[str, Any] | None = None,
        decision_refs: Mapping[str, str] | None = None,
        predecessors: Mapping[str, str] | None = None,
        operator_test_stimuli: Mapping[str, Any] | None = None,
        accepted_identity: Mapping[str, Any] | None = None,
        prior_accepted_identity: Mapping[str, Any] | None = None,
        require_accepted_identity: bool = False,
    ) -> None:
        if not _CHAIN_ID_PATTERN.match(chain_id):
            raise StimulusProofError("chain id must be a stable lowercase nonsecret identifier")
        if phase not in HOSTED_PHASES:
            raise StimulusProofError(f"phase {phase!r} is not one of {HOSTED_PHASES}")
        if tenant_id in {"", "*"}:
            raise StimulusProofError("hosted chain requires a concrete tenant, never '*'")
        if prior_receipt is not None and not isinstance(prior_receipt, Mapping):
            raise StimulusProofError("prior receipt must be a JSON object")
        raw_hosted = (prior_receipt or {}).get("hosted")
        if raw_hosted is not None and not isinstance(raw_hosted, Mapping):
            raise StimulusProofError("prior receipt hosted payload must be a JSON object")
        hosted: Mapping[str, Any] = raw_hosted if isinstance(raw_hosted, Mapping) else {}
        if hosted and hosted.get("chain_id") != chain_id:
            raise StimulusProofError("prior receipt belongs to a different chain id")

        self.accepted_identity: dict[str, str] | None = None
        current_identity_error: str | None = None
        if accepted_identity is not None:
            try:
                parsed = _parse_accepted_pair(accepted_identity, label="current accepted identity")
                if parsed["accepted_backend_sha"] != settings.expected_sha:
                    raise StimulusProofError(
                        f"current accepted backend SHA {parsed['accepted_backend_sha']!r} "
                        f"does not match expected SHA {settings.expected_sha!r}"
                    )
                self.accepted_identity = parsed
            except StimulusProofError as exc:
                if phase != "E_close":
                    raise
                current_identity_error = str(exc)
        elif require_accepted_identity:
            msg = "current accepted FE/BFF identity is missing"
            if phase != "E_close":
                raise StimulusProofError(msg)
            current_identity_error = msg

        self.pair_identity_verified: bool | None = True if self.accepted_identity is not None else None
        self.pair_identity_mismatch: str | None = current_identity_error
        if current_identity_error is not None:
            self.pair_identity_verified = False
        elif prior_receipt is not None:
            pair_ok, pair_err = _validate_prior_pair_identity(
                prior_receipt=prior_receipt,
                expected_backend_sha=settings.expected_sha,
                current_identity=self.accepted_identity,
                prior_accepted_identity=prior_accepted_identity,
                require_pair=require_accepted_identity,
            )
            if pair_err is not None:
                if phase != "E_close":
                    raise StimulusProofError(pair_err)
                self.pair_identity_verified = False
                self.pair_identity_mismatch = pair_err
            elif pair_ok is not None:
                self.pair_identity_verified = pair_ok

        self.settings, self.chain_id, self.phase = settings, chain_id, phase
        self.tenant_id, self.owner = tenant_id, owner
        self._loop_receipt_errors: list[str] = []
        admit_prior_progress = (
            self.pair_identity_verified is not False and self.pair_identity_mismatch is None
        )
        if admit_prior_progress:
            raw_phases = hosted.get("phases")
            if raw_phases is None:
                raw_phases = {}
            if not isinstance(raw_phases, Mapping):
                if self.phase != "E_close":
                    raise StimulusProofError("prior receipt hosted.phases must be an object")
                self.pair_identity_verified = False
                self.pair_identity_mismatch = "prior receipt hosted.phases must be an object"
                self.phases = {}
                self.loops = {}
                admit_prior_progress = False
            else:
                self.phases = {}
                for name, value in raw_phases.items():
                    if not isinstance(value, Mapping):
                        continue
                    self.phases[str(name)] = dict(value)
                self._load_prior_loop_errors(hosted.get("loop_set_errors"))
                self.loops = self._load_prior_loops(hosted.get("loops"))
                if self._loop_receipt_errors and self.phase != "E_close":
                    raise StimulusProofError("; ".join(self._loop_receipt_errors))
        else:
            # Safe cleanup on E_close retains resource_ids/decisions/baseline_fleet only;
            # mismatched/missing/malformed prior phases and loops never count toward the new pair.
            self.phases = {}
            self.loops = {}
        raw_resource_ids = hosted.get("resource_ids")
        prior_resource_ids = dict(raw_resource_ids) if isinstance(raw_resource_ids, Mapping) else {}
        self.resource_ids: dict[str, str] = {
            **prior_resource_ids,
            **{str(k): _typed_id(str(k), v) for k, v in (predecessors or {}).items() if str(v or "").strip()},
        }
        raw_decisions = hosted.get("decisions")
        prior_decisions = dict(raw_decisions) if isinstance(raw_decisions, Mapping) else {}
        self.decisions: dict[str, Any] = {**prior_decisions, **dict(decision_refs or {})}
        raw_baseline = hosted.get("baseline_fleet")
        self.baseline_fleet: dict[str, Any] | None = dict(raw_baseline) if isinstance(raw_baseline, Mapping) and raw_baseline else None
        self.operator_test_stimuli: dict[str, Any] = dict(operator_test_stimuli or {})
        self.l10_trigger: str | None = (hosted.get("l10_trigger") or None) if admit_prior_progress else None
        self.gate = StimulusDrivenClosureGate(settings, run_id=chain_id)
        self.gate.evidence.hosted = {}

    def _load_prior_loop_errors(self, raw_errors: Any) -> None:
        if raw_errors is None:
            return
        if not isinstance(raw_errors, list):
            msg = "prior receipt hosted.loop_set_errors must be a list"
            if msg not in self._loop_receipt_errors:
                self._loop_receipt_errors.append(msg)
            return
        for entry in raw_errors:
            if isinstance(entry, str) and entry.strip():
                if entry not in self._loop_receipt_errors:
                    self._loop_receipt_errors.append(entry)
            else:
                msg = "prior receipt hosted.loop_set_errors contains malformed entry"
                if msg not in self._loop_receipt_errors:
                    self._loop_receipt_errors.append(msg)

    def _load_prior_loops(self, raw_loops: Any) -> dict[str, dict[str, Any]]:
        qualifying, errors = qualify_hosted_loop_receipts(raw_loops, allow_none=True)
        for err in errors:
            msg = (
                f"prior receipt {err}"
                if err.startswith("hosted.loops")
                else f"prior receipt hosted.loops invalid receipt: {err}"
            )
            if msg not in self._loop_receipt_errors:
                self._loop_receipt_errors.append(msg)
        return qualifying

    # -- owner truth ------------------------------------------------------
    def _read(self, spec: OwnerRecordSpec, path: str) -> tuple[int, Mapping[str, Any]]:
        status, payload = self.owner.request(spec.service, "GET", path)
        return status, _unwrap(payload)

    def _check_scope(self, kind: str, record_id: str, record: Mapping[str, Any]) -> str | None:
        tenant, chain = _record_tenant(record), _record_chain(record)
        if tenant != self.tenant_id:
            return f"{kind} {record_id}: tenant {tenant!r} != {self.tenant_id!r}"
        if kind == "registry_id" and not chain:
            return self._check_registry_lineage(record_id, record)
        if chain != self.chain_id:
            return f"{kind} {record_id}: chain label {chain!r} != {self.chain_id!r}"
        if kind == "execution_artifact_id":
            return self._check_execution_artifact(record_id, record)
        return None

    def _capital_pair_mismatch(self, persona_id: str, pool_id: str, binding_id: str) -> str | None:
        """Both Capital resources one BFF call can mutate must be this chain's before it is sent."""
        pair = {"capital_binding_id": binding_id, "capital_pool_id": pool_id}
        records: dict[str, Mapping[str, Any]] = {}
        for kind, record_id in pair.items():
            spec = RECORD_SPECS[kind]
            status, record = self._read(spec, spec.read_path.format(id=urllib.parse.quote(record_id, safe="")))
            mismatch = self._check_scope(kind, record_id, record) if status == 200 else f"{kind} {record_id}: GET {status}"
            if mismatch:
                return mismatch
            records[kind] = record
        binding = records["capital_binding_id"]
        if binding.get("persona_id") != persona_id or binding.get("capital_pool_id") != pool_id:
            return f"capital_binding_id {binding_id}: not linked to persona {persona_id!r} and pool {pool_id!r}"
        return None

    def _check_execution_artifact(self, record_id: str, record: Mapping[str, Any]) -> str | None:
        """The derived artifact must be the one C registered, linked to this chain's original Spec."""
        spec_id = self.resource_ids.get("registry_id")
        metadata = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
        embedded = metadata.get("strategy_artifact") if isinstance(metadata.get("strategy_artifact"), Mapping) else {}
        linked = (embedded.get("lineage") or {}).get("source_strategy_spec_id")
        if not spec_id or record_id == spec_id or linked != spec_id:
            return f"execution_artifact_id {record_id}: lineage.source_strategy_spec_id {linked!r} is not this chain's Spec {spec_id!r}"
        for field, key in (("checksum", "execution_artifact_checksum"), ("version", "execution_artifact_version")):
            want = self.resource_ids.get(key)
            if want and record.get(field) != want:
                return f"execution_artifact_id {record_id}: {field} {record.get(field)!r} differs from the chain's {want!r}"
        return None

    def _check_registry_lineage(self, record_id: str, record: Mapping[str, Any]) -> str | None:
        # Actual distillation stores source/digest lineage, not a direct chain_id.
        metadata = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
        lineage = metadata.get("distillation") if isinstance(metadata.get("distillation"), Mapping) else {}
        source_id = str(lineage.get("source_id") or "")
        if not source_id or not str(lineage.get("source_digest") or ""):
            return f"registry_id {record_id}: no source/distillation lineage to prove chain ownership"
        if source_id != self.resource_ids.get("source_id") or source_id != f"hosted-all12-{self.chain_id}-src":
            return f"registry_id {record_id}: lineage source {source_id!r} is not this chain's Source"
        supplied_digest = self.resource_ids.get("source_digest")
        if supplied_digest and str(lineage.get("source_digest")) != supplied_digest:
            return f"registry_id {record_id}: lineage source digest differs from the chain's supplied digest"
        checksum = self.resource_ids.get("checksum")
        if checksum and record.get("checksum") != checksum:
            return f"registry_id {record_id}: checksum differs from the chain checksum"
        return None

    def verify_predecessors(self) -> list[str]:
        """Read every referenced owner record; return concrete mismatches."""

        problems: list[str] = []
        for kind, record_id in sorted(self.resource_ids.items()):
            spec = RECORD_SPECS.get(kind)
            if spec is None:
                continue  # carried as a nonsecret reference; owner read not defined here
            status, record = self._read(spec, spec.read_path.format(id=urllib.parse.quote(record_id, safe="")))
            if status != 200 or not record:
                problems.append(f"{kind} {record_id}: owner GET returned {status}")
                continue
            mismatch = self._check_scope(kind, record_id, record)
            if mismatch:
                problems.append(mismatch)
        for name, reference in sorted(self.decisions.items()):
            if name in GOVERNANCE_DECISIONS:
                decision_id = _decision_id(reference)
                if not decision_id:
                    problems.append(f"decision {name}: no decision_id")
                    continue
                problems.extend(self._verify_decision(name, decision_id))
            elif not (reference if isinstance(reference, Mapping) else str(reference or "").strip()):
                problems.append(f"decision {name}: empty consent reference")
            elif name == "H3" and not _decision_id(reference):
                problems.append("decision H3: no decision_id")
            elif name == "H3" and self.resource_ids.get("execution_artifact_id"):
                problems.extend(self._verify_h3(_decision_id(reference)))
            # recorded consent (e.g. H2) is forwarded as given; never a Governance gate
        problems.extend(self._verify_domain_outputs())
        return problems

    # -- completed-phase domain outputs ------------------------------------
    def _get_domain(self, service: str, path: str, what: str) -> tuple[Mapping[str, Any] | None, str | None]:
        try:
            status, payload = self.owner.request(service, "GET", path)
        except (StimulusProofError, KeyError) as exc:
            return None, f"{what}: owner unreadable ({exc})"
        if status != 200 or not isinstance(payload, Mapping) or not payload:
            return None, f"{what}: owner GET returned {status}"
        return payload, None

    @staticmethod
    def _loop_ref(loop: Mapping[str, Any] | None, *places: tuple[str, str]) -> str:
        for section, key in places:
            holder = (loop or {}).get(section)
            if isinstance(holder, Mapping) and str(holder.get(key) or "").strip():
                return str(holder[key])
        return ""

    def _verify_domain_outputs(self) -> list[str]:
        """Re-read the real Teaching/Research/Consultation outputs of completed A/B.

        Uses the per-loop receipts already kept in ``hosted.loops`` (the flat
        resource map is overwritten by B), the existing owner GET routes and
        tenant/identity lineage; never reruns a provider or business suite.
        """

        done = lambda name: self.phases.get(name, {}).get("phase_status") == "completed"  # noqa: E731
        quote = lambda value: urllib.parse.quote(value, safe="")  # noqa: E731
        problems: list[str] = []

        def need(loop_id: str, label: str, value: str) -> str:
            if not value:
                problems.append(f"{loop_id}: completed receipt lacks required {label}")
            return value

        def tenant_ok(label: str, record: Mapping[str, Any]) -> None:
            tenant = _record_tenant(record) or _record_tenant(
                record.get("parameters") if isinstance(record.get("parameters"), Mapping) else {}
            )
            if tenant != self.tenant_id:
                problems.append(f"{label}: tenant {tenant!r} != {self.tenant_id!r}")

        def chain_ref(key: str) -> str:
            value = str(self.resource_ids.get(key) or "").strip()
            if not value:
                problems.append(f"completed phase lacks chain-owned {key} to cross-join owner outputs")
            return value

        def lineage(label: str, record: Mapping[str, Any], expected: Mapping[str, str], need_chain: bool = True) -> None:
            holders = [record.get("metadata"), record.get("parameters"), record]
            holders = [h for h in holders if isinstance(h, Mapping)]
            chain = _record_chain(record) or next(
                (str(h["chain_id"]) for h in holders if str(h.get("chain_id") or "").strip()), ""
            )
            if need_chain and chain != self.chain_id:
                problems.append(f"{label}: chain label {chain!r} != {self.chain_id!r}")
            for key, want in expected.items():
                if not want:
                    continue
                got = next((str(h[key]) for h in holders if str(h.get(key) or "").strip()), "")
                if got != want:
                    problems.append(f"{label}: lineage {key} {got!r} != this chain's {want!r}")

        if done("A_research"):
            alpha = self.loops.get("alpha_replication")
            teaching = self.loops.get("persona_teaching")
            if alpha is None or teaching is None:
                problems.append("A_research completed but alpha/teaching loop receipts are missing")
            else:
                authority_id = need("alpha_replication", "authority_run_id",
                                    self._loop_ref(alpha, ("terminal_output", "authority_run_id"), ("authority_readback", "authority_run_id")))
                domain_id = need("alpha_replication", "domain run id",
                                 self._loop_ref(alpha, ("authority_readback", "domain_run_id"), ("terminal_output", "id")))
                if authority_id:
                    label = f"alpha authority run {authority_id}"
                    run, err = self._get_domain("research", f"/api/research-orchestrator/runs/{quote(authority_id)}", label)
                    if err:
                        problems.append(err)
                    else:
                        params = run.get("parameters") if isinstance(run.get("parameters"), Mapping) else {}
                        embedded = params.get("experiment_run") if isinstance(params.get("experiment_run"), Mapping) else {}
                        tenant_ok(label, run)
                        if run.get("run_id") != authority_id:
                            problems.append(f"{label}: run_id {run.get('run_id')!r} differs")
                        if domain_id and embedded.get("run_id") != domain_id:
                            problems.append(f"{label}: embedded ExperimentRun {embedded.get('run_id')!r} != {domain_id!r}")
                        if embedded.get("status") != "completed":
                            problems.append(f"{label}: embedded ExperimentRun is not completed")
                        spec = self._loop_ref(alpha, ("terminal_output", "strategy_spec_id"))
                        if spec and params.get("strategy_spec_id") != spec:
                            problems.append(f"{label}: strategy_spec_id {params.get('strategy_spec_id')!r} != {spec!r}")
                        registry_id = chain_ref("registry_id")
                        if registry_id and (params.get("strategy_spec_id") != registry_id or (spec and spec != registry_id)):
                            problems.append(
                                f"{label}: strategy_spec_id {params.get('strategy_spec_id')!r} is not this chain's Registry {registry_id!r}"
                            )
                session_id = need("persona_teaching", "session_id",
                                  self._loop_ref(teaching, ("terminal_output", "session_id"), ("authority_readback", "session_id")))
                eval_identity = self._loop_ref(teaching, ("terminal_output", "id"), ("authority_readback", "eval_identity"))
                eval_id = self._loop_ref(teaching, ("terminal_output", "eval_id"))
                if session_id:
                    label = f"teaching session {session_id}"
                    record, err = self._get_domain("training", f"/api/training/sessions/{quote(session_id)}", label)
                    if err:
                        problems.append(err)
                    else:
                        tenant_ok(label, record)
                        if record.get("session_id") != session_id:
                            problems.append(f"{label}: session_id {record.get('session_id')!r} differs")
                        refs = record.get("context_refs") if isinstance(record.get("context_refs"), list) else []
                        if authority_id and not any(
                            isinstance(ref, Mapping) and ref.get("id") == authority_id
                            and (not domain_id or ref.get("domain_run_id") == domain_id)
                            for ref in refs
                        ):
                            problems.append(f"{label}: context_refs do not carry the Alpha authority/domain run identities")
                    readback, err = self._get_domain(
                        "training", f"/api/training/sessions/{quote(session_id)}/terminal-readback", f"{label} terminal readback"
                    )
                    if err:
                        problems.append(err)
                    else:
                        if eval_identity and readback.get("eval_identity") != eval_identity:
                            problems.append(f"{label}: eval_identity differs from the Teaching loop receipt")
                        result = readback.get("evaluation_result") if isinstance(readback.get("evaluation_result"), Mapping) else {}
                        if eval_id and result.get("eval_id") != eval_id:
                            problems.append(f"{label}: evaluation_result.eval_id differs from the Teaching loop receipt")
        if done("B_learning"):
            imitation = self.loops.get("human_imitation_shadow_evaluation")
            consult = self.loops.get("consultation")
            if imitation is None or consult is None:
                problems.append("B_learning completed but imitation/consultation loop receipts are missing")
            else:
                run_id = need("human_imitation_shadow_evaluation", "run_id", self._loop_ref(imitation, ("terminal_output", "run_id")))
                task_id = need("human_imitation_shadow_evaluation", "task_id", self._loop_ref(imitation, ("terminal_output", "task_id")))
                if run_id:
                    label = f"imitation experiment run {run_id}"
                    run, err = self._get_domain("research", f"/api/research-orchestrator/runs/{quote(run_id)}", label)
                    if err:
                        problems.append(err)
                    else:
                        tenant_ok(label, run)
                        if run.get("run_id") != run_id or (task_id and run.get("task_id") != task_id):
                            problems.append(f"{label}: run/task identity differs from the imitation loop receipt")
                        lineage(label, run, {"candidate_id": chain_ref("candidate_id")}, need_chain=False)
                request_id = need("consultation", "request_id", self._loop_ref(consult, ("authority_readback", "request_id")))
                handoff_id = need("consultation", "governance_handoff_id", self._loop_ref(consult, ("terminal_output", "governance_handoff_id")))
                if request_id:
                    label = f"consult request {request_id}"
                    request, err = self._get_domain("consultation", f"/api/consult/requests/{quote(request_id)}", label)
                    if err:
                        problems.append(err)
                    else:
                        tenant_ok(label, request)
                        if request.get("request_id") != request_id:
                            problems.append(f"{label}: request_id {request.get('request_id')!r} differs")
                        if run_id and (request.get("target_type") != "experiment_run" or request.get("target_id") != run_id):
                            problems.append(f"{label}: target is not the imitation ExperimentRun {run_id!r}")
                        teaching = self.loops.get("persona_teaching")
                        lineage(label, request, {
                            "registry_id": chain_ref("registry_id"),
                            "teaching_session_id": self._loop_ref(
                                teaching, ("terminal_output", "session_id"), ("authority_readback", "session_id")
                            ),
                            "dataset_version_id": chain_ref("dataset_version_id"),
                            "candidate_id": chain_ref("candidate_id"),
                            "experiment_run_id": run_id,
                        })
                if handoff_id and request_id:
                    label = f"governance handoff {handoff_id}"
                    handoff, err = self._get_domain("consultation", f"/api/consult/handoffs/{quote(handoff_id)}", label)
                    if err:
                        problems.append(err)
                    else:
                        if handoff.get("handoff_id") != handoff_id or handoff.get("request_id") != request_id:
                            problems.append(f"{label}: handoff/request identity differs")
                        if handoff.get("status") != "acknowledged":
                            problems.append(f"{label}: status {handoff.get('status')!r} is not acknowledged")
        return problems

    def _verify_decision(self, name: str, decision_id: str) -> list[str]:
        status, record = self.owner.request(
            "governance", "GET", APPROVAL_READ.format(id=urllib.parse.quote(decision_id, safe=""))
        )
        record = _unwrap(record)
        if status != 200 or not record:
            return [f"decision {name} {decision_id}: owner GET returned {status}"]
        problems: list[str] = []
        if _record_tenant(record) != self.tenant_id:
            problems.append(f"decision {name} {decision_id}: tenant mismatch")
        if record.get("decision_state") != "decided" or record.get("decision") != "approved":
            problems.append(
                f"decision {name} {decision_id}: not an approved decided record "
                f"(state={record.get('decision_state')!r} decision={record.get('decision')!r})"
            )
        registry_id = self.resource_ids.get("registry_id")
        if name == "H1" and registry_id and record.get("target_id") != registry_id:
            problems.append(f"decision H1 {decision_id}: targets {record.get('target_id')!r}, not {registry_id!r}")
        return problems

    def _verify_h3(self, decision_id: str) -> list[str]:
        """H3 must be a live decision for the derived artifact, never the Spec's H1.

        Same exact-ID read and expected fields Hosted C enforces before covered writes.
        """
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from l12_owner_auth import HostedPause, require_decided_approval

        def read(wanted_id: str) -> Mapping[str, Any] | None:
            status, record = self.owner.request(
                "governance", "GET", APPROVAL_READ.format(id=urllib.parse.quote(wanted_id, safe=""))
            )
            record = _unwrap(record)
            if status != 200 or not isinstance(record, Mapping) or record.get("decision_id") != wanted_id:
                return None
            return record

        ids = self.resource_ids
        try:
            require_decided_approval(
                read,
                {"decision_id": decision_id},
                point="H3",
                blocked_before="execution_artifact_approval",
                tenant_id=self.tenant_id,
                expected={
                    "target_type": "registry_entry",
                    "target_id": ids.get("execution_artifact_id"),
                    "target_version": ids.get("execution_artifact_version"),
                    "candidate_digest": ids.get("execution_artifact_checksum"),
                    "capital_pool_id": ids.get("capital_pool_id"),
                    "persona_id": ids.get("persona_id"),
                },
            )
        except HostedPause as exc:
            return [f"decision {exc.detail}"]
        return []

    def _fill_pre_edit_lineage(self, record: dict[str, Any]) -> dict[str, Any]:
        """A completed A receipt without pre-edit lineage is incomplete for that field only.

        Fill ``pre_edit_eval_id``/``pre_edit_evaluated_at`` from Training owner GETs so B receives
        them as predecessors; never re-run A, write, or recreate its resources. Pause otherwise.
        """
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from l12_owner_auth import (
            PRE_EDIT_EVALUATION_ABSENT,
            HostedPause,
            persona_service_subjects,
            resolve_pre_edit_lineage,
        )

        blocked = f"A_research:{PRE_EDIT_EVALUATION_ABSENT}"
        session_id = str(self.resource_ids.get("teaching_session_id") or "").strip() or self._loop_ref(
            self.loops.get("persona_teaching"), ("terminal_output", "session_id"), ("authority_readback", "session_id")
        )
        if not session_id:
            return self._result("paused", blocked, evidence=[f"{PRE_EDIT_EVALUATION_ABSENT}: completed A has no teaching_session_id"])

        def get(path: str) -> Any:
            status, payload = self.owner.request("training", "GET", path)
            return payload if status == 200 else None

        try:
            lineage = resolve_pre_edit_lineage(get, session_id, persona_service_subjects(), blocked_before=blocked)
        except HostedPause as paused:
            return self._result("paused", paused.blocked_before, evidence=[paused.detail])
        except (StimulusProofError, KeyError) as exc:
            return self._result("paused", blocked, evidence=[f"Training owner unreadable for pre-edit lineage ({exc})"])
        self.resource_ids.update({key: _typed_id(key, value) for key, value in lineage.items()})
        record["pre_edit_lineage"] = "resolved_from_training_owner"
        return record

    # -- phase ordering ---------------------------------------------------
    def _check_order(self) -> None:
        index = HOSTED_PHASES.index(self.phase)
        if self.phase == "E_close":
            return  # retirement is also the governed exit when the chain stopped early
        if index and self.phases.get(HOSTED_PHASES[index - 1], {}).get("phase_status") != "completed":
            raise StimulusProofError(
                f"phase {self.phase} requires completed predecessor phase {HOSTED_PHASES[index - 1]}"
            )

    def _result(self, status: str, blocked_before: str | None = None, **extra: Any) -> dict[str, Any]:
        record = {
            "phase": self.phase,
            "phase_status": status,
            "blocked_before": blocked_before,
            "updated_at": _utc_now(),
            **({"accepted_identity": dict(self.accepted_identity)} if self.accepted_identity is not None else {}),
            **extra,
        }
        self.phases[self.phase] = record
        return record

    # -- dispatch ---------------------------------------------------------
    def run(self) -> Evidence:
        evidence = self.gate.evidence
        try:
            self._check_order()
            previous = self.phases.get(self.phase, {})
            # E_close verifies and rejects per record instead of pausing as a whole.
            problems = [] if self.phase == "E_close" else self.verify_predecessors()
            if previous.get("phase_status") == "completed" and self.phase not in {"D_observe", "E_close"} and not problems:
                record = dict(previous, reused=True)  # old receipt is a hint; owner truth just re-verified
                self.phases[self.phase] = record
                if self.phase == "A_research" and not self.resource_ids.get("pre_edit_eval_id"):
                    record = self._fill_pre_edit_lineage(record)
            else:
                if problems:
                    record = self._result("paused", f"{self.phase}:predecessor_verification", evidence=problems)
                elif self.phase == "E_close":
                    record = self._close()
                else:
                    record = self._launch_phase()
            evidence.status = "passed" if record["phase_status"] == "completed" else record["phase_status"]
            if record["phase_status"] == "failed":
                evidence.error = str(record.get("error") or "phase failed")
            return evidence
        except Exception as exc:
            evidence.status, evidence.error = "failed", f"{type(exc).__name__}: {exc}"
            self._result("failed", error=evidence.error)
            raise
        finally:
            evidence.loops = [self.loops[k] for k in CANONICAL_LOOP_IDS if k in self.loops]
            evidence.hosted = self._receipt()
            evidence.write()

    def _loop_set_problems(self) -> list[str]:
        problems = list(self._loop_receipt_errors)
        if not isinstance(self.loops, Mapping):
            problems.append("loops must be a mapping")
            return problems
        require_shape = self.accepted_identity is not None or self.pair_identity_verified is not None
        seen: set[str] = set()
        for key, item in self.loops.items():
            if not isinstance(key, str) or key not in _CANONICAL_LOOP_SET:
                problems.append(f"noncanonical loop id {key!r}")
                continue
            if not isinstance(item, Mapping):
                problems.append(f"loop {key!r} receipt must be an object")
                continue
            if item.get("loop_id") != key:
                problems.append(f"loop {key!r} receipt loop_id {item.get('loop_id')!r} does not match key")
                continue
            if require_shape:
                _, shape_errors = validate_normalized_loop_receipt(item, expected_loop_id=key)
                if shape_errors:
                    for err in shape_errors:
                        msg = f"loop {key!r} invalid receipt: {err}"
                        if msg not in problems:
                            problems.append(msg)
                    continue
            seen.add(key)
        missing = [lid for lid in CANONICAL_LOOP_IDS if lid not in seen]
        if missing:
            problems.append(f"missing canonical loops: {missing}")
        return problems

    def _phase_pair_problems(self) -> list[str]:
        problems: list[str] = []
        if self.pair_identity_mismatch is not None:
            problems.append(self.pair_identity_mismatch)
        if self.pair_identity_verified is False and not problems:
            problems.append("FE/BFF accepted pair identity is not verified")
        for p in HOSTED_PHASES:
            record = self.phases.get(p)
            if not isinstance(record, Mapping):
                continue
            if self.accepted_identity is not None:
                raw_phase_id = record.get("accepted_identity")
                if raw_phase_id is None:
                    problems.append(f"phase {p} lacks accepted_identity")
                else:
                    try:
                        parsed = _parse_accepted_pair(raw_phase_id, label=f"phase {p} accepted_identity")
                    except StimulusProofError as exc:
                        problems.append(str(exc))
                    else:
                        if parsed != self.accepted_identity:
                            problems.append(
                                f"phase {p} FE/BFF pair {parsed} != current accepted pair {self.accepted_identity}"
                            )
            elif "accepted_identity" in record:
                problems.append(f"phase {p} carries accepted_identity without a verified current pair")
        return problems

    def _receipt(self) -> dict[str, Any]:
        current = self.phases.get(self.phase, {})
        all_done = all(self.phases.get(p, {}).get("phase_status") == "completed" for p in HOSTED_PHASES)
        # The parent cannot read the baseline fleet count; without it the chain is not proven closed.
        all_done = all_done and self.phases.get("E_close", {}).get("baseline_fleet_check") == "verified"
        loop_problems = self._loop_set_problems()
        pair_problems = self._phase_pair_problems()
        emitted_loops = [self.loops[k] for k in CANONICAL_LOOP_IDS if k in self.loops]
        exact_canonical_loops = (
            not loop_problems
            and len(emitted_loops) == len(CANONICAL_LOOP_IDS)
            and tuple(item.get("loop_id") for item in emitted_loops) == CANONICAL_LOOP_IDS
        )
        all12 = bool(all_done and exact_canonical_loops and not pair_problems)
        payload: dict[str, Any] = {
            "all12_passed": all12,
            # An all-12 that used the labelled operator stimulus is operator-induced, never natural.
            "all12_natural": bool(all12 and self.l10_trigger == "natural"),
            "baseline_fleet": self.baseline_fleet,
            "blocked_before": current.get("blocked_before"),
            "chain_id": self.chain_id,
            "decisions": self.decisions,
            "l10_trigger": self.l10_trigger,
            "loops": emitted_loops,
            "phase": self.phase,
            "phase_status": current.get("phase_status"),
            "phases": self.phases,
            "resource_ids": self.resource_ids,
            "schema_version": HOSTED_RECEIPT_SCHEMA,
            "tenant_id": self.tenant_id,
        }
        if self.accepted_identity is not None:
            payload["accepted_identity"] = dict(self.accepted_identity)
        if self.pair_identity_verified is not None:
            payload["pair_identity_verified"] = self.pair_identity_verified
        if self.pair_identity_mismatch is not None:
            payload["pair_identity_mismatch"] = self.pair_identity_mismatch
        emitted_loop_errors = loop_problems if self.phase == "E_close" else list(self._loop_receipt_errors)
        if emitted_loop_errors:
            payload["loop_set_errors"] = emitted_loop_errors
        return payload

    def _capture_baseline(self) -> str | None:
        """Record the fleet before the first relevant mutation; return a pause cause if unreadable."""

        if self.baseline_fleet or self.resource_ids.get("runtime_binding_id") or self.resource_ids.get("capital_binding_id"):
            return None  # already recorded, or too late to claim a pre-mutation baseline
        status, payload = self.owner.request("runtime", "GET", FLEET_PATH)
        snapshot = _fleet_snapshot(payload) if status == 200 else None
        if snapshot is None:
            return f"runtime fleet desired-state read returned {status}; baseline cannot be recorded"
        self.baseline_fleet = dict(snapshot, recorded_at=_utc_now())
        return None

    def _launch_phase(self) -> dict[str, Any]:
        domain = HOSTED_PHASE_SUITE[self.phase]
        if self.phase == "C_promote":
            cause = self._capture_baseline()
            if cause:
                return self._result("paused", "C_promote:baseline_unavailable", evidence=[cause])
        with tempfile.TemporaryDirectory(prefix="pantheon-l12-hosted-") as temp_dir:
            root = Path(temp_dir)
            input_path = root / "chain-input.json"
            input_path.write_text(
                json.dumps(
                    {
                        "chain_id": self.chain_id,
                        "decisions": self.decisions,
                        "phase": self.phase,
                        "predecessors": self.resource_ids,
                        **(
                            {"operator_test_stimuli": self.operator_test_stimuli}
                            if self.phase == "D_observe" and self.operator_test_stimuli
                            else {}
                        ),
                    },
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            ids_path = root / "created-resource-ids.json"
            try:
                self.gate._run_domain_suite(
                    domain,
                    root / f"{domain}-report.json",
                    extra_env={
                        HOSTED_FLAG: "1",
                        "PANTHEON_L12_HOSTED_CHAIN_PHASE": self.phase,
                        "PANTHEON_L12_HOSTED_CHAIN_INPUT": str(input_path),
                        HOSTED_IDS_PATH_ENV: str(ids_path),
                    },
                    accepted_statuses=("passed", "paused"),
                )
            finally:
                # The child flushes every id it creates; keep them even if it crashed or the
                # report is unusable, so E_close can still retire what the phase created.
                self._merge_created_ids(ids_path)
        report = self.gate._reports[domain]
        if report.get("chain_id") != self.chain_id or report.get("phase") != self.phase:
            raise StimulusProofError(f"{domain} receipt does not echo chain id and phase")
        status = str(report.get("phase_status") or "")
        if status not in HOSTED_PHASE_STATUSES:
            raise StimulusProofError(f"{domain} receipt phase_status {status!r} is not recognised")
        reported = report.get("resource_ids") or {}
        if not isinstance(reported, Mapping):
            raise StimulusProofError(f"{domain} receipt resource_ids must be an object")
        self.resource_ids.update(
            {str(k): _typed_id(str(k), v) for k, v in reported.items() if str(v or "").strip()}
        )
        cases = _report_cases(domain, report)
        wanted = HOSTED_PHASE_LOOPS[self.phase]
        partial: dict[str, str] = {}
        for loop_id, loop_domain, case_key in LOOP_CASES:
            if loop_id in wanted and case_key in cases:
                try:
                    self.loops[loop_id] = _normalize_case(
                        loop_id=loop_id, domain=loop_domain, source_case=cases[case_key]
                    )
                except StimulusProofError as exc:
                    if status == "completed":
                        raise
                    # A paused phase's unfinished case is progress, not a completed loop.
                    partial[loop_id] = str(exc)
        if status == "completed":
            missing = [loop_id for loop_id in wanted if loop_id not in self.loops]
            if missing:
                raise StimulusProofError(f"{self.phase} completed without loop evidence for {missing}")
        extra_result: dict[str, Any] = {
            "partial_cases": partial,
            "report_sha256": self.gate.evidence.domain_suites[domain]["report_sha256"],
        }
        observations = report.get("observations")
        if isinstance(observations, Mapping) and observations:
            extra_result["observations"] = dict(observations)
        trigger = report.get("l10_trigger")
        if self.phase == "D_observe" and trigger in {"natural", "operator_test_stimulus"}:
            if self.l10_trigger != "operator_test_stimulus":  # never downgrade a recorded stimulus
                self.l10_trigger = trigger
            extra_result["l10_trigger"] = self.l10_trigger
        detail = report.get("detail")
        if status == "paused" and isinstance(detail, str) and detail.strip():
            extra_result["detail"] = detail.strip()
        return self._result(
            status,
            report.get("blocked_before"),
            **extra_result,
        )

    def _merge_created_ids(self, ids_path: Path) -> None:
        try:
            created = json.loads(ids_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(created, Mapping):
            return
        for key, value in created.items():
            try:
                self.resource_ids[str(key)] = _typed_id(str(key), value)
            except StimulusProofError:
                continue  # an unusable id is never retired; the report path still rejects it loudly

    # -- E_close ----------------------------------------------------------
    def _close(self) -> dict[str, Any]:
        actor = str(getattr(self.owner, "actor_id", "") or "")
        roles = tuple(getattr(self.owner, "roles", ()) or ())
        retired: list[dict[str, Any]] = []
        retained: list[dict[str, Any]] = []
        rejected: list[str] = []
        incomplete: list[str] = []
        failures: list[str] = []
        verified: set[str] = set()
        pre_close_fleet = self._capture_pre_close_nonchain()
        for kind, spec in RECORD_SPECS.items():
            record_id = self.resource_ids.get(kind)
            if not record_id:
                continue
            quoted = urllib.parse.quote(record_id, safe="")
            path = spec.read_path.format(id=quoted)
            status, record = self._read(spec, path)
            mismatch = self._check_scope(kind, record_id, record) if status == 200 else f"{kind} {record_id}: GET {status}"
            if mismatch:
                rejected.append(mismatch)  # unrelated or missing: never touched, never retired
                continue
            verified.add(kind)
            if _record_state(record) in spec.retired_states:
                retired.append({"kind": kind, "id": record_id, "already": True})
                continue
            if kind == "plan_id" and _record_state(record) == "executed":
                # An executed plan is immutable (executed -> aborted is refused): retire its saga instead.
                self._retire_executed_plan_saga(record_id, retired, retained, incomplete, failures)
                continue
            bff_retire = getattr(self.owner, "retire_chain_paper_capital", None)
            if kind in ("capital_binding_id", "capital_pool_id") and callable(bff_retire) and self.owner._bff_capital():
                # Hosted Capital retirement is the BFF capital-only entry (binding before pool); the
                # harness never signs a Capital write or borrows a service identity.
                persona_id = self.resource_ids.get("persona_id")
                pool_id = self.resource_ids.get("capital_pool_id")
                binding_id = self.resource_ids.get("capital_binding_id")
                if not (persona_id and pool_id and binding_id):
                    incomplete.append(f"{kind} {record_id}: BFF capital retirement needs persona, pool and binding ids")
                    continue
                pair_problem = self._capital_pair_mismatch(persona_id, pool_id, binding_id)
                if pair_problem:
                    if pair_problem not in rejected:
                        rejected.append(pair_problem)  # the compound call can change both: nothing is sent
                    continue
                code = bff_retire(persona_id, pool_id, binding_id, self.chain_id)
            else:
                identity = getattr(self.owner, "identity_for", None)
                body_actor, body_roles = identity(spec.service) if callable(identity) else (actor, roles)
                body = spec.retire_body(record, self.chain_id, body_actor, body_roles)
                if body is None:
                    incomplete.append(f"{kind} {record_id}: executing identity has no role for retirement")
                    continue
                code, _ = self.owner.request(
                    spec.service,
                    spec.retire_method or "POST",
                    spec.retire_path.format(id=quoted),
                    body,
                    idempotency_key=f"{self.chain_id}-e-close-{kind}",
                )
            if code not in (200, 201, 202):
                failures.append(f"{kind} {record_id}: retire returned {code}")
                continue
            status, after = self._read(spec, path)  # acceptance is not retirement: read it back
            if status == 200 and _record_state(after) in spec.retired_states:
                retired.append({"kind": kind, "id": record_id, "http": code})
            else:
                incomplete.append(f"{kind} {record_id}: retire accepted ({code}) but state is {_record_state(after)!r}")
        h1 = _decision_id(self.decisions.get("H1"))
        if h1:
            self._revoke_h1(h1, verified, actor, roles, retired, rejected, incomplete, failures)
        residual = sorted(k for k in self.resource_ids if k not in RECORD_SPECS)
        baseline_check, baseline_note, baseline_details = self._baseline_check(pre_close_fleet)
        if baseline_check != "verified":
            incomplete.append(f"baseline fleet: {baseline_note}")
        pending = rejected + incomplete
        return self._result(
            "failed" if failures else ("paused" if pending else "completed"),
            "E_close:cleanup_incomplete" if pending and not failures else None,
            error="; ".join(failures) or None,
            retired=retired,
            retained_history=retained,
            rejected_unrelated=rejected,
            incomplete_cleanup=incomplete,
            residual_non_retirable=residual,
            baseline_fleet_check=baseline_check,
            **baseline_details,
        )

    def _retire_executed_plan_saga(self, plan_id, retired, retained, incomplete, failures) -> None:
        """Retire the same-plan deployment saga; the executed plan itself stays as labelled history."""
        label = f"plan_id {plan_id}"
        binding_id = self.resource_ids.get("runtime_binding_id")
        if not binding_id or not any(r.get("kind") == "runtime_binding_id" for r in retired):
            incomplete.append(f"{label}: executed; runtime binding is not retired, saga left untouched")
            return
        quoted = urllib.parse.quote(plan_id, safe="")
        status, listed = self.owner.request("deployment", "GET", f"/api/deployment/sagas?plan_id={quoted}")
        items = listed if isinstance(listed, list) else (listed.get("sagas") or listed.get("items") or []) if isinstance(listed, Mapping) else []
        sagas = [
            s for s in items
            if isinstance(s, Mapping) and s.get("plan_id") == plan_id and s.get("tenant_id") == self.tenant_id
        ]
        if status != 200 or len(sagas) != 1 or not sagas[0].get("saga_id"):
            incomplete.append(f"{label}: expected exactly one same-plan saga (GET {status}, found {len(sagas)})")
            return
        saga = sagas[0]
        if saga.get("binding_id") != binding_id:
            incomplete.append(f"{label}: saga {saga['saga_id']} binding {saga.get('binding_id')!r} != chain runtime binding {binding_id!r}")
            return
        saga_id = urllib.parse.quote(str(saga["saga_id"]), safe="")
        saga_path = f"/api/deployment/sagas/{saga_id}"
        state = str(saga.get("status") or "").lower()
        http = None
        if state != "retired":
            if state != "retiring":
                http, _ = self.owner.request(
                    "deployment", "POST", f"{saga_path}/retire",
                    {"reason": f"{self.chain_id} E_close"}, idempotency_key=f"{self.chain_id}-e-close-saga",
                )
                if http not in (200, 201, 202):
                    failures.append(f"{label}: saga retire returned {http}")
                    return
            http, _ = self.owner.request(
                "deployment", "POST", f"{saga_path}/retire/finalize",
                {"note": f"{self.chain_id} E_close"}, idempotency_key=f"{self.chain_id}-e-close-saga-finalize",
            )
            if http not in (200, 201, 202):
                failures.append(f"{label}: saga retire finalize returned {http}")
                return
        status, after = self.owner.request("deployment", "GET", saga_path)
        after_state = str(_unwrap(after).get("status") or "").lower() if status == 200 else ""
        if after_state != "retired":
            incomplete.append(f"{label}: saga {saga['saga_id']} retire accepted but state is {after_state!r}")
            return
        retained.append({
            "kind": "plan_id", "id": plan_id, "plan_state": "executed",
            "saga_id": saga["saga_id"], "saga_state": "retired", "binding_id": binding_id,
            "note": "executed plan is immutable; retained as history, not retired",
        })

    def _is_this_chain_record(
        self, record_id: str, record: Mapping[str, Any] | None = None
    ) -> bool:
        """True only for records owned by this chain; other chains are unrelated non-chain records."""

        rid = str(record_id or "").strip()
        chain_ids = {
            str(self.resource_ids.get(k) or "").strip()
            for k in ("runtime_binding_id", "execution_artifact_id", "registry_id")
        } - {""}
        if rid and (rid in chain_ids or rid.startswith(f"hosted-all12-{self.chain_id}-")):
            return True
        if isinstance(record, Mapping):
            chain = str(record.get("chain_id") or "").strip() or _record_chain(record)
            if chain == self.chain_id:
                return True
        return False

    @staticmethod
    def _comparable_nonchain_state(state: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(state, Mapping):
            return None
        return {k: v for k, v in state.items() if k != "diagnostics"}

    def _capture_pre_close_nonchain(self) -> dict[str, Any] | None:
        """Capture active non-chain bindings, owner state, and exposed versions at E_close start."""

        if not self.baseline_fleet:
            return None
        status, payload = self.owner.request("runtime", "GET", FLEET_PATH)
        snapshot = _fleet_snapshot(payload) if status == 200 else None
        if snapshot is None:
            return {"unreadable": f"runtime fleet desired-state read before E_close returned {status}"}
        fleet_items = {
            str(item["binding_id"]): item
            for item in (payload.get("bindings") or [])
            if isinstance(item, Mapping) and item.get("binding_id")
        }
        nonchain_ids = [
            bid
            for bid in snapshot["binding_ids"]
            if not self._is_this_chain_record(bid, fleet_items.get(bid, {}))
        ]
        bindings: dict[str, dict[str, Any]] = {}
        for bid in nonchain_ids:
            state = self._read_nonchain_binding_state(bid, fleet_items.get(bid, {}))
            if self._is_this_chain_record(bid, state):
                continue
            bindings[bid] = state
        return {
            "captured_at": _utc_now(),
            "nonchain_binding_ids": sorted(bindings),
            "bindings": bindings,
        }

    def _read_nonchain_binding_state(
        self, binding_id: str, fleet_item: Mapping[str, Any]
    ) -> dict[str, Any]:
        quoted = urllib.parse.quote(binding_id, safe="")
        status, raw = self.owner.request("runtime", "GET", f"/api/runtime-bindings/{quoted}")
        rec = _unwrap(raw) if status == 200 else {}
        source = rec if (status == 200 and rec) else fleet_item
        meta = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
        artifact_id = str(source.get("artifact_id") or fleet_item.get("artifact_id") or "").strip()
        reg_status: int | None = None
        reg_state: dict[str, Any] | None = None
        if status == 200 and rec and artifact_id:
            art_quoted = urllib.parse.quote(artifact_id, safe="")
            reg_status, raw_art = self.owner.request(
                "registry", "GET", f"/api/registry/strategy-artifacts/{art_quoted}"
            )
            art = _unwrap(raw_art) if reg_status == 200 else {}
            if reg_status == 200 and art:
                reg_state = {
                    "registry_id": str(art.get("registry_id") or artifact_id),
                    "tenant_id": _record_tenant(art),
                    "chain_id": _record_chain(art),
                    "artifact_state": _record_state(art),
                    "artifact_type": str(art.get("artifact_type") or ""),
                    "strategy_id": str(art.get("strategy_id") or ""),
                    "version": str(art.get("version") or ""),
                    "checksum": str(art.get("checksum") or ""),
                    "approval_decision_id": str(art.get("approval_decision_id") or ""),
                    "retired_at": art.get("retired_at"),
                }
        return {
            "binding_id": str(source.get("binding_id") or binding_id),
            "owner_get_status": status if (status != 200 or rec) else 404,
            "tenant_id": _record_tenant(source),
            "chain_id": _record_chain(source),
            "status": _record_state(source),
            "deployment_mode": str(source.get("deployment_mode") or ""),
            "execution_mode": str(source.get("execution_mode") or ""),
            "runtime_id": str(source.get("runtime_id") or ""),
            "artifact_id": artifact_id,
            "artifact_version": str(source.get("artifact_version") or fleet_item.get("artifact_version") or ""),
            "effective_at": str(source.get("effective_at") or fleet_item.get("effective_at") or ""),
            "retired_at": source.get("retired_at") if "retired_at" in source else fleet_item.get("retired_at"),
            "registry_artifact_status": reg_status,
            "registry_version": str((reg_state or {}).get("version") or ""),
            "registry_tenant_id": str((reg_state or {}).get("tenant_id") or ""),
            "registry_chain_id": str((reg_state or {}).get("chain_id") or ""),
            "registry_retired_at": (reg_state or {}).get("retired_at"),
            "diagnostics": {
                "plan_id": str(source.get("plan_id") or ""),
                "capital_pool_id": str(source.get("capital_pool_id") or ""),
                "persona_capital_binding_id": str(source.get("persona_capital_binding_id") or ""),
                "persona_id": str(
                    meta.get("persona_id") or source.get("persona_id") or fleet_item.get("persona_id") or ""
                ),
                "artifact_checksum": str(meta.get("artifact_checksum") or ""),
                "deployment_correlation_id": str(meta.get("deployment_correlation_id") or ""),
                "deployment_saga_id": str(meta.get("deployment_saga_id") or ""),
                "deployment_trace_id": str(meta.get("deployment_trace_id") or ""),
                "registry_artifact": reg_state,
            },
        }

    def _verify_nonchain_binding_state(
        self, binding_id: str, state: Mapping[str, Any], *, require_owner_get: bool
    ) -> str | None:
        owner_status = state.get("owner_get_status")
        if require_owner_get and owner_status != 200:
            return f"non-chain binding {binding_id}: Runtime owner GET returned {owner_status}"
        if owner_status not in (200, 404):
            return f"non-chain binding {binding_id}: Runtime owner GET returned {owner_status}"
        tenant = str(state.get("tenant_id") or "")
        if (owner_status == 200 or tenant) and tenant != self.tenant_id:
            return f"non-chain binding {binding_id}: tenant {tenant!r} != {self.tenant_id!r}"
        if self._is_this_chain_record(binding_id, state):
            return f"non-chain binding {binding_id}: carries this chain identity {self.chain_id!r}"
        status = str(state.get("status") or "")
        if (owner_status == 200 or status) and status != "active":
            return f"non-chain binding {binding_id}: status is {status!r}, expected 'active'"
        if state.get("retired_at") is not None:
            return f"non-chain binding {binding_id}: retired_at is {state.get('retired_at')!r}, expected None"
        mode = str(state.get("deployment_mode") or "")
        if mode and mode != "paper":
            return f"non-chain binding {binding_id}: deployment_mode is {mode!r}, expected 'paper'"
        if owner_status == 200 or require_owner_get:
            for field in ("runtime_id", "artifact_id", "artifact_version"):
                if not str(state.get(field) or "").strip():
                    return f"non-chain binding {binding_id}: missing required owner field {field}"
        reg_status = state.get("registry_artifact_status")
        if require_owner_get and reg_status != 200:
            return (
                f"non-chain binding {binding_id} artifact {state.get('artifact_id')!r}: "
                f"Registry owner GET returned {reg_status}"
            )
        if reg_status is not None and reg_status not in (200, 404):
            return (
                f"non-chain binding {binding_id} artifact {state.get('artifact_id')!r}: "
                f"Registry owner GET returned {reg_status}"
            )
        if reg_status == 200:
            reg_tenant = str(state.get("registry_tenant_id") or "")
            if reg_tenant and reg_tenant != self.tenant_id:
                return (
                    f"non-chain binding {binding_id} artifact {state.get('artifact_id')}: "
                    f"tenant {reg_tenant!r} != {self.tenant_id!r}"
                )
            if self._is_this_chain_record(
                str(state.get("artifact_id") or ""),
                {"chain_id": state.get("registry_chain_id")},
            ):
                return (
                    f"non-chain binding {binding_id} artifact {state.get('artifact_id')}: "
                    f"carries this chain identity {self.chain_id!r}"
                )
            if state.get("registry_retired_at") is not None:
                return (
                    f"non-chain binding {binding_id} artifact {state.get('artifact_id')}: "
                    f"retired_at is {state.get('registry_retired_at')!r}, expected None"
                )
            art_ver = str(state.get("artifact_version") or "")
            reg_ver = str(state.get("registry_version") or "")
            if not reg_ver or (art_ver and reg_ver != art_ver):
                return (
                    f"non-chain binding {binding_id} artifact {state.get('artifact_id')}: "
                    f"Registry version {reg_ver!r} != binding artifact_version {art_ver!r}"
                )
        return None

    def _verify_pre_close_replacement(
        self,
        removed_ids: list[str],
        added_ids: list[str],
        pre_close_fleet: Mapping[str, Any],
        post_close_bindings: Mapping[str, Mapping[str, Any]],
        active_count: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        baseline_recorded_at = _parse_iso_utc((self.baseline_fleet or {}).get("recorded_at"))
        e_started_at = _parse_iso_utc(pre_close_fleet.get("captured_at"))
        retired_baseline_records: list[dict[str, Any]] = []

        for old_id in removed_ids:
            quoted = urllib.parse.quote(old_id, safe="")
            status, raw = self.owner.request("runtime", "GET", f"/api/runtime-bindings/{quoted}")
            old_rec = _unwrap(raw) if status == 200 else {}
            if status != 200 or not old_rec:
                return None, f"historical baseline binding {old_id}: Runtime owner GET returned {status}"
            tenant = _record_tenant(old_rec)
            if tenant != self.tenant_id:
                return None, f"historical baseline binding {old_id}: tenant {tenant!r} != {self.tenant_id!r}"
            if self._is_this_chain_record(old_id, old_rec):
                return None, f"historical baseline binding {old_id}: carries this chain identity {self.chain_id!r}"
            state = _record_state(old_rec)
            if state != "retired":
                return None, f"historical baseline binding {old_id}: status is {state!r}, expected 'retired'"
            old_mode = str(old_rec.get("deployment_mode") or "")
            if old_mode and old_mode != "paper":
                return (
                    None,
                    f"historical baseline binding {old_id}: deployment_mode is {old_mode!r}",
                )
            retired_at_str = str(old_rec.get("retired_at") or "").strip()
            retired_dt = _parse_iso_utc(retired_at_str)
            if retired_dt is None:
                return None, f"historical baseline binding {old_id}: missing or invalid retired_at {old_rec.get('retired_at')!r}"
            if baseline_recorded_at is not None and retired_dt < baseline_recorded_at:
                return (
                    None,
                    f"historical baseline binding {old_id}: retired_at {retired_at_str} precedes "
                    f"baseline recorded_at {(self.baseline_fleet or {}).get('recorded_at')}",
                )
            if e_started_at is not None and retired_dt > e_started_at:
                return (
                    None,
                    f"historical baseline binding {old_id}: retired_at {retired_at_str} is after "
                    f"E_close start {pre_close_fleet.get('captured_at')}",
                )
            effective_str = str(old_rec.get("effective_at") or "").strip()
            effective_dt = _parse_iso_utc(effective_str)
            if effective_str and effective_dt is None:
                return None, f"historical baseline binding {old_id}: invalid effective_at {old_rec.get('effective_at')!r}"
            if effective_dt is not None and effective_dt > retired_dt:
                return (
                    None,
                    f"historical baseline binding {old_id}: effective_at {effective_str} is after retired_at {retired_at_str}",
                )
            for field in ("runtime_id", "artifact_id", "artifact_version"):
                if not str(old_rec.get(field) or "").strip():
                    return None, f"historical baseline binding {old_id}: missing owner field {field}"
            old_art_id = str(old_rec.get("artifact_id") or "").strip()
            art_status, raw_art = self.owner.request(
                "registry", "GET", f"/api/registry/strategy-artifacts/{urllib.parse.quote(old_art_id, safe='')}"
            )
            if art_status not in (200, 404):
                return (
                    None,
                    f"historical baseline binding {old_id} artifact {old_art_id}: Registry owner GET returned {art_status}",
                )
            old_art = _unwrap(raw_art) if art_status == 200 else {}
            if art_status == 200 and old_art:
                art_tenant = _record_tenant(old_art)
                if (art_tenant and art_tenant != self.tenant_id) or self._is_this_chain_record(old_art_id, old_art):
                    return (
                        None,
                        f"historical baseline binding {old_id} artifact {old_art_id}: invalid tenant or chain label",
                    )
                if str(old_art.get("version") or "") != str(old_rec.get("artifact_version") or ""):
                    return (
                        None,
                        f"historical baseline binding {old_id} artifact {old_art_id}: "
                        f"Registry version {old_art.get('version')!r} != binding artifact_version {old_rec.get('artifact_version')!r}",
                    )
            old_meta = old_rec.get("metadata") if isinstance(old_rec.get("metadata"), Mapping) else {}
            retired_baseline_records.append(
                {
                    "binding_id": old_id,
                    "status": state,
                    "effective_at": effective_str,
                    "retired_at": retired_at_str,
                    "runtime_id": str(old_rec.get("runtime_id") or ""),
                    "artifact_id": old_art_id,
                    "artifact_version": str(old_rec.get("artifact_version") or ""),
                    "registry_version": str(old_art.get("version") or ""),
                    "deployment_correlation_id": str(old_meta.get("deployment_correlation_id") or ""),
                    "deployment_saga_id": str(old_meta.get("deployment_saga_id") or ""),
                    "deployment_trace_id": str(old_meta.get("deployment_trace_id") or ""),
                    "retirement_telemetry_event_id": str(old_meta.get("retirement_telemetry_event_id") or ""),
                    "retirement_telemetry_acked_at": str(old_meta.get("retirement_telemetry_acked_at") or ""),
                    "persona_id": str(old_meta.get("persona_id") or old_rec.get("persona_id") or ""),
                    "plan_id": str(old_rec.get("plan_id") or ""),
                    "capital_pool_id": str(old_rec.get("capital_pool_id") or ""),
                    "persona_capital_binding_id": str(old_rec.get("persona_capital_binding_id") or ""),
                    "artifact_state": _record_state(old_art) if old_art else "",
                    "artifact_checksum": str(old_art.get("checksum") or old_meta.get("artifact_checksum") or ""),
                    "approval_decision_id": str(old_art.get("approval_decision_id") or ""),
                }
            )

        replacement_active_records: list[dict[str, Any]] = []
        for new_id in added_ids:
            new_state = post_close_bindings.get(new_id)
            if new_state is None:
                return None, f"replacement binding {new_id}: not present in post-close non-chain bindings"
            problem = self._verify_nonchain_binding_state(new_id, new_state, require_owner_get=True)
            if problem:
                return None, f"replacement {problem}"
            effective_str = str(new_state.get("effective_at") or "").strip()
            effective_dt = _parse_iso_utc(effective_str)
            if effective_dt is None:
                return None, f"replacement binding {new_id}: missing or invalid effective_at {effective_str!r}"
            if e_started_at is not None and effective_dt > e_started_at:
                return (
                    None,
                    f"replacement binding {new_id}: effective_at {effective_str} is after "
                    f"E_close start {pre_close_fleet.get('captured_at')}",
                )
            diag = new_state.get("diagnostics") if isinstance(new_state.get("diagnostics"), Mapping) else {}
            art = diag.get("registry_artifact") if isinstance(diag.get("registry_artifact"), Mapping) else {}
            replacement_active_records.append(
                {
                    "binding_id": new_id,
                    "status": new_state["status"],
                    "effective_at": effective_str,
                    "runtime_id": new_state["runtime_id"],
                    "artifact_id": new_state["artifact_id"],
                    "artifact_version": new_state["artifact_version"],
                    "registry_version": new_state["registry_version"],
                    "deployment_correlation_id": str(diag.get("deployment_correlation_id") or ""),
                    "deployment_saga_id": str(diag.get("deployment_saga_id") or ""),
                    "deployment_trace_id": str(diag.get("deployment_trace_id") or ""),
                    "persona_id": str(diag.get("persona_id") or ""),
                    "plan_id": str(diag.get("plan_id") or ""),
                    "capital_pool_id": str(diag.get("capital_pool_id") or ""),
                    "persona_capital_binding_id": str(diag.get("persona_capital_binding_id") or ""),
                    "artifact_state": str(art.get("artifact_state") or ""),
                    "artifact_checksum": str(art.get("checksum") or diag.get("artifact_checksum") or ""),
                    "approval_decision_id": str(art.get("approval_decision_id") or ""),
                }
            )

        return (
            {
                "classification": "observed_external_replacement",
                "original_baseline_fleet": copy.deepcopy(self.baseline_fleet),
                "retired_baseline_bindings": retired_baseline_records,
                "replacement_active_bindings": replacement_active_records,
                "baseline_active_count": (self.baseline_fleet or {}).get("active_count"),
                "active_count_after_close": active_count,
                "chain_active_bindings": [],
            },
            None,
        )

    def _chain_resource_overlap(self, state: Mapping[str, Any]) -> str:
        diag = state.get("diagnostics") if isinstance(state.get("diagnostics"), Mapping) else {}
        pairs = (
            ("plan_id", diag.get("plan_id"), self.resource_ids.get("plan_id")),
            ("capital_pool_id", diag.get("capital_pool_id"), self.resource_ids.get("capital_pool_id")),
            (
                "persona_capital_binding_id",
                diag.get("persona_capital_binding_id"),
                self.resource_ids.get("capital_binding_id"),
            ),
            ("persona_id", diag.get("persona_id"), self.resource_ids.get("persona_id")),
            ("runtime_id", state.get("runtime_id"), self.resource_ids.get("runtime_id")),
        )
        for name, theirs, ours in pairs:
            if str(ours or "").strip() and str(theirs or "").strip() == str(ours).strip():
                return f"{name}={ours}"
        return ""

    def _baseline_check(
        self, pre_close_fleet: Mapping[str, Any] | None = None
    ) -> tuple[str, str, dict[str, Any]]:
        """Re-read the Runtime owner and compare with the baseline recorded before mutation."""

        if not self.baseline_fleet:
            return "baseline_not_recorded", "no pre-mutation baseline in the receipt; fleet not compared", {}
        if isinstance(pre_close_fleet, Mapping) and pre_close_fleet.get("unreadable"):
            return "unreadable", str(pre_close_fleet["unreadable"]), {}
        status, payload = self.owner.request("runtime", "GET", FLEET_PATH)
        now = _fleet_snapshot(payload) if status == 200 else None
        if now is None:
            return "unreadable", f"runtime fleet desired-state read returned {status}", {}
        fleet_items = {
            str(item["binding_id"]): item
            for item in (payload.get("bindings") or [])
            if isinstance(item, Mapping) and item.get("binding_id")
        }
        chain_active = sorted(
            {
                bid
                for bid in now["binding_ids"]
                if self._is_this_chain_record(bid, fleet_items.get(bid, {}))
            }
        )
        if chain_active:
            return "chain_binding_still_active", f"chain binding still desired: {chain_active}", {}
        # A shared dev fleet may grow or shrink outside the chain; a differing count is not a mismatch by itself.
        # Each difference is proven external below. The snapshot must still be self-consistent.
        if now["active_count"] != len(now["binding_ids"]):
            return (
                "mismatch",
                f"runtime fleet snapshot inconsistent: active_count {now['active_count']} != "
                f"{len(now['binding_ids'])} binding ids",
                {},
            )

        post_close_bindings = {
            bid: self._read_nonchain_binding_state(bid, fleet_items.get(bid, {}))
            for bid in now["binding_ids"]
        }
        chain_owned_after = sorted(
            bid for bid, state in post_close_bindings.items() if self._is_this_chain_record(bid, state)
        )
        if chain_owned_after:
            return "chain_binding_still_active", f"chain binding still desired: {chain_owned_after}", {}

        pre_ids = list((pre_close_fleet or {}).get("nonchain_binding_ids") or [])
        pre_bindings = (pre_close_fleet or {}).get("bindings") or {}
        if pre_close_fleet is not None and pre_ids != now["binding_ids"]:
            return (
                "mismatch",
                f"non-chain active bindings changed during E_close: before={pre_ids}, after={now['binding_ids']}",
                {},
            )

        baseline_ids = list(self.baseline_fleet.get("binding_ids") or [])
        is_replaced = now["binding_ids"] != baseline_ids
        # Replaces the residue detection the count comparison gave: an added binding must not reuse chain resources.
        for bid in sorted(set(now["binding_ids"]) - set(baseline_ids)):
            residue = self._chain_resource_overlap(post_close_bindings[bid])
            if residue:
                return (
                    "mismatch",
                    f"added binding {bid} shares chain resource ({residue}); possible chain residue",
                    {},
                )
        for bid in now["binding_ids"]:
            post_state = post_close_bindings[bid]
            if pre_close_fleet is not None and (
                self._comparable_nonchain_state(pre_bindings.get(bid))
                != self._comparable_nonchain_state(post_state)
            ):
                return (
                    "mismatch",
                    f"non-chain binding {bid} owner state changed during E_close: "
                    f"before={self._comparable_nonchain_state(pre_bindings.get(bid))}, "
                    f"after={self._comparable_nonchain_state(post_state)}",
                    {},
                )
            problem = self._verify_nonchain_binding_state(
                bid, post_state, require_owner_get=is_replaced
            )
            if problem:
                return "mismatch", problem, {}

        preservation = {
            "pre_close_binding_ids": pre_ids if pre_close_fleet is not None else list(now["binding_ids"]),
            "post_close_binding_ids": list(now["binding_ids"]),
            "preserved": True,
            "bindings": [
                {
                    "binding_id": bid,
                    "status": post_close_bindings[bid]["status"] or "active",
                    "artifact_id": post_close_bindings[bid]["artifact_id"],
                    "artifact_version": post_close_bindings[bid]["artifact_version"],
                    "registry_version": post_close_bindings[bid]["registry_version"],
                    "deployment_correlation_id": str(
                        (post_close_bindings[bid].get("diagnostics") or {}).get("deployment_correlation_id") or ""
                    ),
                }
                for bid in now["binding_ids"]
            ],
        }
        details: dict[str, Any] = {"nonchain_fleet_preservation": preservation}
        if not is_replaced:
            return "verified", "", details

        removed_ids = sorted(set(baseline_ids) - set(now["binding_ids"]))
        added_ids = sorted(set(now["binding_ids"]) - set(baseline_ids))
        replacement_report, replacement_error = self._verify_pre_close_replacement(
            removed_ids, added_ids, pre_close_fleet or {}, post_close_bindings, now["active_count"]
        )
        if replacement_error or replacement_report is None:
            return (
                "mismatch",
                f"fleet now {now} differs from baseline {self.baseline_fleet}: {replacement_error}",
                {},
            )
        details["observed_external_replacement"] = replacement_report
        details["baseline_external_replacement"] = replacement_report
        return "verified", "", details

    def _revoke_h1(self, h1, verified, actor, roles, retired, rejected, incomplete, failures) -> None:
        registry_id = self.resource_ids.get("registry_id")
        quoted = urllib.parse.quote(h1, safe="")
        status, record = self.owner.request("governance", "GET", APPROVAL_READ.format(id=quoted))
        record = _unwrap(record)
        if status != 200 or not record:
            rejected.append(f"H1 {h1}: owner GET returned {status}")
            return
        if "registry_id" not in verified:
            rejected.append(f"H1 {h1}: chain registry entry not verified; approval left untouched")
            return
        if _record_tenant(record) != self.tenant_id or record.get("target_id") != registry_id:
            rejected.append(f"H1 {h1}: not an approval for this chain registry entry")
            return
        if str(record.get("decision_state") or "").lower() == "revoked":
            retired.append({"kind": "H1_approval", "id": h1, "already": True})
            return
        role = next((r for r in H1_REVOKE_ROLES if r in roles), None)
        version = record.get("version")
        if not actor or role is None or not isinstance(version, int):
            incomplete.append(f"H1 {h1}: revoke needs actor, a Governance revoke role and the record version")
            return
        code, _ = self.owner.request(
            "governance", "POST", APPROVAL_REVOKE.format(id=quoted),
            {"actor_id": actor, "actor_role": role, "expected_version": version},
            idempotency_key=f"{self.chain_id}-e-close-H1",
        )
        if code not in (200, 201, 202):
            failures.append(f"H1 {h1}: revoke returned {code}")
            return
        status, after = self.owner.request("governance", "GET", APPROVAL_READ.format(id=quoted))
        if status == 200 and str(_unwrap(after).get("decision_state") or "").lower() == "revoked":
            retired.append({"kind": "H1_approval", "id": h1, "http": code})
        else:
            incomplete.append(f"H1 {h1}: revoke accepted ({code}) but not read back as revoked")


def _load_prior_receipt() -> Mapping[str, Any] | None:
    raw = os.getenv("PANTHEON_L12_HOSTED_CHAIN_PRIOR_RECEIPT", "").strip()
    if not raw:
        return None
    try:
        loaded = json.loads(Path(raw).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StimulusProofError(f"prior receipt {raw!r} is unreadable or invalid JSON") from exc
    if not isinstance(loaded, Mapping):
        raise StimulusProofError("prior receipt must be a JSON object")
    return loaded


def _load_json_sidecar(path: Path, *, label: str, allow_malformed_marker: bool) -> Mapping[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"{label} ({path}) is missing or invalid JSON: {exc}"
        if allow_malformed_marker:
            return {"_malformed_accepted_identity_error": msg}
        raise StimulusProofError(msg) from exc
    if not isinstance(loaded, Mapping):
        msg = f"{label} ({path}) must be a JSON object"
        if allow_malformed_marker:
            return {"_malformed_accepted_identity_error": msg}
        raise StimulusProofError(msg)
    return loaded


def _load_accepted_identity_from_env(*, phase: str) -> Mapping[str, Any] | None:
    raw = os.getenv(HOSTED_ACCEPTED_IDENTITY_ENV, "").strip()
    if not raw:
        return None
    return _load_json_sidecar(
        Path(raw),
        label="current accepted identity",
        allow_malformed_marker=(phase == "E_close"),
    )


def _load_prior_accepted_identity_from_env(*, phase: str) -> Mapping[str, Any] | None:
    raw_prior_id = os.getenv(HOSTED_PRIOR_ACCEPTED_IDENTITY_ENV, "").strip()
    if raw_prior_id:
        return _load_json_sidecar(
            Path(raw_prior_id),
            label="prior accepted identity",
            allow_malformed_marker=(phase == "E_close"),
        )
    raw_prior_receipt = os.getenv("PANTHEON_L12_HOSTED_CHAIN_PRIOR_RECEIPT", "").strip()
    if not raw_prior_receipt:
        return None
    receipt_path = Path(raw_prior_receipt)
    current_raw = os.getenv(HOSTED_ACCEPTED_IDENTITY_ENV, "").strip()
    current_resolved = Path(current_raw).resolve() if current_raw else None
    if receipt_path.name == "receipt.json":
        candidate = receipt_path.parent / "accepted-identity.json"
    elif receipt_path.name == "prior-receipt.json":
        candidate = receipt_path.parent / "prior-accepted-identity.json"
    else:
        return None
    if not candidate.is_file():
        return None
    if current_resolved is not None and candidate.resolve() == current_resolved:
        return None
    return _load_json_sidecar(
        candidate,
        label="prior accepted identity",
        allow_malformed_marker=(phase == "E_close"),
    )


def _load_chain_input(chain_id: str, phase: str) -> Mapping[str, Any]:
    """Shared packet (PANTHEON_L12_HOSTED_CHAIN_INPUT): chain_id, phase, decisions, predecessors."""

    raw = os.getenv("PANTHEON_L12_HOSTED_CHAIN_INPUT", "").strip()
    if not raw:
        return {}
    packet = json.loads(Path(raw).read_text(encoding="utf-8"))
    if not isinstance(packet, Mapping):
        raise StimulusProofError("hosted chain input must be a JSON object")
    for key, expected in (("chain_id", chain_id), ("phase", phase)):
        if packet.get(key) not in (None, expected):
            raise StimulusProofError(f"hosted chain input {key} does not match the requested {expected!r}")
    return packet


def run_hosted_phase_from_env() -> Evidence:
    chain_id = _required_env("PANTHEON_L12_CROSS_LOOP_RUN_ID")
    phase = _required_env("PANTHEON_L12_HOSTED_CHAIN_PHASE")
    packet = _load_chain_input(chain_id, phase)
    refs = os.getenv("PANTHEON_L12_HOSTED_CHAIN_DECISION_REFS", "").strip()
    decisions = {**(json.loads(refs) if refs else {}), **dict(packet.get("decisions") or {})}
    prior_receipt = _load_prior_receipt()
    accepted_identity = _load_accepted_identity_from_env(phase=phase)
    prior_accepted_identity = _load_prior_accepted_identity_from_env(phase=phase)
    if phase != "E_close" and accepted_identity is not None:
        # Before any owner call: the served pair must carry a verified formal verdict, and a
        # resumed segment must carry the very same formal admission.
        current_formal = parse_formal_acceptance(accepted_identity, label="current accepted identity")
        if prior_accepted_identity is not None:
            prior_formal = parse_formal_acceptance(prior_accepted_identity, label="prior accepted identity")
            if _formal_identity_key(prior_formal) != _formal_identity_key(current_formal):
                raise StimulusProofError(
                    "prior segment formal acceptance does not match the current formal acceptance"
                )
    require_identity = bool(
        prior_receipt is not None
        or accepted_identity is not None
        or prior_accepted_identity is not None
    )
    runner = HostedChainRunner(
        Settings.from_env(),
        chain_id=chain_id,
        phase=phase,
        tenant_id=_required_env("PANTHEON_L12_TENANT_ID"),
        owner=UrllibOwnerClient.from_env(),
        prior_receipt=prior_receipt,
        decision_refs=decisions,
        predecessors=packet.get("predecessors") or None,
        operator_test_stimuli=packet.get("operator_test_stimuli") or None,
        accepted_identity=accepted_identity,
        prior_accepted_identity=prior_accepted_identity,
        require_accepted_identity=require_identity,
    )
    return runner.run()


def test_stimulus_gate_maps_all_twelve_canonical_loops() -> None:
    assert len(CANONICAL_LOOP_IDS) == 12
    assert len(set(CANONICAL_LOOP_IDS)) == 12
    assert {domain for _, domain, _ in LOOP_CASES} == {"research", "human", "runtime"}


def test_stimulus_gate_normalizes_fresh_owner_receipts() -> None:
    research = _normalize_case(
        loop_id="source_ingestion",
        domain="research",
        source_case={
            "authority_readback": {"source_id": "source-fresh-1"},
            "next_consumer": {"receipt_id": "distill-fresh-1"},
            "owner": {"compose_service": "source-ingest"},
            "terminal_output": {"id": "source-fresh-1"},
            "trigger": {"ingest_run_id": "ingest-fresh-1"},
        },
    )
    runtime = _normalize_case(
        loop_id="capital_pool_execution",
        domain="runtime",
        source_case={
            "authority_readback": {"event_id": "event-fresh-1"},
            "next_consumer_readback": {"queue_depth": 0},
            "owner_worker_identity": {"service": "paper-fleet-reconciler"},
            "terminal_output_id": "paper-fill-fresh-1",
            "trigger_id": "binding-fresh-1",
        },
    )
    assert research["trigger"]["ingest_run_id"] == "ingest-fresh-1"
    assert research["terminal_output"]["id"] == "source-fresh-1"
    assert runtime["trigger"] == "binding-fresh-1"
    assert runtime["owner_observation"]["service"] == "paper-fleet-reconciler"


def test_stimulus_gate_binds_its_expected_sha_to_child_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected_sha = "a" * 40
    gate = StimulusDrivenClosureGate(
        Settings(
            expected_sha=expected_sha,
            evidence_output=tmp_path / "parent-report.json",
            timeout_seconds=60,
        )
    )
    captured_environment: dict[str, str] = {}

    def fake_run(*_args: Any, **kwargs: Any) -> SimpleNamespace:
        environment = kwargs["env"]
        captured_environment.update(environment)
        Path(environment["PANTHEON_L12_REPORT_PATH"]).write_text(
            json.dumps({"git_sha": expected_sha, "status": "passed"}),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    gate._run_domain_suite("runtime", tmp_path / "runtime-report.json")

    assert captured_environment["PANTHEON_L12_EXPECTED_SHA"] == expected_sha
    assert captured_environment["PANTHEON_L12_DEPLOYED_E2E"] == "1"


def test_prebuilt_verifier_is_explicitly_not_the_closure_gate() -> None:
    source = (REPO_ROOT / LEGACY_VERIFIER).read_text(encoding="utf-8")
    assert "prebuilt_identity_verifier_not_closure_gate" in source
    assert "PANTHEON_L12_PREBUILT_IDENTITY_VERIFIER" in source
    assert "PANTHEON_L12_STIMULUS_CROSS_LOOP_E2E" not in source


@pytest.mark.skipif(
    os.getenv("PANTHEON_L12_STIMULUS_CROSS_LOOP_E2E", "").strip().lower()
    not in {"1", "true", "yes"}
    or os.getenv(HOSTED_FLAG, "").strip().lower() in {"1", "true", "yes"},
    reason="set PANTHEON_L12_STIMULUS_CROSS_LOOP_E2E=1 (without hosted mode) for the full isolated closure gate",
)
def test_stimulus_driven_cross_loop_management_closure() -> None:
    evidence = StimulusDrivenClosureGate(Settings.from_env()).run()
    assert evidence.status == "passed"
    assert len(evidence.loops) == 12
    assert evidence.management["canonical_loop_count"] == 12


@pytest.mark.skipif(
    os.getenv(HOSTED_FLAG, "").strip().lower() not in {"1", "true", "yes"}
    or os.getenv("PANTHEON_L12_STIMULUS_CROSS_LOOP_E2E", "").strip().lower()
    not in {"1", "true", "yes"},
    reason="set PANTHEON_L12_HOSTED_CHAIN=1 with the stimulus gate for a hosted phase",
)
def test_hosted_chain_phase() -> None:
    # paused is normal incomplete progress, not a failure and never all12 success
    evidence = run_hosted_phase_from_env()
    assert evidence.status in {"passed", "paused"}


# --------------------------------------------------------------------------
# Focused regressions: exact FE/BFF pair and canonical 12-loop set
# (DEV-HOSTED-ALL12-RECEIPT-PAIR-20261204)
# --------------------------------------------------------------------------

_PAIR_CURRENT_BE = "1ef7e957ac5489737a103ef44dc6312b6d23bec4"
_PAIR_CURRENT_FE = "8f1ad63466512afbe73f6aa7e398a76e11a9e3e0"
_PAIR_OLD_BE = "8090f759484aee1559fc1ffd09168edc09dbe10d"
_PAIR_OLD_FE = "c3e036c5a1b462a501679b81a518a51c3c15dd82"
_PAIR_CHAIN_ID = "hosted-all12-pair-20261204"
_PAIR_TENANT_ID = "tenant-dev"


def _synthetic_formal_record(run_id: str = "47248920073", attempt: int = 1, artifact_id: int = 15863555768) -> dict[str, Any]:
    return {
        "repository": "ajoe734/pantheon",
        "workflow": FORMAL_VERDICT_WORKFLOW,
        "run_id": run_id,
        "run_attempt": attempt,
        "artifact_id": artifact_id,
        "artifact_name": f"{FORMAL_VERDICT_ARTIFACT_PREFIX}{run_id}-{attempt}",
        "acceptance": FORMAL_VERDICT_PASSED,
        "schema_version": FORMAL_VERDICT_SCHEMA,
    }


def _synthetic_accepted_identity(
    backend_sha: str = _PAIR_CURRENT_BE,
    frontend_sha: str = _PAIR_CURRENT_FE,
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "accepted_backend_sha": backend_sha,
        "accepted_frontend_sha": frontend_sha,
        "bff_reported_source_commit_sha": backend_sha,
        "deployment_state": "accepted",
        "workflow_run_id": "47248920073",
        "workflow_source_sha": backend_sha,
        "formal_acceptance": _synthetic_formal_record(),
        **overrides,
    }


def _synthetic_canonical_loops(loop_ids: tuple[str, ...] | list[str] = CANONICAL_LOOP_IDS) -> list[dict[str, Any]]:
    return [
        {
            "authority_readback": {"id": f"auth-{idx}"},
            "domain": _CANONICAL_LOOP_DOMAINS.get(lid, "runtime"),
            "loop_id": lid,
            "next_receipt": {"id": f"next-{idx}"},
            "owner_observation": {"service": "owner"},
            "terminal_output": {"id": f"term-{idx}"},
            "trigger": {"id": f"trg-{idx}"},
        }
        for idx, lid in enumerate(loop_ids)
    ]


class _SyntheticCloseOwner:
    actor_id = "operator-close-1"
    roles = ("persona.admin", "capital.admin", "risk_owner")

    def __init__(self, *, fleet_active: bool = True) -> None:
        self.fleet_active = fleet_active
        self.records: dict[tuple[str, str], dict[str, Any]] = {
            ("capital", "/api/bindings/cb-1"): {
                "binding": {"tenant_id": _PAIR_TENANT_ID, "metadata": {"chain_id": _PAIR_CHAIN_ID}, "status": "active"}
            },
            ("capital", "/api/capital-pools/cp-1"): {
                "pool": {"tenant_id": _PAIR_TENANT_ID, "metadata": {"chain_id": _PAIR_CHAIN_ID}, "status": "active"}
            },
            ("runtime", "/api/runtime-bindings/rb-1"): {
                "binding": {"tenant_id": _PAIR_TENANT_ID, "metadata": {"chain_id": _PAIR_CHAIN_ID}, "status": "active"}
            },
        }
        self.writes: list[tuple[str, str, str]] = []

    def request(
        self,
        service: str,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, Any]:
        if method == "GET":
            if service == "runtime" and path == FLEET_PATH:
                if not self.fleet_active:
                    return 503, {}
                return 200, {"active_count": 1, "bindings": [{"binding_id": "rb-baseline-1"}]}
            if service == "runtime" and path == "/api/runtime-bindings/rb-baseline-1":
                return 404, {}
            rec = self.records.get((service, path))
            return (200, copy.deepcopy(rec)) if rec is not None else (404, {})
        self.writes.append((service, method, path))
        base = path.rsplit("/", 1)[0]
        rec = self.records.get((service, base))
        if rec is not None:
            inner = next((v for v in rec.values() if isinstance(v, dict)), rec)
            if body and "status" in body:
                inner["status"] = body["status"]
            elif path.endswith("/retire"):
                inner["status"] = "retired"
        return 200, {}


def _synthetic_prior_receipt(
    *,
    backend_sha: str = _PAIR_CURRENT_BE,
    frontend_sha: str | None = _PAIR_CURRENT_FE,
    completed_phases: tuple[str, ...] = HOSTED_PHASES[:4],
    loops: list[dict[str, Any]] | None = None,
    include_embedded_identity: bool = True,
    include_baseline: bool = True,
    l10_trigger: str | None = "natural",
    phase_identity_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    phases: dict[str, dict[str, Any]] = {}
    for p in completed_phases:
        entry: dict[str, Any] = {"phase": p, "phase_status": "completed"}
        if include_embedded_identity and frontend_sha is not None:
            entry["accepted_identity"] = {
                "accepted_backend_sha": backend_sha,
                "accepted_frontend_sha": frontend_sha,
            }
        phases[p] = entry
    if phase_identity_override:
        for pname, pid in phase_identity_override.items():
            phases.setdefault(pname, {"phase": pname, "phase_status": "completed"})["accepted_identity"] = pid
    hosted: dict[str, Any] = {
        "chain_id": _PAIR_CHAIN_ID,
        "decisions": {},
        "l10_trigger": l10_trigger,
        "loops": _synthetic_canonical_loops() if loops is None else loops,
        "phase": completed_phases[-1] if completed_phases else "A_research",
        "phase_status": "completed",
        "phases": phases,
        "resource_ids": {
            "capital_binding_id": "cb-1",
            "capital_pool_id": "cp-1",
            "runtime_binding_id": "rb-1",
        },
        "schema_version": HOSTED_RECEIPT_SCHEMA,
        "tenant_id": _PAIR_TENANT_ID,
    }
    if include_baseline:
        hosted["baseline_fleet"] = {
            "active_count": 1,
            "binding_ids": ["rb-baseline-1"],
            "recorded_at": "2026-12-04T01:00:00Z",
        }
    if include_embedded_identity and frontend_sha is not None:
        hosted["accepted_identity"] = {
            "accepted_backend_sha": backend_sha,
            "accepted_frontend_sha": frontend_sha,
        }
    return {
        "expected_sha": backend_sha,
        "hosted": hosted,
        "run_id": _PAIR_CHAIN_ID,
        "status": "passed",
    }


def test_hosted_pair_predecessor_load_and_order_reject_cross_pair_missing_and_malformed(
    tmp_path: Path,
) -> None:
    settings = Settings(
        expected_sha=_PAIR_CURRENT_BE,
        evidence_output=tmp_path / "out.json",
        timeout_seconds=60,
    )
    current_id = _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE)
    owner = _SyntheticCloseOwner()

    # Exact same-pair predecessor passes load and phase-order classification.
    same_prior = _synthetic_prior_receipt(
        backend_sha=_PAIR_CURRENT_BE,
        frontend_sha=_PAIR_CURRENT_FE,
        completed_phases=("A_research",),
        loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
    )
    runner = HostedChainRunner(
        settings,
        chain_id=_PAIR_CHAIN_ID,
        phase="B_learning",
        tenant_id=_PAIR_TENANT_ID,
        owner=owner,
        prior_receipt=same_prior,
        accepted_identity=current_id,
        prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE),
        require_accepted_identity=True,
    )
    runner._check_order()
    assert runner.pair_identity_verified is True
    assert runner.accepted_identity == {
        "accepted_backend_sha": _PAIR_CURRENT_BE,
        "accepted_frontend_sha": _PAIR_CURRENT_FE,
    }

    # Missing per-phase provenance (even with matching current top-level identity and sidecar)
    # must NOT be restamped or admitted for progression.
    legacy_same_prior = _synthetic_prior_receipt(
        backend_sha=_PAIR_CURRENT_BE,
        frontend_sha=None,
        completed_phases=("A_research",),
        loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
        include_embedded_identity=False,
    )
    with pytest.raises(StimulusProofError, match="prior phase A_research lacks accepted_identity"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=legacy_same_prior,
            accepted_identity=current_id,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE),
            require_accepted_identity=True,
        )

    missing_all_phase_ids = _synthetic_prior_receipt(
        backend_sha=_PAIR_CURRENT_BE,
        frontend_sha=_PAIR_CURRENT_FE,
        completed_phases=("A_research", "B_learning", "C_promote"),
        loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:9]),
    )
    for rec in missing_all_phase_ids["hosted"]["phases"].values():
        rec.pop("accepted_identity", None)
    with pytest.raises(StimulusProofError, match="prior phase A_research lacks accepted_identity"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="D_observe",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=missing_all_phase_ids,
            accepted_identity=current_id,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE),
            require_accepted_identity=True,
        )

    only_c_identified = copy.deepcopy(missing_all_phase_ids)
    only_c_identified["hosted"]["phases"]["C_promote"]["accepted_identity"] = {
        "accepted_backend_sha": _PAIR_CURRENT_BE,
        "accepted_frontend_sha": _PAIR_CURRENT_FE,
    }
    with pytest.raises(StimulusProofError, match="prior phase A_research lacks accepted_identity"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="D_observe",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=only_c_identified,
            accepted_identity=current_id,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE),
            require_accepted_identity=True,
        )

    # Old backend with the same chain (both with and without sidecar) is rejected before progression.
    old_be_prior = _synthetic_prior_receipt(
        backend_sha=_PAIR_OLD_BE,
        frontend_sha=_PAIR_CURRENT_FE,
        completed_phases=("A_research",),
        loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
    )
    with pytest.raises(StimulusProofError, match="backend SHA"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=old_be_prior,
            accepted_identity=current_id,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_OLD_BE, _PAIR_CURRENT_FE),
            require_accepted_identity=True,
        )
    with pytest.raises(StimulusProofError, match="backend SHA"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=_synthetic_prior_receipt(
                backend_sha=_PAIR_OLD_BE,
                frontend_sha=None,
                completed_phases=("A_research",),
                loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
                include_embedded_identity=False,
            ),
        )

    # Old frontend with the same backend and same chain is rejected before progression.
    old_fe_prior = _synthetic_prior_receipt(
        backend_sha=_PAIR_CURRENT_BE,
        frontend_sha=_PAIR_OLD_FE,
        completed_phases=("A_research",),
        loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
    )
    with pytest.raises(StimulusProofError, match="frontend SHA"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=old_fe_prior,
            accepted_identity=current_id,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_OLD_FE),
            require_accepted_identity=True,
        )

    # Missing prior identity (neither sidecar nor embedded) is rejected.
    with pytest.raises(StimulusProofError, match="lacks accepted FE/BFF identity"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=legacy_same_prior,
            accepted_identity=current_id,
            prior_accepted_identity=None,
            require_accepted_identity=True,
        )

    # Missing current identity is rejected.
    with pytest.raises(StimulusProofError, match="current accepted FE/BFF identity is missing"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=same_prior,
            accepted_identity=None,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE),
            require_accepted_identity=True,
        )

    # Malformed prior identities (including unhashable list/dict values) are rejected cleanly.
    for bad_sidecar in (
        {},
        ["not-a-dict"],
        {"accepted_backend_sha": "short", "accepted_frontend_sha": _PAIR_CURRENT_FE},
        {"accepted_backend_sha": _PAIR_CURRENT_BE, "accepted_frontend_sha": "Z" * 40},
        _synthetic_accepted_identity(
            _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, bff_reported_source_commit_sha=_PAIR_OLD_BE
        ),
        _synthetic_accepted_identity(
            _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, bff_reported_source_commit_sha=[_PAIR_CURRENT_BE]
        ),
        _synthetic_accepted_identity(
            _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, deployment_state="deployed_not_accepted"
        ),
        _synthetic_accepted_identity(
            _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, deployment_state=["accepted"]
        ),
        _synthetic_accepted_identity(
            _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, deployment_state={"state": "accepted"}
        ),
    ):
        with pytest.raises(StimulusProofError):
            HostedChainRunner(
                settings,
                chain_id=_PAIR_CHAIN_ID,
                phase="B_learning",
                tenant_id=_PAIR_TENANT_ID,
                owner=owner,
                prior_receipt=same_prior,
                accepted_identity=current_id,
                prior_accepted_identity=bad_sidecar,
                require_accepted_identity=True,
            )

    # Prior receipt carrying unresolved loop_set_errors or pair_identity_verified=False is rejected.
    tainted_loops_prior = copy.deepcopy(same_prior)
    tainted_loops_prior["hosted"]["loop_set_errors"] = [
        "prior receipt hosted.loops contains duplicate receipt for loop_id 'source_ingestion'"
    ]
    with pytest.raises(StimulusProofError, match="duplicate receipt"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=tainted_loops_prior,
            accepted_identity=current_id,
            prior_accepted_identity=current_id,
            require_accepted_identity=True,
        )

    tainted_pair_prior = copy.deepcopy(same_prior)
    tainted_pair_prior["hosted"]["pair_identity_verified"] = False
    tainted_pair_prior["hosted"]["pair_identity_mismatch"] = "prior pair mismatch"
    with pytest.raises(StimulusProofError, match="prior pair mismatch"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="B_learning",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=tainted_pair_prior,
            accepted_identity=current_id,
            prior_accepted_identity=current_id,
            require_accepted_identity=True,
        )

    # Mixed per-phase identity in prior receipt is rejected even when top-level identity matches.
    mixed_phase_prior = _synthetic_prior_receipt(
        backend_sha=_PAIR_CURRENT_BE,
        frontend_sha=_PAIR_CURRENT_FE,
        completed_phases=("A_research", "B_learning"),
        loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:7]),
        phase_identity_override={
            "A_research": {"accepted_backend_sha": _PAIR_CURRENT_BE, "accepted_frontend_sha": _PAIR_OLD_FE}
        },
    )
    with pytest.raises(StimulusProofError, match="prior phase A_research"):
        HostedChainRunner(
            settings,
            chain_id=_PAIR_CHAIN_ID,
            phase="C_promote",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=mixed_phase_prior,
            accepted_identity=current_id,
            prior_accepted_identity=_synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE),
            require_accepted_identity=True,
        )


def test_hosted_same_pair_pause_resumption_and_env_sidecar_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    current_id = _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE)
    a_keys = [case[2] for case in LOOP_CASES[:4]]
    pause_report = {
        "git_sha": _PAIR_CURRENT_BE,
        "status": "paused",
        "chain_id": _PAIR_CHAIN_ID,
        "phase": "A_research",
        "phase_status": "paused",
        "blocked_before": "alpha_admission",
        "resource_ids": {"source_id": f"hosted-all12-{_PAIR_CHAIN_ID}-src"},
        "cases": [
            {
                "loop_id": k,
                "trigger": {"id": f"t-{k}"},
                "terminal_output": {"id": f"o-{k}"},
                "authority_readback": {"id": k},
                "next_consumer": {"id": f"n-{k}"},
                "owner": {"svc": "research"},
            }
            for k in a_keys[:2]
        ],
    }
    complete_report = {
        **pause_report,
        "status": "passed",
        "phase_status": "completed",
        "blocked_before": None,
        "cases": [
            {
                "loop_id": k,
                "trigger": {"id": f"t-{k}"},
                "terminal_output": {"id": f"o-{k}"},
                "authority_readback": {"id": k},
                "next_consumer": {"id": f"n-{k}"},
                "owner": {"svc": "research"},
            }
            for k in a_keys
        ],
    }
    reports = [pause_report, complete_report]

    def fake_run(*_args: Any, **kwargs: Any) -> SimpleNamespace:
        env = kwargs["env"]
        Path(env["PANTHEON_L12_REPORT_PATH"]).write_text(json.dumps(reports.pop(0)), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    owner = _SyntheticCloseOwner()
    first_out = tmp_path / "a-paused.json"
    resumed_out = tmp_path / "a-resumed.json"

    ev1 = HostedChainRunner(
        Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=first_out, timeout_seconds=60),
        chain_id=_PAIR_CHAIN_ID,
        phase="A_research",
        tenant_id=_PAIR_TENANT_ID,
        owner=owner,
        accepted_identity=current_id,
        require_accepted_identity=True,
    ).run()
    assert ev1.status == "paused"
    paused_receipt = json.loads(first_out.read_text(encoding="utf-8"))
    assert paused_receipt["hosted"]["accepted_identity"] == {
        "accepted_backend_sha": _PAIR_CURRENT_BE,
        "accepted_frontend_sha": _PAIR_CURRENT_FE,
    }
    assert paused_receipt["hosted"]["all12_passed"] is False

    ev2 = HostedChainRunner(
        Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=resumed_out, timeout_seconds=60),
        chain_id=_PAIR_CHAIN_ID,
        phase="A_research",
        tenant_id=_PAIR_TENANT_ID,
        owner=owner,
        prior_receipt=paused_receipt,
        accepted_identity=current_id,
        prior_accepted_identity=current_id,
        require_accepted_identity=True,
    ).run()
    assert ev2.status == "passed"
    resumed_receipt = json.loads(resumed_out.read_text(encoding="utf-8"))
    assert resumed_receipt["hosted"]["phases"]["A_research"]["phase_status"] == "completed"
    assert resumed_receipt["hosted"]["phases"]["A_research"]["accepted_identity"] == {
        "accepted_backend_sha": _PAIR_CURRENT_BE,
        "accepted_frontend_sha": _PAIR_CURRENT_FE,
    }
    assert [item["loop_id"] for item in resumed_receipt["hosted"]["loops"]] == list(CANONICAL_LOOP_IDS[:4])

    # Shared scratch dir: prior-receipt.json without prior-accepted-identity.json must NEVER alias
    # the current run's accepted-identity.json sitting in the same directory.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "accepted-identity.json").write_text(json.dumps(current_id), encoding="utf-8")
    (scratch / "prior-receipt.json").write_text(
        json.dumps(
            _synthetic_prior_receipt(
                backend_sha=_PAIR_CURRENT_BE,
                frontend_sha=None,
                completed_phases=("A_research",),
                loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
                include_embedded_identity=False,
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(HOSTED_ACCEPTED_IDENTITY_ENV, str(scratch / "accepted-identity.json"))
    monkeypatch.setenv("PANTHEON_L12_HOSTED_CHAIN_PRIOR_RECEIPT", str(scratch / "prior-receipt.json"))
    monkeypatch.delenv(HOSTED_PRIOR_ACCEPTED_IDENTITY_ENV, raising=False)
    assert _load_prior_accepted_identity_from_env(phase="B_learning") is None


def test_e_close_classification_requires_exact_canonical_12_and_exact_pair(tmp_path: Path) -> None:
    current_id = _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE)

    def run_close(
        name: str,
        prior: Mapping[str, Any],
        *,
        prior_sidecar: Any = None,
        fleet_active: bool = True,
        current_identity: Any = current_id,
    ) -> tuple[_SyntheticCloseOwner, dict[str, Any]]:
        out = tmp_path / f"{name}.json"
        owner = _SyntheticCloseOwner(fleet_active=fleet_active)
        HostedChainRunner(
            Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=out, timeout_seconds=60),
            chain_id=_PAIR_CHAIN_ID,
            phase="E_close",
            tenant_id=_PAIR_TENANT_ID,
            owner=owner,
            prior_receipt=prior,
            accepted_identity=current_identity,
            prior_accepted_identity=prior_sidecar,
            require_accepted_identity=True,
        ).run()
        return owner, json.loads(out.read_text(encoding="utf-8"))["hosted"]

    # 1. Exact positive control (natural): passes all12_passed and all12_natural.
    _, natural_hosted = run_close(
        "positive_natural",
        _synthetic_prior_receipt(l10_trigger="natural"),
        prior_sidecar=current_id,
    )
    assert natural_hosted["phase_status"] == "completed"
    assert natural_hosted["pair_identity_verified"] is True
    assert natural_hosted["all12_passed"] is True
    assert natural_hosted["all12_natural"] is True
    assert [item["loop_id"] for item in natural_hosted["loops"]] == list(CANONICAL_LOOP_IDS)

    # 2. Labelled operator-stimulated pass stays non-natural.
    _, stim_hosted = run_close(
        "positive_operator_stimulus",
        _synthetic_prior_receipt(l10_trigger="operator_test_stimulus"),
        prior_sidecar=current_id,
    )
    assert stim_hosted["all12_passed"] is True
    assert stim_hosted["all12_natural"] is False
    assert stim_hosted["l10_trigger"] == "operator_test_stimulus"

    # 3. 11 canonical loops + 1 unknown/noncanonical substitution cannot pass.
    noncanonical_loops = _synthetic_canonical_loops(list(CANONICAL_LOOP_IDS[:11]) + ["noncanonical_loop_x"])
    _, noncanon_hosted = run_close(
        "eleven_plus_unknown",
        _synthetic_prior_receipt(loops=noncanonical_loops),
        prior_sidecar=current_id,
    )
    assert noncanon_hosted["all12_passed"] is False
    assert noncanon_hosted["all12_natural"] is False
    assert len(noncanon_hosted["loops"]) == 11
    assert any("noncanonical" in err for err in noncanon_hosted.get("loop_set_errors", []))

    # Direct mutation of runner.loops with 11 canonical + 1 noncanonical also fails _receipt().
    direct_runner = HostedChainRunner(
        Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=tmp_path / "direct.json", timeout_seconds=60),
        chain_id=_PAIR_CHAIN_ID,
        phase="E_close",
        tenant_id=_PAIR_TENANT_ID,
        owner=_SyntheticCloseOwner(),
        prior_receipt=_synthetic_prior_receipt(),
        accepted_identity=current_id,
        prior_accepted_identity=current_id,
        require_accepted_identity=True,
    )
    direct_runner.run()
    direct_runner.loops.pop(CANONICAL_LOOP_IDS[-1])
    direct_runner.loops["unknown_loop_99"] = {"loop_id": "unknown_loop_99"}
    direct_rec = direct_runner._receipt()
    assert direct_rec["all12_passed"] is False and direct_rec["all12_natural"] is False

    # 4. Duplicate receipt (both 11 canonical + 1 duplicate = 12 entries AND 12 canonical + 1 duplicate = 13 entries) cannot pass.
    dup12_loops = _synthetic_canonical_loops(list(CANONICAL_LOOP_IDS[:11]) + [CANONICAL_LOOP_IDS[0]])
    _, dup12_hosted = run_close(
        "dup_12_entries",
        _synthetic_prior_receipt(loops=dup12_loops),
        prior_sidecar=current_id,
    )
    assert dup12_hosted["all12_passed"] is False
    assert dup12_hosted["all12_natural"] is False
    assert any("duplicate receipt" in err for err in dup12_hosted.get("loop_set_errors", []))

    dup13_loops = _synthetic_canonical_loops(list(CANONICAL_LOOP_IDS) + [CANONICAL_LOOP_IDS[0]])
    _, dup13_hosted = run_close(
        "dup_13_entries",
        _synthetic_prior_receipt(loops=dup13_loops),
        prior_sidecar=current_id,
    )
    assert dup13_hosted["all12_passed"] is False
    assert dup13_hosted["all12_natural"] is False
    assert any("duplicate receipt" in err for err in dup13_hosted.get("loop_set_errors", []))

    # Feeding the actual normalized emitted receipt from dup_13_entries into a second E_close
    # MUST preserve loop_set_errors and keep denying all12_passed/all12_natural.
    dup13_emitted_receipt = json.loads((tmp_path / "dup_13_entries.json").read_text(encoding="utf-8"))
    _, dup13_retry_hosted = run_close(
        "dup_13_entries_retry",
        dup13_emitted_receipt,
        prior_sidecar=current_id,
    )
    assert dup13_retry_hosted["phase_status"] == "completed"
    assert dup13_retry_hosted["all12_passed"] is False
    assert dup13_retry_hosted["all12_natural"] is False
    assert any("duplicate receipt" in err for err in dup13_retry_hosted.get("loop_set_errors", []))

    # Same replay guard for 12 canonical + 1 unknown = 13 entries.
    extra_unknown_13 = _synthetic_canonical_loops(list(CANONICAL_LOOP_IDS) + ["unknown_loop_extra"])
    _, unk13_hosted = run_close(
        "unknown_13_entries",
        _synthetic_prior_receipt(loops=extra_unknown_13),
        prior_sidecar=current_id,
    )
    assert unk13_hosted["all12_passed"] is False
    assert any("noncanonical" in err for err in unk13_hosted.get("loop_set_errors", []))
    unk13_emitted = json.loads((tmp_path / "unknown_13_entries.json").read_text(encoding="utf-8"))
    _, unk13_retry_hosted = run_close(
        "unknown_13_entries_retry",
        unk13_emitted,
        prior_sidecar=current_id,
    )
    assert unk13_retry_hosted["all12_passed"] is False
    assert unk13_retry_hosted["all12_natural"] is False
    assert any("noncanonical" in err for err in unk13_retry_hosted.get("loop_set_errors", []))

    # Legitimate retry of a valid same-pair 12-loop E_close (after transient fleet pause) still passes.
    _, paused_close = run_close(
        "valid_close_paused",
        _synthetic_prior_receipt(l10_trigger="natural"),
        prior_sidecar=current_id,
        fleet_active=False,
    )
    assert paused_close["phase_status"] == "paused"
    assert paused_close["all12_passed"] is False
    assert "loop_set_errors" not in paused_close
    paused_close_receipt = json.loads((tmp_path / "valid_close_paused.json").read_text(encoding="utf-8"))
    _, resumed_close = run_close(
        "valid_close_resumed",
        paused_close_receipt,
        prior_sidecar=current_id,
        fleet_active=True,
    )
    assert resumed_close["phase_status"] == "completed"
    assert resumed_close["all12_passed"] is True
    assert resumed_close["all12_natural"] is True

    # 5. Missing E_close verified baseline cannot pass.
    _, no_base_hosted = run_close(
        "missing_baseline",
        _synthetic_prior_receipt(include_baseline=False),
        prior_sidecar=current_id,
    )
    assert no_base_hosted["phases"]["E_close"]["baseline_fleet_check"] == "baseline_not_recorded"
    assert no_base_hosted["all12_passed"] is False
    assert no_base_hosted["all12_natural"] is False

    # 6. Mismatched pairs, missing historical phase provenance, and malformed identities
    # (including array/dict deployment_state) still allow safe owner-verified cleanup on E_close
    # without raising TypeError, and NEVER claim all12_passed or all12_natural.
    missing_all_phase_ids = _synthetic_prior_receipt()
    for rec in missing_all_phase_ids["hosted"]["phases"].values():
        rec.pop("accepted_identity", None)
    only_d_phase_id = _synthetic_prior_receipt()
    for pname, rec in only_d_phase_id["hosted"]["phases"].items():
        if pname != "D_observe":
            rec.pop("accepted_identity", None)
    explicit_old_a = _synthetic_prior_receipt(
        phase_identity_override={
            "A_research": {"accepted_backend_sha": _PAIR_CURRENT_BE, "accepted_frontend_sha": _PAIR_OLD_FE}
        }
    )

    mismatch_cases = (
        (
            "old_pair_both",
            _synthetic_prior_receipt(backend_sha=_PAIR_OLD_BE, frontend_sha=_PAIR_OLD_FE),
            _synthetic_accepted_identity(_PAIR_OLD_BE, _PAIR_OLD_FE),
        ),
        (
            "old_frontend_same_backend",
            _synthetic_prior_receipt(backend_sha=_PAIR_CURRENT_BE, frontend_sha=_PAIR_OLD_FE),
            _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_OLD_FE),
        ),
        (
            "missing_prior_identity",
            _synthetic_prior_receipt(
                backend_sha=_PAIR_CURRENT_BE, frontend_sha=None, include_embedded_identity=False
            ),
            None,
        ),
        (
            "missing_all_phase_identities",
            missing_all_phase_ids,
            current_id,
        ),
        (
            "only_d_phase_identity",
            only_d_phase_id,
            current_id,
        ),
        (
            "explicit_old_a_phase_identity",
            explicit_old_a,
            current_id,
        ),
        (
            "malformed_prior_identity_sha",
            _synthetic_prior_receipt(),
            {"accepted_backend_sha": "not-a-sha", "accepted_frontend_sha": _PAIR_CURRENT_FE},
        ),
        (
            "malformed_prior_identity_list_deployment_state",
            _synthetic_prior_receipt(),
            _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE, deployment_state=["accepted"]),
        ),
        (
            "malformed_prior_identity_dict_deployment_state",
            _synthetic_prior_receipt(),
            _synthetic_accepted_identity(
                _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, deployment_state={"state": "accepted"}
            ),
        ),
        (
            "malformed_prior_identity_list_object",
            _synthetic_prior_receipt(),
            ["not-a-json-object"],
        ),
    )
    for case_name, prior, prior_sidecar in mismatch_cases:
        owner, hosted = run_close(case_name, prior, prior_sidecar=prior_sidecar)
        assert len(owner.writes) == 3, (
            f"{case_name}: safe cleanup of verified earlier chain resources should execute all 3 writes"
        )
        assert hosted["pair_identity_verified"] is False
        assert hosted["pair_identity_mismatch"]
        assert hosted["all12_passed"] is False
        assert hosted["all12_natural"] is False
        assert hosted["loops"] == []
        for prior_phase in ("A_research", "B_learning", "C_promote", "D_observe"):
            assert prior_phase not in hosted["phases"], f"{case_name}: must not restamp/admit {prior_phase}"

    # Malformed current accepted_identity with array deployment_state also preserves safe E_close cleanup.
    bad_curr_owner, bad_curr_hosted = run_close(
        "malformed_current_identity_list_state",
        _synthetic_prior_receipt(),
        prior_sidecar=current_id,
        current_identity=_synthetic_accepted_identity(
            _PAIR_CURRENT_BE, _PAIR_CURRENT_FE, deployment_state=["accepted"]
        ),
    )
    assert len(bad_curr_owner.writes) == 3
    assert bad_curr_hosted["pair_identity_verified"] is False
    assert bad_curr_hosted["all12_passed"] is False
    assert bad_curr_hosted["all12_natural"] is False

    # 7. Qualifying normalized loop receipt shape is required on imported loops (progression AND E_close):
    # (a) all 12 rows containing only loop_id, (b) one missing next_receipt, (c) one empty authority_readback,
    # and missing/empty domain, trigger, terminal_output, or owner_observation cannot pass all12, while
    # owner-verified E_close cleanup stays intact and emitted-receipt retry stays denied.
    id_only_loops = [{"loop_id": lid} for lid in CANONICAL_LOOP_IDS]
    missing_next_loops = _synthetic_canonical_loops()
    missing_next_loops[0].pop("next_receipt")
    empty_auth_loops = _synthetic_canonical_loops()
    empty_auth_loops[0]["authority_readback"] = {}
    empty_owner_loops = _synthetic_canonical_loops()
    empty_owner_loops[5]["owner_observation"] = {}
    blank_trigger_loops = _synthetic_canonical_loops()
    blank_trigger_loops[7]["trigger"] = "   "
    bool_terminal_loops = _synthetic_canonical_loops()
    bool_terminal_loops[8]["terminal_output"] = True
    blank_domain_loops = _synthetic_canonical_loops()
    blank_domain_loops[11]["domain"] = ""
    dup_invalid_then_valid = [{"loop_id": CANONICAL_LOOP_IDS[0]}] + _synthetic_canonical_loops()

    for shape_name, bad_loops, expected_err_substr, expected_emitted_len in (
        ("id_only_all_loops", id_only_loops, "domain must be a non-empty string", 0),
        ("single_missing_consumer_receipt", missing_next_loops, "next_receipt must be a non-empty object", 11),
        ("single_empty_authority_readback", empty_auth_loops, "authority_readback must be a non-empty object", 11),
        ("single_empty_owner_observation", empty_owner_loops, "owner_observation must be a non-empty object", 11),
        ("single_blank_trigger", blank_trigger_loops, "trigger must not be empty", 11),
        ("single_bool_terminal_output", bool_terminal_loops, "terminal_output must be a non-empty string or object", 11),
        ("single_blank_domain", blank_domain_loops, "domain must be a non-empty string", 11),
        ("dup_invalid_then_valid", dup_invalid_then_valid, "duplicate receipt", 11),
    ):
        # Progression phase fails closed before admitting invalid imported loops.
        with pytest.raises(StimulusProofError, match=expected_err_substr):
            HostedChainRunner(
                Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=tmp_path / f"prog_{shape_name}.json", timeout_seconds=60),
                chain_id=_PAIR_CHAIN_ID,
                phase="D_observe",
                tenant_id=_PAIR_TENANT_ID,
                owner=_SyntheticCloseOwner(),
                prior_receipt=_synthetic_prior_receipt(
                    completed_phases=HOSTED_PHASES[:3],
                    loops=bad_loops,
                ),
                accepted_identity=current_id,
                prior_accepted_identity=current_id,
                require_accepted_identity=True,
            )

        # E_close preserves all 3 owner-verified cleanup writes while denying all12_passed/all12_natural.
        shape_owner, shape_hosted = run_close(
            f"shape_{shape_name}",
            _synthetic_prior_receipt(loops=bad_loops, l10_trigger="natural"),
            prior_sidecar=current_id,
        )
        assert len(shape_owner.writes) == 3, f"{shape_name}: safe cleanup must still execute all 3 writes"
        assert shape_hosted["phase_status"] == "completed"
        assert shape_hosted["all12_passed"] is False
        assert shape_hosted["all12_natural"] is False
        assert len(shape_hosted["loops"]) == expected_emitted_len
        assert any(expected_err_substr in err for err in shape_hosted.get("loop_set_errors", []))

        # Replaying the emitted E_close receipt into a second E_close keeps denying all12.
        emitted_shape_receipt = json.loads((tmp_path / f"shape_{shape_name}.json").read_text(encoding="utf-8"))
        _, shape_retry_hosted = run_close(
            f"shape_{shape_name}_retry",
            emitted_shape_receipt,
            prior_sidecar=current_id,
        )
        assert shape_retry_hosted["all12_passed"] is False
        assert shape_retry_hosted["all12_natural"] is False
        assert any(expected_err_substr in err for err in shape_retry_hosted.get("loop_set_errors", []))

    # Direct mutation of runner.loops with ID-only rows when pair-verified also fails _receipt().
    shape_direct_runner = HostedChainRunner(
        Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=tmp_path / "shape_direct.json", timeout_seconds=60),
        chain_id=_PAIR_CHAIN_ID,
        phase="E_close",
        tenant_id=_PAIR_TENANT_ID,
        owner=_SyntheticCloseOwner(),
        prior_receipt=_synthetic_prior_receipt(),
        accepted_identity=current_id,
        prior_accepted_identity=current_id,
        require_accepted_identity=True,
    )
    shape_direct_runner.run()
    shape_direct_runner.loops = {lid: {"loop_id": lid} for lid in CANONICAL_LOOP_IDS}
    shape_direct_rec = shape_direct_runner._receipt()
    assert shape_direct_rec["all12_passed"] is False and shape_direct_rec["all12_natural"] is False
    assert any("next_receipt must be a non-empty object" in err for err in shape_direct_rec.get("loop_set_errors", []))


def test_workflow_hosted_prior_hint_and_segment_result_enforce_exact_pair_and_loops(
    tmp_path: Path,
) -> None:
    wf_text = (REPO_ROOT / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")

    def extract_heredoc(anchor: str) -> str:
        idx = wf_text.index(anchor)
        start = wf_text.index("<<'PY'\n", idx) + len("<<'PY'\n")
        end = wf_text.index("\n          PY\n", start)
        lines = wf_text[start:end].splitlines()
        return "\n".join(line[10:] if line.startswith("          ") else line for line in lines) + "\n"

    fetch_py = extract_heredoc("- name: Fetch prior segment receipt hint")
    run_phase_py = extract_heredoc('cat > "${WHEELS_DIR}/run_phase.py"')
    result_py = extract_heredoc('# 4. Preserve whatever the segment produced, success, pause or failure.')
    assert 'environment["PANTHEON_L12_HOSTED_CHAIN_ACCEPTED_IDENTITY"] = accepted_id' in run_phase_py
    assert 'environment["PANTHEON_L12_HOSTED_CHAIN_PRIOR_ACCEPTED_IDENTITY"] = prior_accepted_id' in run_phase_py
    assert 'cp "${EVIDENCE_DIR}/accepted-identity.json" "${WHEELS_DIR}/accepted-identity.json"' in wf_text
    assert 'cp "${EVIDENCE_DIR}/prior-accepted-identity.json" "${WHEELS_DIR}/prior-accepted-identity.json"' in wf_text

    # Single shared authority invariant: neither workflow classifier may hard-code canonical loop IDs
    # or duplicate normalized-receipt qualification; both must import this module's shared authority.
    for snippet_name, snippet in (("fetch_prior_hint", fetch_py), ("segment_result", result_py)):
        assert "from tests.integration.l12 import test_stimulus_cross_loop_deployed_e2e as authority" in snippet, snippet_name
        assert "authority.qualify_hosted_loop_receipts(" in snippet, snippet_name
        assert "authority.parse_accepted_pair(" in snippet, snippet_name
        assert "def qualifying_loop_errors(" not in snippet, snippet_name
        for loop_id in CANONICAL_LOOP_IDS:
            assert f'"{loop_id}"' not in snippet and f"'{loop_id}'" not in snippet, (snippet_name, loop_id)
    assert "authority.CANONICAL_LOOP_IDS" in result_py
    assert "authority.HOSTED_PHASES" in result_py

    curr_id = _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE)
    curr_id_path = tmp_path / "accepted-identity.json"
    curr_id_path.write_text(json.dumps(curr_id), encoding="utf-8")

    def run_fetch(
        case_dir: Path,
        *,
        phase: str,
        prior_receipt: Mapping[str, Any],
        prior_sidecar: Any = "SAME",
        python_exe: str = sys.executable,
        workspace: str | None = str(REPO_ROOT),
    ) -> subprocess.CompletedProcess[str]:
        dl = case_dir / "dl" / "art"
        dl.mkdir(parents=True)
        (dl / "receipt.json").write_text(json.dumps(prior_receipt), encoding="utf-8")
        if prior_sidecar == "SAME":
            (dl / "accepted-identity.json").write_text(json.dumps(curr_id), encoding="utf-8")
        elif prior_sidecar is not None:
            raw = prior_sidecar if isinstance(prior_sidecar, str) else json.dumps(prior_sidecar)
            (dl / "accepted-identity.json").write_text(raw, encoding="utf-8")
        env = {**os.environ, "CHAIN_ID": _PAIR_CHAIN_ID, "CHAIN_PHASE": phase}
        if workspace is None:
            env.pop("GITHUB_WORKSPACE", None)
        else:
            env["GITHUB_WORKSPACE"] = workspace
        return subprocess.run(
            [
                python_exe,
                "-c",
                fetch_py,
                str(case_dir / "dl"),
                str(case_dir / "prior-receipt.json"),
                str(curr_id_path),
                str(case_dir / "prior-accepted-identity.json"),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # Progression accepts exact same FE/BFF pair and copies prior-accepted-identity.json.
    ok_dir = tmp_path / "fetch_ok"
    res_ok = run_fetch(ok_dir, phase="B_learning", prior_receipt=_synthetic_prior_receipt())
    assert res_ok.returncode == 0, res_ok.stderr
    assert (ok_dir / "prior-receipt.json").is_file()
    assert (ok_dir / "prior-accepted-identity.json").is_file()

    # Without GITHUB_WORKSPACE, cwd resolution finds the shared authority; a workspace missing it fails closed.
    ok_cwd_dir = tmp_path / "fetch_ok_cwd"
    res_ok_cwd = run_fetch(ok_cwd_dir, phase="B_learning", prior_receipt=_synthetic_prior_receipt(), workspace=None)
    assert res_ok_cwd.returncode == 0, res_ok_cwd.stderr
    missing_ws = tmp_path / "empty_workspace"
    missing_ws.mkdir()
    res_bad_ws = run_fetch(
        tmp_path / "fetch_bad_ws",
        phase="B_learning",
        prior_receipt=_synthetic_prior_receipt(),
        workspace=str(missing_ws),
    )
    assert res_bad_ws.returncode != 0 and "shared hosted all-12 qualification authority" in res_bad_ws.stderr

    # Progression rejects old backend, old frontend, missing/malformed sidecar (incl. array deployment_state),
    # missing historical per-phase provenance, mixed old-A phase, and unresolved loop_set_errors.
    missing_all_phases = _synthetic_prior_receipt()
    for rec in missing_all_phases["hosted"]["phases"].values():
        rec.pop("accepted_identity", None)
    only_d_phase = _synthetic_prior_receipt()
    for pname, rec in only_d_phase["hosted"]["phases"].items():
        if pname != "D_observe":
            rec.pop("accepted_identity", None)
    old_a_phase = _synthetic_prior_receipt(
        phase_identity_override={
            "A_research": {"accepted_backend_sha": _PAIR_CURRENT_BE, "accepted_frontend_sha": _PAIR_OLD_FE}
        }
    )
    tainted_loops = _synthetic_prior_receipt()
    tainted_loops["hosted"]["loop_set_errors"] = ["duplicate receipt"]
    id_only_prior = _synthetic_prior_receipt(loops=[{"loop_id": lid} for lid in CANONICAL_LOOP_IDS])
    missing_next_loops_wf = _synthetic_canonical_loops()
    missing_next_loops_wf[0].pop("next_receipt")
    missing_next_prior = _synthetic_prior_receipt(loops=missing_next_loops_wf)
    empty_auth_loops_wf = _synthetic_canonical_loops()
    empty_auth_loops_wf[0]["authority_readback"] = {}
    empty_auth_prior = _synthetic_prior_receipt(loops=empty_auth_loops_wf)
    for name, prior, sidecar in (
        ("old_be", _synthetic_prior_receipt(backend_sha=_PAIR_OLD_BE, frontend_sha=_PAIR_CURRENT_FE), _synthetic_accepted_identity(_PAIR_OLD_BE, _PAIR_CURRENT_FE)),
        ("old_fe", _synthetic_prior_receipt(backend_sha=_PAIR_CURRENT_BE, frontend_sha=_PAIR_OLD_FE), _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_OLD_FE)),
        ("missing_sidecar", _synthetic_prior_receipt(), None),
        ("malformed_sidecar", _synthetic_prior_receipt(), "{bad-json"),
        ("array_state_sidecar", _synthetic_prior_receipt(), _synthetic_accepted_identity(deployment_state=["accepted"])),
        ("missing_all_phase_ids", missing_all_phases, "SAME"),
        ("only_d_phase_id", only_d_phase, "SAME"),
        ("old_a_phase_id", old_a_phase, "SAME"),
        ("tainted_loop_errors", tainted_loops, "SAME"),
        ("id_only_all_loops", id_only_prior, "SAME"),
        ("single_missing_consumer_receipt", missing_next_prior, "SAME"),
        ("single_empty_authority_readback", empty_auth_prior, "SAME"),
    ):
        res_bad = run_fetch(tmp_path / f"fetch_{name}", phase="C_promote", prior_receipt=prior, prior_sidecar=sidecar)
        assert res_bad.returncode != 0, f"{name} should fail closed before progression"

    # E_close still passes prior receipt + prior sidecar (or explicit missing-sidecar marker) for safe cleanup.
    close_dir = tmp_path / "fetch_e_close_old"
    res_close = run_fetch(
        close_dir,
        phase="E_close",
        prior_receipt=_synthetic_prior_receipt(backend_sha=_PAIR_OLD_BE, frontend_sha=_PAIR_OLD_FE),
        prior_sidecar=_synthetic_accepted_identity(_PAIR_OLD_BE, _PAIR_OLD_FE),
    )
    assert res_close.returncode == 0, res_close.stderr
    assert (close_dir / "prior-accepted-identity.json").is_file()

    close_missing_dir = tmp_path / "fetch_e_close_missing_sidecar"
    res_close_missing = run_fetch(
        close_missing_dir,
        phase="E_close",
        prior_receipt=_synthetic_prior_receipt(),
        prior_sidecar=None,
    )
    assert res_close_missing.returncode == 0, res_close_missing.stderr
    marker = json.loads((close_missing_dir / "prior-accepted-identity.json").read_text(encoding="utf-8"))
    assert "_malformed_accepted_identity_error" in marker

    # segment-result.json classification checks exact pair across all 5 phases + canonical 12 loops + verified baseline.
    def run_result(
        case_name: str,
        hosted_payload: Mapping[str, Any] | None = None,
        *,
        full_receipt: Mapping[str, Any] | None = None,
        python_exe: str = sys.executable,
        workspace: str | None = str(REPO_ROOT),
    ) -> dict[str, Any]:
        ev_dir = tmp_path / f"res_{case_name}"
        ev_dir.mkdir()
        (ev_dir / "accepted-identity.json").write_text(json.dumps(curr_id), encoding="utf-8")
        (ev_dir / "segment-meta.json").write_text(json.dumps({"harness_source": {"sha": _PAIR_CURRENT_BE}}), encoding="utf-8")
        receipt_body = (
            dict(full_receipt)
            if full_receipt is not None
            else {"expected_sha": _PAIR_CURRENT_BE, "hosted": hosted_payload}
        )
        (ev_dir / "receipt.json").write_text(json.dumps(receipt_body), encoding="utf-8")
        env = {
            **os.environ,
            "ACCEPTED_BACKEND_SHA": _PAIR_CURRENT_BE,
            "CHAIN_ID": _PAIR_CHAIN_ID,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": _PAIR_CURRENT_BE,
        }
        if workspace is None:
            env.pop("GITHUB_WORKSPACE", None)
        else:
            env["GITHUB_WORKSPACE"] = workspace
        proc = subprocess.run(
            [python_exe, "-c", result_py, str(ev_dir), "0", "E_close"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0
        return json.loads((ev_dir / "segment-result.json").read_text(encoding="utf-8"))

    pair_obj = {"accepted_backend_sha": _PAIR_CURRENT_BE, "accepted_frontend_sha": _PAIR_CURRENT_FE}
    valid_phases = {
        p: {
            "accepted_identity": dict(pair_obj),
            "phase": p,
            "phase_status": "completed",
            **({"baseline_fleet_check": "verified"} if p == "E_close" else {}),
        }
        for p in HOSTED_PHASES
    }
    valid_hosted = {
        "accepted_identity": dict(pair_obj),
        "all12_natural": True,
        "all12_passed": True,
        "l10_trigger": "natural",
        "loops": _synthetic_canonical_loops(),
        "pair_identity_mismatch": None,
        "pair_identity_verified": True,
        "phase_status": "completed",
        "phases": valid_phases,
    }
    pos = run_result("valid", valid_hosted)
    assert pos["all12_claim_allowed"] is True and pos["all12_natural"] is True

    stim = run_result("stim", {**valid_hosted, "all12_natural": False, "l10_trigger": "operator_test_stimulus"})
    assert stim["all12_claim_allowed"] is True and stim["all12_natural"] is False

    bad_pair = run_result("bad_pair", {**valid_hosted, "pair_identity_verified": False, "pair_identity_mismatch": "old frontend"})
    assert bad_pair["all12_claim_allowed"] is False and bad_pair["all12_natural"] is False

    bad_loops = run_result(
        "bad_loops",
        {**valid_hosted, "loops": _synthetic_canonical_loops(list(CANONICAL_LOOP_IDS[:11]) + ["extra_unknown"])},
    )
    assert bad_loops["all12_claim_allowed"] is False and bad_loops["all12_natural"] is False

    bad_loop_err = run_result(
        "bad_loop_err",
        {**valid_hosted, "loop_set_errors": ["duplicate receipt"]},
    )
    assert bad_loop_err["all12_claim_allowed"] is False and bad_loop_err["all12_natural"] is False

    # Direct workflow segment-result.json classifier must independently reject non-qualifying loop shapes,
    # duplicates, and noncanonical order even if receipt.json forged all12_passed=True and omitted loop_set_errors.
    swapped_loops_wf = _synthetic_canonical_loops()
    swapped_loops_wf[0], swapped_loops_wf[1] = swapped_loops_wf[1], swapped_loops_wf[0]
    for wf_shape_name, wf_bad_loops in (
        ("wf_direct_id_only", [{"loop_id": lid} for lid in CANONICAL_LOOP_IDS]),
        ("wf_direct_missing_next", missing_next_loops_wf),
        ("wf_direct_empty_auth", empty_auth_loops_wf),
        ("wf_direct_dup13", _synthetic_canonical_loops(list(CANONICAL_LOOP_IDS) + [CANONICAL_LOOP_IDS[0]])),
        ("wf_direct_wrong_order", swapped_loops_wf),
    ):
        wf_shape_res = run_result(wf_shape_name, {**valid_hosted, "loops": wf_bad_loops})
        assert wf_shape_res["all12_claim_allowed"] is False and wf_shape_res["all12_natural"] is False
        assert wf_shape_res["loop_set_errors"]

    phases_missing_a = copy.deepcopy(valid_phases)
    phases_missing_a["A_research"].pop("accepted_identity")
    bad_missing_a = run_result("bad_missing_a", {**valid_hosted, "phases": phases_missing_a})
    assert bad_missing_a["all12_claim_allowed"] is False and bad_missing_a["all12_natural"] is False

    phases_old_a = copy.deepcopy(valid_phases)
    phases_old_a["A_research"]["accepted_identity"]["accepted_frontend_sha"] = _PAIR_OLD_FE
    bad_old_a = run_result("bad_old_a", {**valid_hosted, "phases": phases_old_a})
    assert bad_old_a["all12_claim_allowed"] is False and bad_old_a["all12_natural"] is False

    phases_no_base = copy.deepcopy(valid_phases)
    phases_no_base["E_close"]["baseline_fleet_check"] = "baseline_not_recorded"
    no_base = run_result("no_base", {**valid_hosted, "phases": phases_no_base})
    assert no_base["all12_claim_allowed"] is False and no_base["all12_natural"] is False

    # End-to-end actual HostedChainRunner E_close -> actual workflow segment-result.json classifier
    # for missing phase provenance, only-D provenance, old-A provenance, malformed array deployment_state,
    # and duplicate-13 replay across two consecutive E_close runs.
    def run_e2e_close_and_classify(
        case_name: str,
        prior: Mapping[str, Any],
        *,
        prior_sidecar: Any = curr_id,
    ) -> tuple[_SyntheticCloseOwner, dict[str, Any], dict[str, Any]]:
        out_file = tmp_path / f"e2e_{case_name}_receipt.json"
        close_owner = _SyntheticCloseOwner()
        HostedChainRunner(
            Settings(expected_sha=_PAIR_CURRENT_BE, evidence_output=out_file, timeout_seconds=60),
            chain_id=_PAIR_CHAIN_ID,
            phase="E_close",
            tenant_id=_PAIR_TENANT_ID,
            owner=close_owner,
            prior_receipt=copy.deepcopy(prior),
            accepted_identity=curr_id,
            prior_accepted_identity=prior_sidecar,
            require_accepted_identity=True,
        ).run()
        emitted = json.loads(out_file.read_text(encoding="utf-8"))
        wf_res = run_result(f"e2e_{case_name}", full_receipt=emitted)
        return close_owner, emitted, wf_res

    ow_ok, _, wf_ok = run_e2e_close_and_classify("explicit_current", _synthetic_prior_receipt())
    assert len(ow_ok.writes) == 3 and wf_ok["all12_claim_allowed"] is True and wf_ok["all12_natural"] is True

    for neg_name, neg_prior, neg_sidecar in (
        ("missing_all_phases", missing_all_phases, curr_id),
        ("only_d_phase", only_d_phase, curr_id),
        ("explicit_old_a", old_a_phase, curr_id),
        (
            "malformed_array_state",
            _synthetic_prior_receipt(),
            _synthetic_accepted_identity(deployment_state=["accepted"]),
        ),
        ("id_only_all_loops", id_only_prior, curr_id),
        ("single_missing_consumer_receipt", missing_next_prior, curr_id),
        ("single_empty_authority_readback", empty_auth_prior, curr_id),
    ):
        ow_neg, em_neg, wf_neg = run_e2e_close_and_classify(neg_name, neg_prior, prior_sidecar=neg_sidecar)
        assert len(ow_neg.writes) == 3, f"{neg_name}: must preserve 3 owner-verified cleanup writes"
        assert em_neg["hosted"]["all12_passed"] is False
        assert wf_neg["all12_claim_allowed"] is False and wf_neg["all12_natural"] is False

    dup13_prior = _synthetic_prior_receipt(
        loops=_synthetic_canonical_loops(list(CANONICAL_LOOP_IDS) + [CANONICAL_LOOP_IDS[0]])
    )
    _, em_dup1, wf_dup1 = run_e2e_close_and_classify("dup13_first", dup13_prior)
    assert em_dup1["hosted"]["all12_passed"] is False
    assert wf_dup1["all12_claim_allowed"] is False and wf_dup1["all12_natural"] is False
    _, em_dup2, wf_dup2 = run_e2e_close_and_classify("dup13_second_replay", em_dup1)
    assert em_dup2["hosted"]["all12_passed"] is False
    assert em_dup2["hosted"]["all12_natural"] is False
    assert any("duplicate receipt" in err for err in em_dup2["hosted"].get("loop_set_errors", []))
    assert wf_dup2["all12_claim_allowed"] is False and wf_dup2["all12_natural"] is False

    # Bare stdlib-only python3 (matching ubuntu-latest GitHub Actions runner without pytest) must import
    # the shared authority cleanly for both workflow steps and produce identical positive/negative results.
    stdlib_python = Path("/usr/bin/python3")
    if stdlib_python.is_file():
        res_stdlib_ok = run_fetch(
            tmp_path / "fetch_stdlib_ok",
            phase="B_learning",
            prior_receipt=_synthetic_prior_receipt(),
            python_exe=str(stdlib_python),
        )
        assert res_stdlib_ok.returncode == 0, res_stdlib_ok.stderr
        res_stdlib_bad = run_fetch(
            tmp_path / "fetch_stdlib_id_only",
            phase="B_learning",
            prior_receipt=id_only_prior,
            python_exe=str(stdlib_python),
        )
        assert res_stdlib_bad.returncode != 0
        stdlib_pos = run_result("stdlib_valid", valid_hosted, python_exe=str(stdlib_python))
        assert stdlib_pos["all12_claim_allowed"] is True and stdlib_pos["all12_natural"] is True
        stdlib_neg = run_result(
            "stdlib_id_only",
            {**valid_hosted, "loops": [{"loop_id": lid} for lid in CANONICAL_LOOP_IDS]},
            python_exe=str(stdlib_python),
        )
        assert stdlib_neg["all12_claim_allowed"] is False and stdlib_neg["all12_natural"] is False


def test_run_hosted_phase_from_env_enforces_sidecar_pair_on_progression_and_e_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    curr_id = _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_CURRENT_FE)
    old_fe_id = _synthetic_accepted_identity(_PAIR_CURRENT_BE, _PAIR_OLD_FE)
    curr_id_file = tmp_path / "current-accepted-identity.json"
    curr_id_file.write_text(json.dumps(curr_id), encoding="utf-8")

    # Artifact directory layout: receipt.json + sibling accepted-identity.json.
    art_dir = tmp_path / "prior-artifact"
    art_dir.mkdir()
    (art_dir / "receipt.json").write_text(
        json.dumps(
            _synthetic_prior_receipt(
                backend_sha=_PAIR_CURRENT_BE,
                frontend_sha=_PAIR_OLD_FE,
                completed_phases=("A_research",),
                loops=_synthetic_canonical_loops(CANONICAL_LOOP_IDS[:4]),
            )
        ),
        encoding="utf-8",
    )
    (art_dir / "accepted-identity.json").write_text(json.dumps(old_fe_id), encoding="utf-8")

    out_path = tmp_path / "env-out.json"
    for k, v in {
        "PANTHEON_L12_CROSS_LOOP_RUN_ID": _PAIR_CHAIN_ID,
        "PANTHEON_L12_HOSTED_CHAIN_PHASE": "B_learning",
        "PANTHEON_L12_TENANT_ID": _PAIR_TENANT_ID,
        "PANTHEON_L12_STIMULUS_EXPECTED_SHA": _PAIR_CURRENT_BE,
        "PANTHEON_L12_STIMULUS_EVIDENCE_OUTPUT": str(out_path),
        "PANTHEON_L12_HOSTED_CHAIN_PRIOR_RECEIPT": str(art_dir / "receipt.json"),
        HOSTED_ACCEPTED_IDENTITY_ENV: str(curr_id_file),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv(HOSTED_PRIOR_ACCEPTED_IDENTITY_ENV, raising=False)
    monkeypatch.delenv("PANTHEON_L12_HOSTED_CHAIN_INPUT", raising=False)
    monkeypatch.delenv("PANTHEON_L12_HOSTED_CHAIN_DECISION_REFS", raising=False)
    monkeypatch.setattr(UrllibOwnerClient, "from_env", classmethod(lambda cls: _SyntheticCloseOwner()))

    # Old frontend with same backend & chain rejected at real env entry point before progression.
    with pytest.raises(StimulusProofError, match="frontend SHA"):
        run_hosted_phase_from_env()

    # Exact same pair in artifact dir + E_close produces verified all12_passed=True.
    (art_dir / "receipt.json").write_text(
        json.dumps(_synthetic_prior_receipt(l10_trigger="natural")), encoding="utf-8"
    )
    (art_dir / "accepted-identity.json").write_text(json.dumps(curr_id), encoding="utf-8")
    monkeypatch.setenv("PANTHEON_L12_HOSTED_CHAIN_PHASE", "E_close")
    ev = run_hosted_phase_from_env()
    assert ev.status == "passed"
    receipt = json.loads(out_path.read_text(encoding="utf-8"))["hosted"]
    assert receipt["pair_identity_verified"] is True
    assert receipt["all12_passed"] is True and receipt["all12_natural"] is True

    # Malformed prior sidecar on E_close: safe cleanup runs, all12_passed stays False.
    (art_dir / "accepted-identity.json").write_text("{not-json", encoding="utf-8")
    ev_bad = run_hosted_phase_from_env()
    assert ev_bad.status == "passed"
    bad_receipt = json.loads(out_path.read_text(encoding="utf-8"))["hosted"]
    assert bad_receipt["pair_identity_verified"] is False
    assert bad_receipt["all12_passed"] is False and bad_receipt["all12_natural"] is False


# ---- formal exact-pair verdict gate (DEV-HOSTED-ALL12-FORMAL-VERDICT-20261204) ----
# Root62 capture (authoritative product-verdict summary, artifact 15863555768): the exact
# deployed pair whose FE releaseAdmission and BFF identity agree, but whose formal verdict failed.
_ROOT62_BE = "b2fec3c7f55cce1a735fbc0f11c4f173a8ea77a8"
_ROOT62_FE = "244849e91cf381db8d9d930030eaebac60b2ea48"
_ROOT62_RUN = "47352408894"
_FORMAL_REPO = "ajoe734/pantheon"


def _formal_manifest(be: str = _ROOT62_BE, fe: str = _ROOT62_FE, run_id: str = _ROOT62_RUN) -> dict[str, Any]:
    return {
        "bffCommit": be,
        "frontendSha": fe,
        "deploymentState": "accepted",
        "releaseAdmission": {
            "schemaVersion": "pantheon.dev-release-candidate-admission.v1",
            "compatibilityStatus": "compatible",
            "controller": {"repository": _FORMAL_REPO, "workflow": "nonprod-deploy.yml", "runId": run_id},
            "backend": {"repository": _FORMAL_REPO, "branch": "dev", "commitSha": be},
            "frontend": {"repository": "ajoe734/execute-plans", "branch": "dev", "commitSha": fe},
        },
    }


def _formal_run(run_id: str = _ROOT62_RUN, attempt: int = 1, **over: Any) -> dict[str, Any]:
    return {
        "id": int(run_id),
        "run_attempt": attempt,
        "status": "completed",
        "path": ".github/workflows/nonprod-deploy.yml",
        "repository": {"full_name": _FORMAL_REPO},
        **over,
    }


def _formal_artifacts(run_id: str = _ROOT62_RUN, attempt: int = 1, **over: Any) -> dict[str, Any]:
    return {
        "artifacts": [
            {
                "id": 15863555768,
                "name": f"{FORMAL_VERDICT_ARTIFACT_PREFIX}{run_id}-{attempt}",
                "expired": False,
                "workflow_run": {"id": int(run_id)},
                **over,
            }
        ]
    }


def _formal_verdict(
    acceptance: str = "passed", be: str = _ROOT62_BE, fe: str = _ROOT62_FE, attempt: str = "1", **over: Any
) -> dict[str, Any]:
    return {
        "schemaVersion": FORMAL_VERDICT_SCHEMA,
        "acceptance": acceptance,
        "deployment": {"backendSha": be, "frontendSha": fe},
        "evidenceRun": {"runId": _ROOT62_RUN, "runAttempt": attempt},
        "failed": [] if acceptance == "passed" else [{"id": "probe:discovery-pipeline"}],
        **over,
    }


def _verify_formal(**over: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "manifest": _formal_manifest(),
        "run": _formal_run(),
        "artifacts": _formal_artifacts(),
        "verdict": _formal_verdict(),
        "repository": _FORMAL_REPO,
        "accepted_backend_sha": _ROOT62_BE,
        "accepted_frontend_sha": _ROOT62_FE,
    }
    kwargs.update(over)
    return verify_formal_acceptance_verdict(**kwargs)


def test_formal_verdict_accepts_same_pair_pass_and_binds_identity() -> None:
    record = _verify_formal()
    assert record["run_id"] == _ROOT62_RUN and record["run_attempt"] == 1
    identity = _synthetic_accepted_identity(_ROOT62_BE, _ROOT62_FE, formal_acceptance=record)
    assert parse_formal_acceptance(identity, label="t")["formal_acceptance"] == record


def test_formal_verdict_rejects_root62_captured_failed_verdict() -> None:
    # Identity step would pass (admission + BFF agree) but the captured formal verdict is failed.
    with pytest.raises(StimulusProofError, match="'failed', not 'passed'"):
        _verify_formal(verdict=_formal_verdict("failed"))


_FORMAL_BAD_CASES = [
        ({"verdict": _formal_verdict("pending", failed=[])}, "'pending'"),
        ({"verdict": None}, "missing or not a JSON object"),
        ({"verdict": {"acceptance": "passed"}}, "schemaVersion"),
        ({"verdict": _formal_verdict(attempt="2")}, "controller run and attempt"),
        ({"verdict": _formal_verdict(fe="0" * 40)}, "verdict deployment pair"),
        ({"verdict": _formal_verdict(failed=[{"id": "x"}])}, "still lists failed"),
        ({"artifacts": {"artifacts": []}}, "is missing"),
        ({"artifacts": _formal_artifacts(attempt=1) | {"artifacts": []}}, "is missing"),
        ({"artifacts": _formal_artifacts(attempt=2)}, "is missing"),  # older attempt only
        ({"run": _formal_run(attempt=2)}, "is missing"),  # latest attempt has no verdict artifact
        ({"artifacts": _formal_artifacts(expired=True)}, "expired"),
        ({"artifacts": _formal_artifacts(workflow_run={"id": 1})}, "does not belong"),
        ({"run": _formal_run(status="in_progress")}, "not completed"),
        ({"run": _formal_run(path=".github/workflows/other.yml")}, "trusted release workflow"),
        ({"run": _formal_run(repository={"full_name": "evil/pantheon"})}, "does not belong"),
        ({"run": _formal_run(run_id="1")}, "not the controller run"),
        ({"manifest": _formal_manifest(run_id="not-a-number")}, "not numeric"),
        ({"accepted_frontend_sha": "1" * 40}, "releaseAdmission pair differs"),
        ({"repository": "evil/pantheon"}, "not the trusted"),
]


def test_formal_verdict_rejects_bad_inputs() -> None:
    # Plain loop (no parametrize): this module is also imported stdlib-only by the workflow.
    for over, match in _FORMAL_BAD_CASES:
        with pytest.raises(StimulusProofError, match=match):
            _verify_formal(**over)


def test_formal_verdict_rejects_ambiguous_artifacts() -> None:
    one = _formal_artifacts()["artifacts"][0]
    with pytest.raises(StimulusProofError, match="ambiguous"):
        _verify_formal(artifacts={"artifacts": [one, {**one, "id": 2}]})


def test_formal_verdict_artifact_zip_reader() -> None:
    import io
    import zipfile

    def make(files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, body in files.items():
                zf.writestr(name, body)
        return buf.getvalue()

    verdict = _formal_verdict()
    assert read_formal_verdict_from_artifact_zip(make({FORMAL_VERDICT_FILE: json.dumps(verdict)})) == verdict
    for bad in (b"not a zip", make({"other.json": "{}"}), make({FORMAL_VERDICT_FILE: "[1]"}), make({FORMAL_VERDICT_FILE: "{"})):
        with pytest.raises(StimulusProofError):
            read_formal_verdict_from_artifact_zip(bad)


def _formal_entrance_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, phase: str, current: dict, prior: dict | None) -> None:
    cur = tmp_path / "current-accepted-identity.json"
    cur.write_text(json.dumps(current), encoding="utf-8")
    for k, v in {
        "PANTHEON_L12_CROSS_LOOP_RUN_ID": _PAIR_CHAIN_ID,
        "PANTHEON_L12_HOSTED_CHAIN_PHASE": phase,
        "PANTHEON_L12_TENANT_ID": _PAIR_TENANT_ID,
        "PANTHEON_L12_STIMULUS_EXPECTED_SHA": current["accepted_backend_sha"],
        "PANTHEON_L12_STIMULUS_EVIDENCE_OUTPUT": str(tmp_path / "out.json"),
        HOSTED_ACCEPTED_IDENTITY_ENV: str(cur),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("PANTHEON_L12_HOSTED_CHAIN_PRIOR_RECEIPT", raising=False)
    monkeypatch.delenv("PANTHEON_L12_HOSTED_CHAIN_INPUT", raising=False)
    monkeypatch.delenv("PANTHEON_L12_HOSTED_CHAIN_DECISION_REFS", raising=False)
    if prior is None:
        monkeypatch.delenv(HOSTED_PRIOR_ACCEPTED_IDENTITY_ENV, raising=False)
    else:
        pf = tmp_path / "prior-accepted-identity.json"
        pf.write_text(json.dumps(prior), encoding="utf-8")
        monkeypatch.setenv(HOSTED_PRIOR_ACCEPTED_IDENTITY_ENV, pf.name and str(pf))

    def _no_owner(cls: Any) -> Any:  # any owner call before the gate would be a bug
        raise AssertionError("owner client must not be built before the formal verdict gate")

    monkeypatch.setattr(UrllibOwnerClient, "from_env", classmethod(_no_owner))


def test_entrance_rejects_missing_or_wrong_formal_before_any_owner_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    no_formal = _synthetic_accepted_identity()
    del no_formal["formal_acceptance"]
    _formal_entrance_env(monkeypatch, tmp_path, phase="A_research", current=no_formal, prior=None)
    with pytest.raises(StimulusProofError, match="formal acceptance verdict is missing"):
        run_hosted_phase_from_env()

    failed = _synthetic_accepted_identity(
        formal_acceptance={**_synthetic_formal_record(), "acceptance": "failed"}
    )
    _formal_entrance_env(monkeypatch, tmp_path, phase="A_research", current=failed, prior=None)
    with pytest.raises(StimulusProofError, match="not passed"):
        run_hosted_phase_from_env()

    # Resumption: prior segment admitted by a different attempt is not the same formal admission.
    current = _synthetic_accepted_identity()
    prior = _synthetic_accepted_identity(formal_acceptance=_synthetic_formal_record(attempt=2))
    _formal_entrance_env(monkeypatch, tmp_path, phase="B_learning", current=current, prior=prior)
    with pytest.raises(StimulusProofError, match="prior segment formal acceptance"):
        run_hosted_phase_from_env()

    # Prior segment whose formal admission cannot be verified (absent) is rejected.
    prior_missing = _synthetic_accepted_identity()
    del prior_missing["formal_acceptance"]
    _formal_entrance_env(monkeypatch, tmp_path, phase="B_learning", current=current, prior=prior_missing)
    with pytest.raises(StimulusProofError, match="formal acceptance verdict is missing"):
        run_hosted_phase_from_env()


def test_entrance_e_close_does_not_require_formal_binding(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    no_formal = _synthetic_accepted_identity()
    del no_formal["formal_acceptance"]
    _formal_entrance_env(monkeypatch, tmp_path, phase="E_close", current=no_formal, prior=None)
    # The formal gate must not fire for cleanup: reaching the owner-client build proves it passed.
    with pytest.raises(AssertionError, match="before the formal verdict gate"):
        run_hosted_phase_from_env()


def test_workflow_formal_step_precedes_lease_and_phase_actions() -> None:
    text = (Path(__file__).resolve().parents[3] / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    job = text[text.index("  hosted-all12-chain-phase:") :]
    assert job.index("name: Read accepted hosted FE/BFF identity") < job.index(
        "name: Require formal acceptance verdict for the served pair"
    ) < job.index("name: Fetch prior segment receipt hint") < job.index(
        "name: Acquire qualification lease and start identity-bound heartbeat"
    )
    assert "actions: read" in job[: job.index("steps:")] and "actions: write" not in job[: job.index("steps:")]
