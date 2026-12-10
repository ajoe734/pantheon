"""HTTP client for the deployable consultation service.

Control-plane and runtime code should use this client when
``PANTHEON_CONSULTATION_API_URL`` is configured instead of reading the
consultation lifecycle store through a shared data directory.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Sequence


class ConsultationClientError(RuntimeError):
    """Raised when consultation-svc rejects or cannot serve a request."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


class ConsultationServiceClient:
    """Thin adapter over the consultation-svc HTTP API."""

    ENV_NAMES = ("PANTHEON_CONSULTATION_API_URL", "PANTHEON_CONSULTATION_SERVICE_URL")

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        token: Optional[str] = None,
        service_actor: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> None:
        self._base_url = (base_url or self.resolve_base_url() or "").strip().rstrip("/")
        self._timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else os.getenv("PANTHEON_CONSULTATION_API_TIMEOUT_SECONDS", "10")
        )
        self._token = token.strip() if token is not None else (os.getenv("CONSULTATION_SERVICE_TOKEN") or os.getenv("CONSULTATION_API_TOKEN") or "").strip()
        self._service_actor = (service_actor or os.getenv("CONSULTATION_SERVICE_ACTOR") or os.getenv("PANTHEON_SERVICE_ACTOR") or "").strip()
        self._tenant_id = (tenant_id or os.getenv("PANTHEON_TENANT_ID") or "").strip()

    @classmethod
    def resolve_base_url(cls) -> Optional[str]:
        for env_name in cls.ENV_NAMES:
            raw = os.getenv(env_name, "").strip()
            if raw:
                return raw.rstrip("/")
        return None

    @classmethod
    def configured(cls) -> bool:
        return cls.resolve_base_url() is not None

    def is_configured(self) -> bool:
        return bool(self._base_url)

    def list_requests(
        self,
        *,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        status: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        query: Dict[str, str] = {}
        if target_type:
            query["target_type"] = target_type
        if target_id:
            query["target_id"] = target_id
        if status:
            query["status"] = status
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        payload = self._request_json(
            "GET", self._with_query("/api/consult/requests", query), **kwargs
        )
        return list(payload or [])

    def get_request(self, request_id: str, *, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        try:
            return self._request_json("GET", f"/api/consult/requests/{request_id}", **kwargs)
        except ConsultationClientError as exc:
            if exc.status_code == 404:
                return None
            raise

    def create_request(self, payload: Dict[str, Any], *, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        target_tenant = tenant_id or (str(payload.get("tenant_id")) if payload.get("tenant_id") else None)
        kwargs = {"tenant_id": target_tenant} if target_tenant is not None else {}
        return self._request_json("POST", "/api/consult/requests", payload, **kwargs)

    def open_persona_panel(
        self,
        requirement: Any,
        *,
        persona_id: str,
        trace_id: str,
        task: Optional[str] = None,
        evidence_refs: Optional[List[str]] = None,
        request_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Open and submit a consult-policy panel as ``persona:<persona_id>``.

        ``requirement`` is a ``services.persona.consult_triggers.ConsultRequirement``.
        The call is made as a service caller carrying the persona id; the
        service refuses a mismatch or a panel that omits a policy-required
        participant.
        """

        if requirement.initiator_persona_id != persona_id:
            raise ConsultationClientError("persona may only open its own panel")
        payload: Dict[str, Any] = {
            "request_type": "persona_policy",
            "requested_by": {"actor_type": "persona", "actor_id": persona_id},
            "from_persona_id": persona_id,
            "target_type": requirement.decision_type,
            "target_id": requirement.decision_id,
            "task": task,
            "consultation_type": "persona_panel",
            "evidence_refs": list(evidence_refs or []),
            "policy_id": requirement.policy_id,
            "metadata": {"panel": requirement.to_panel_metadata()},
            "trace_id": trace_id,
        }
        if request_id:
            payload["request_id"] = request_id
        if tenant_id:
            payload["tenant_id"] = tenant_id
        kwargs: Dict[str, Any] = {"service_actor": f"persona:{persona_id}"}
        if tenant_id:
            kwargs["tenant_id"] = tenant_id
        created = self._request_json("POST", "/api/consult/requests", payload, **kwargs)
        self._request_json(
            "POST", f"/api/consult/requests/{created['request_id']}/submit", **kwargs
        )
        return created

    def open_persona_meeting(
        self,
        *,
        meeting_type: str,
        topic: str,
        convened_by: Dict[str, Any],
        subject_ref: Optional[str] = None,
        participants: Optional[List[Any]] = None,
        evidence_refs: Optional[List[Any]] = None,
        attribution_record_id: Optional[str] = None,
        attribution_record: Optional[Dict[str, Any]] = None,
        agenda: Optional[List[str]] = None,
        case_file: Optional[Dict[str, Any]] = None,
        pre_read: Optional[Any] = None,
        new_evidence: Optional[List[Dict[str, Any]]] = None,
        idempotency_key: Optional[str] = None,
        meeting_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        iso_week: Optional[str] = None,
        rounds_requested: Optional[int] = None,
        calls_requested: Optional[int] = None,
        run_immediately: Optional[bool] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        """Open a deliberative persona meeting via POST /api/consult/meetings."""
        payload: Dict[str, Any] = {
            "meeting_type": meeting_type,
            "topic": topic,
            "convened_by": dict(convened_by),
        }
        if subject_ref is not None:
            payload["subject_ref"] = subject_ref
        if participants is not None:
            payload["participants"] = list(participants)
        if evidence_refs is not None:
            payload["evidence_refs"] = list(evidence_refs)
        if attribution_record_id is not None:
            payload["attribution_record_id"] = attribution_record_id
        if attribution_record is not None:
            payload["attribution_record"] = dict(attribution_record)
        if agenda is not None:
            payload["agenda"] = list(agenda)
        if case_file is not None:
            payload["case_file"] = dict(case_file)
        if pre_read is not None:
            payload["pre_read"] = pre_read
        if new_evidence is not None:
            payload["new_evidence"] = list(new_evidence)
        if meeting_id is not None:
            payload["meeting_id"] = meeting_id
        if trace_id is not None:
            payload["trace_id"] = trace_id
        if iso_week is not None:
            payload["iso_week"] = iso_week
        if rounds_requested is not None:
            payload["rounds_requested"] = rounds_requested
        if calls_requested is not None:
            payload["calls_requested"] = calls_requested
        if run_immediately is not None:
            payload["run_immediately"] = run_immediately
        if metadata is not None:
            payload["metadata"] = dict(metadata)
        for k, v in extra.items():
            if v is not None and k not in payload:
                payload[k] = v
        extra_headers: Dict[str, str] = {}
        if idempotency_key:
            extra_headers["Idempotency-Key"] = idempotency_key
        kwargs: Dict[str, Any] = {"extra_headers": extra_headers}
        if tenant_id is not None:
            kwargs["tenant_id"] = tenant_id
        return self._request_json("POST", "/api/consult/meetings", payload, **kwargs)

    def list_meetings(
        self,
        *,
        status: Optional[str] = None,
        meeting_type: Optional[str] = None,
        persona_id: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, str] = {}
        if status:
            query["status"] = status
        if meeting_type:
            query["type"] = meeting_type
        if persona_id:
            query["persona_id"] = persona_id
        if cursor:
            query["cursor"] = cursor
        if limit is not None:
            query["limit"] = str(limit)
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        return self._request_json("GET", self._with_query("/api/consult/meetings", query), **kwargs)

    def get_meeting(
        self, meeting_id: str, *, tenant_id: Optional[str] = None,
        max_response_bytes: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Read a tenant's meeting, optionally enforcing the consumer's byte budget."""
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        if max_response_bytes is not None:
            kwargs["max_response_bytes"] = max_response_bytes
        try:
            return self._request_json("GET", f"/api/consult/meetings/{meeting_id}", **kwargs)
        except ConsultationClientError as exc:
            if exc.status_code == 404:
                return None
            raise

    def lookup_failed_chair_reviews(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        tenant_id: Optional[str] = None,
        max_response_bytes: Optional[int] = 262144,
    ) -> Dict[str, Any]:
        """Bounded batch lookup of recorded failed chair reviews for submitted ticket revisions."""
        clean_items = [dict(item) for item in items]
        if not clean_items:
            return {"status": "ok", "checked_count": 0, "items": []}
        kwargs: Dict[str, Any] = {}
        if tenant_id is not None:
            kwargs["tenant_id"] = tenant_id
        if max_response_bytes is not None:
            kwargs["max_response_bytes"] = max_response_bytes
        raw = self._request_json(
            "POST",
            "/api/consult/meetings/action-review-failures/lookup",
            {"items": clean_items},
            **kwargs,
        )
        if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
            raise ConsultationClientError("invalid failed chair review lookup response")
        return raw

    def list_meeting_proposals(
        self,
        *,
        status: Optional[str] = None,
        persona_id: Optional[str] = None,
        meeting_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, str] = {}
        if status:
            query["status"] = status
        if persona_id:
            query["persona_id"] = persona_id
        if meeting_id:
            query["meeting_id"] = meeting_id
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        return self._request_json("GET", self._with_query("/api/consult/meetings/proposals", query), **kwargs)

    def get_meeting_catalogue(self, *, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        return self._request_json("GET", "/api/consult/meetings/catalogue", **kwargs)

    def intake_policy_learning_candidate(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_json("POST", "/api/consult/intake/policy-learning-candidate", payload)

    def submit_request(self, request_id: str, *, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        return self._request_json("POST", f"/api/consult/requests/{request_id}/submit", **kwargs)

    def cancel_request(
        self,
        request_id: str,
        *,
        actor_id: str,
        canceled_at: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        payload: Dict[str, Any] = {"actor_ref": {"actor_type": "operator", "actor_id": actor_id}}
        if canceled_at:
            payload["canceled_at"] = canceled_at
        kwargs = {"tenant_id": tenant_id} if tenant_id is not None else {}
        try:
            return self._request_json("POST", f"/api/consult/requests/{request_id}/cancel", payload, **kwargs)
        except ConsultationClientError as exc:
            if exc.status_code == 404:
                return None
            raise

    def list_memos(
        self,
        *,
        request_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        query: Dict[str, str] = {}
        if request_id:
            query["request_id"] = request_id
        if status:
            query["status"] = status
        payload = self._request_json("GET", self._with_query("/api/consult/memos", query))
        return list(payload or [])

    def get_memo(self, memo_id: str) -> Optional[Dict[str, Any]]:
        try:
            return self._request_json("GET", f"/api/consult/memos/{memo_id}")
        except ConsultationClientError as exc:
            if exc.status_code == 404:
                return None
            raise

    def list_transcripts(self) -> List[Dict[str, Any]]:
        payload = self._request_json("GET", "/api/consult/transcripts")
        return list(payload or [])

    def list_handoffs(self, *, request_id: Optional[str] = None) -> List[Dict[str, Any]]:
        query: Dict[str, str] = {}
        if request_id:
            query["request_id"] = request_id
        payload = self._request_json("GET", self._with_query("/api/consult/handoffs", query))
        return list(payload or [])

    def list_handoffs_for_request(self, request_id: str) -> List[Dict[str, Any]]:
        payload = self._request_json("GET", f"/api/consult/requests/{request_id}/handoffs")
        return list(payload or [])

    def record_sponsor_decision(
        self,
        committee_id: str,
        *,
        sponsor_decision: str,
        rationale_ref: str,
        actor_id: str,
        recorded_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "sponsor_decision": sponsor_decision,
            "rationale_ref": rationale_ref,
            "actor_id": actor_id,
        }
        if recorded_at:
            payload["recorded_at"] = recorded_at
        return self._request_json(
            "POST",
            f"/api/consult/committees/{committee_id}/sponsor-decision",
            payload,
        )

    @staticmethod
    def _with_query(path: str, query: Dict[str, str]) -> str:
        if not query:
            return path
        return f"{path}?{urllib.parse.urlencode(query)}"

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        tenant_id: Optional[str] = None,
        token: Optional[str] = None,
        service_actor: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        max_response_bytes: Optional[int] = None,
    ) -> Any:
        if not self._base_url:
            raise ConsultationClientError("consultation service URL is not configured")
        if max_response_bytes is not None and max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(
            f"{self._base_url}/{path.lstrip('/')}",
            data=body,
            headers=headers,
            method=method,
        )
        effective_tenant = tenant_id or self._tenant_id
        if effective_tenant:
            request.add_unredirected_header("X-Pantheon-Tenant-Id", effective_tenant)
        effective_token = token or self._token
        if effective_token:
            request.add_unredirected_header("Authorization", f"Bearer {effective_token}")
        effective_actor = service_actor or self._service_actor
        if effective_actor:
            request.add_unredirected_header("X-Pantheon-Service-Actor", effective_actor)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                raw = response.read() if max_response_bytes is None else response.read(max_response_bytes + 1)
                if max_response_bytes is not None and len(raw) > max_response_bytes:
                    raise ConsultationClientError("consultation response budget exceeded",
                        payload={"reason": "owner_response_budget_exceeded"})
                text = raw.decode("utf-8").strip()
                return json.loads(text) if text else None
        except urllib.error.HTTPError as exc:
            try:
                with exc:
                    raw = exc.read() if max_response_bytes is None else exc.read(max_response_bytes + 1)
                error_payload = json.loads(raw.decode("utf-8")) if (
                    max_response_bytes is None or len(raw) <= max_response_bytes) else {}
            except Exception:
                error_payload = {}
            detail = error_payload.get("detail") if isinstance(error_payload, dict) else None
            message = detail if isinstance(detail, str) else f"consultation API returned HTTP {exc.code}"
            raise ConsultationClientError(
                message,
                status_code=exc.code,
                payload=error_payload if isinstance(error_payload, dict) else {},
            ) from exc
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ConsultationClientError(f"consultation API unavailable: {exc}") from exc


def open_persona_meeting(
    *,
    meeting_type: str,
    topic: str,
    convened_by: Dict[str, Any],
    subject_ref: Optional[str] = None,
    participants: Optional[List[Any]] = None,
    evidence_refs: Optional[List[Any]] = None,
    attribution_record_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    tenant_id: Optional[str] = None,
    service_actor: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Module-level convenience wrapper around ConsultationServiceClient.open_persona_meeting."""
    client = ConsultationServiceClient(
        base_url=base_url,
        token=token,
        tenant_id=tenant_id,
        service_actor=service_actor,
    )
    return client.open_persona_meeting(
        meeting_type=meeting_type,
        topic=topic,
        convened_by=convened_by,
        subject_ref=subject_ref,
        participants=participants,
        evidence_refs=evidence_refs,
        attribution_record_id=attribution_record_id,
        idempotency_key=idempotency_key,
        tenant_id=tenant_id,
        **kwargs,
    )
