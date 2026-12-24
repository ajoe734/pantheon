"""Single typed semantic extraction contract and deterministic baseline.

SIMPLIFY-EXTRACTION-CONTRACT-FOUNDATION-001:
Delivers the single typed semantic extraction contract, enums, admission guard,
and deterministic baseline extractor before consumer migration.

Reuses existing intent, seed, and lesson enums without introducing duplicate
stores, duplicate projectors, or second writers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import uuid

from services.knowledge.evidence.models import EvidenceBundle, EvidenceItem
from services.source_ingestion.connectors import SourceRecord
from services.source_ingestion.interaction_intent_classifier import (
    InteractionPrimaryIntent,
    classify_interaction_intent,
)
from services.source_ingestion.strategy_seed_builder import (
    StrategySpecSeedBuilder,
    StrategySpecSeedStatus,
)
from services.source_ingestion.trainer_seed_bridge import (
    TrainerSeedKind,
)
from services.source_ingestion.interaction_source_store import (
    InteractionRedactionStatus,
    InteractionSourceRecord,
    InteractionSourceSurface,
    InteractionVisibility,
)
from services.source_ingestion.redaction_guard import (
    _BROKER_REF_PATTERNS,
    _CAPITAL_AMOUNT_PATTERNS,
    _CREDENTIAL_PATTERNS,
    _PII_PATTERNS,
    _PRIVATE_NOTE_MARKERS,
    _RAW_TRANSCRIPT_PATTERNS,
)


_SCHEMA_VERSION = "semantic_extraction.v1"
_DEFAULT_PROMPT_VERSION = "semantic_extraction_prompt.v1"
_LOW_CONFIDENCE_THRESHOLD = 0.60
_MAX_TURN_DEADLINE_SECONDS = 15.0
_TARGET_P95_SECONDS = 10.0

# HYPOTHESIS_CARD turns run through the gateway's provider fallback chain
# (hosted 2026-11-25: ~9-10 s after two billing skips), so they have their own
# deadline instead of the 15 s interactive clamp. One setting bounds the client
# turn, the adapter call and the gateway call together.
HYPOTHESIS_CARD_DEADLINE_ENV = "PANTHEON_L2_EXTRACTION_DEADLINE_SECONDS"
HYPOTHESIS_CARD_DEADLINE_DEFAULT_SECONDS = 90.0
HYPOTHESIS_CARD_DEADLINE_MIN_SECONDS = 5.0
HYPOTHESIS_CARD_DEADLINE_MAX_SECONDS = 180.0


def hypothesis_card_deadline_seconds(value: Any = None) -> float:
    """Bounded HYPOTHESIS_CARD turn deadline (explicit value, env override, or 90 s)."""
    raw = value if value is not None else os.environ.get(HYPOTHESIS_CARD_DEADLINE_ENV)
    try:
        seconds = float(raw) if raw not in (None, "") else HYPOTHESIS_CARD_DEADLINE_DEFAULT_SECONDS
    except (TypeError, ValueError):
        seconds = HYPOTHESIS_CARD_DEADLINE_DEFAULT_SECONDS
    if seconds != seconds:  # NaN
        seconds = HYPOTHESIS_CARD_DEADLINE_DEFAULT_SECONDS
    return min(HYPOTHESIS_CARD_DEADLINE_MAX_SECONDS, max(HYPOTHESIS_CARD_DEADLINE_MIN_SECONDS, seconds))


# HYPOTHESIS_CARD turns have their own token limits; the interactive turn keeps
# the client's 8 000 input / 1 000 output. The output limit is sent with the call
# (`max_output_tokens`) and a reasoning model counts its reasoning tokens against
# it, so the limit sent is the answer budget (env, default 3 072) plus a
# reasoning reserve, kept inside the bounds. Hosted 2026-12-23 successful answers
# used 2 763-2 959 output tokens (1 821-1 970 reasoning) and long articles used
# up a 3 072 limit with no answer text. At the default 6 144 and the measured ~78
# output tokens/s plus ~5 s overhead, a turn that uses all of it ends in ~84 s,
# inside the 90 s deadline; the 8 192 bound would need ~110 s. The input
# limit is checked on the prompt before the call: the prompt text is cut at
# 20 000 characters (`hypothesis_card.MAX_PROMPT_TEXT_CHARS`), at most about
# 20 000 tokens for CJK text by the estimate below plus about 4 000 for the
# instructions and schema, so 40 000 leaves well over 1.5x margin.
HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_ENV = "PANTHEON_L2_EXTRACTION_MAX_OUTPUT_TOKENS"
HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_DEFAULT = 3072
HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_BOUNDS = (1024, 8192)
HYPOTHESIS_CARD_REASONING_RESERVE_TOKENS = 3072
HYPOTHESIS_CARD_MAX_INPUT_TOKENS_ENV = "PANTHEON_L2_EXTRACTION_MAX_INPUT_TOKENS"
HYPOTHESIS_CARD_MAX_INPUT_TOKENS_DEFAULT = 40_000
HYPOTHESIS_CARD_MAX_INPUT_TOKENS_BOUNDS = (8_000, 100_000)
# Conservative prompt-size estimate: UTF-8 bytes / 3 is one token per CJK
# character and one per three ASCII characters (real English is nearer four).
PROMPT_BYTES_PER_TOKEN_ESTIMATE = 3


def _bounded_int_env(name: str, default: int, bounds: tuple[int, int]) -> int:
    raw = os.environ.get(name)
    try:
        value = int(str(raw).strip()) if raw not in (None, "") else default
    except (TypeError, ValueError):
        value = default
    return min(bounds[1], max(bounds[0], value))


def hypothesis_card_token_limits() -> dict[str, int]:
    """Bounded HYPOTHESIS_CARD token limits (env override, else the defaults)."""
    answer_tokens = _bounded_int_env(
        HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_ENV,
        HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_DEFAULT,
        HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_BOUNDS,
    )
    return {
        "max_input_tokens": _bounded_int_env(
            HYPOTHESIS_CARD_MAX_INPUT_TOKENS_ENV,
            HYPOTHESIS_CARD_MAX_INPUT_TOKENS_DEFAULT,
            HYPOTHESIS_CARD_MAX_INPUT_TOKENS_BOUNDS,
        ),
        "max_output_tokens": min(
            HYPOTHESIS_CARD_MAX_OUTPUT_TOKENS_BOUNDS[1],
            answer_tokens + HYPOTHESIS_CARD_REASONING_RESERVE_TOKENS,
        ),
    }


def estimate_prompt_tokens(*parts: str) -> int:
    """Upper-side token estimate of a prompt, used before the call."""
    size = sum(len(part.encode("utf-8")) for part in parts if part)
    return -(-size // PROMPT_BYTES_PER_TOKEN_ESTIMATE)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(ts_str: str) -> Optional[datetime]:
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        clean = ts_str.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class ExtractionTaskType(str, Enum):
    INTENT = "intent"
    STRATEGY_SEED = "strategy_seed"
    TRADE_LESSON = "trade_lesson"
    COMPREHENSIVE = "comprehensive"
    HYPOTHESIS_CARD = "hypothesis_card"


class AbstentionReason(str, Enum):
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    AMBIGUOUS_INTENT = "ambiguous_intent"
    CONFIDENCE_BELOW_THRESHOLD = "confidence_below_threshold"
    UNSUPPORTED_SOURCE = "unsupported_source"
    ADMISSION_DENIED = "admission_denied"
    MODEL_REFUSAL = "model_refusal"
    SCHEMA_VIOLATION = "schema_violation"
    MISSING_CRITICAL_SUPPORT = "missing_critical_support"
    TIMEOUT = "timeout"
    BUDGET_BREACH = "budget_breach"


class ExtractionFailureCode(str, Enum):
    ADMISSION_DENIED = "admission_denied"
    INVALID_SCHEMA = "invalid_schema"
    WRONG_TOOL = "wrong_tool"
    MISSING_SUPPORT = "missing_support"
    REFUSAL = "refusal"
    INCOMPLETE_RESPONSE = "incomplete_response"
    TIMEOUT = "timeout"
    BUDGET_BREACH = "budget_breach"
    TRANSPORT_ERROR = "transport_error"
    # Every provider of the gateway chain was skipped for billing/quota: the
    # model was not reached, so this is retryable, never "no hypothesis".
    PROVIDER_BILLING = "provider_billing"


# ---------------------------------------------------------------------------
# Data Models: Spans and Payloads
# ---------------------------------------------------------------------------

CANONICAL_FIELD_PATHS: frozenset[str] = frozenset({
    "intent.primary_intent",
    "intent.secondary_intents",
    "strategy_seed.hypothesis",
    "strategy_seed.asset_class",
    "strategy_seed.market_scope",
    "strategy_seed.required_data",
    "trade_lesson.scope",
    "trade_lesson.proposed_change",
})


def is_claim_grounded(claim: str, span_text: str) -> bool:
    """Verifies that an extracted claim is genuinely grounded in an exact source span text.

    Requires exact or substantial token overlap. Rejects empty, trivial (<3 chars), or
    completely ungrounded claims that do not correspond to the source span.
    """
    c = claim.strip()
    s = span_text.strip()
    if not c or not s or len(c) < 3 or len(s) < 3:
        return False
    if c == s or c in s:
        return True
    if s in c and (len(s) / len(c) >= 0.2):
        return True
    return False


@dataclass(frozen=True)
class SourceSpan:
    """Exact source text character span supporting an extracted field."""

    field_name: str
    start_char: int
    end_char: int
    exact_text: str

    def is_valid(self, source_text: str) -> bool:
        if self.start_char < 0 or self.end_char > len(source_text) or self.start_char >= self.end_char:
            return False
        return source_text[self.start_char:self.end_char] == self.exact_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "exact_text": self.exact_text,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SourceSpan:
        return cls(
            field_name=str(data.get("field_name") or ""),
            start_char=int(data.get("start_char", 0)),
            end_char=int(data.get("end_char", 0)),
            exact_text=str(data.get("exact_text") or ""),
        )


@dataclass(frozen=True)
class IntentExtractionPayload:
    """Structured intent classification payload."""

    primary_intent: str
    confidence: float
    secondary_intents: Tuple[str, ...] = field(default_factory=tuple)
    requires_human_review: bool = False
    archive_only: bool = False
    matched_signals: Tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary_intent": self.primary_intent,
            "confidence": self.confidence,
            "secondary_intents": list(self.secondary_intents),
            "requires_human_review": self.requires_human_review,
            "archive_only": self.archive_only,
            "matched_signals": list(self.matched_signals),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IntentExtractionPayload:
        raw_intent = data.get("primary_intent")
        if not raw_intent or not isinstance(raw_intent, str):
            raise ValueError("IntentExtractionPayload requires a valid string primary_intent")
        valid_intents = {i.value for i in InteractionPrimaryIntent}
        if raw_intent not in valid_intents:
            raise ValueError(f"Invalid primary_intent {raw_intent!r}; must be one of {sorted(valid_intents)}")
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid confidence: {exc}") from exc
        if not (0.0 <= confidence <= 1.0):
            raise ValueError(f"Confidence {confidence} out of valid bounds [0.0, 1.0]")
        secondary = tuple(str(x) for x in data.get("secondary_intents") or ())
        for sec in secondary:
            if sec not in valid_intents:
                raise ValueError(f"Invalid secondary_intent {sec!r}")

        return cls(
            primary_intent=raw_intent,
            confidence=confidence,
            secondary_intents=secondary,
            requires_human_review=bool(data.get("requires_human_review", False)),
            archive_only=bool(data.get("archive_only", False)),
            matched_signals=tuple(str(x) for x in data.get("matched_signals") or ()),
            reason=str(data.get("reason") or ""),
        )


@dataclass(frozen=True)
class StrategySeedExtractionPayload:
    """Structured strategy spec seed extraction payload."""

    hypothesis: str
    asset_class: Tuple[str, ...]
    market_scope: Tuple[str, ...]
    required_data: Tuple[str, ...]
    confidence: float
    seed_kind: str = TrainerSeedKind.NEW_STRATEGY.value
    status: str = StrategySpecSeedStatus.DRAFT.value
    holding_period: Optional[str] = None
    backend_hint: Optional[str] = None
    feature_hints: Tuple[str, ...] = field(default_factory=tuple)
    label_hints: Tuple[str, ...] = field(default_factory=tuple)
    risk_notes: Tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis": self.hypothesis,
            "asset_class": list(self.asset_class),
            "market_scope": list(self.market_scope),
            "required_data": list(self.required_data),
            "confidence": self.confidence,
            "seed_kind": self.seed_kind,
            "status": self.status,
            "holding_period": self.holding_period,
            "backend_hint": self.backend_hint,
            "feature_hints": list(self.feature_hints),
            "label_hints": list(self.label_hints),
            "risk_notes": list(self.risk_notes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StrategySeedExtractionPayload:
        hypothesis = str(data.get("hypothesis") or "").strip()
        if not hypothesis:
            raise ValueError("StrategySeedExtractionPayload requires non-empty hypothesis")
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid confidence: {exc}") from exc
        if not (0.0 <= confidence <= 1.0):
            raise ValueError(f"Confidence {confidence} out of valid bounds [0.0, 1.0]")
        seed_kind = str(data.get("seed_kind") or TrainerSeedKind.NEW_STRATEGY.value)
        valid_kinds = {k.value for k in TrainerSeedKind}
        if seed_kind not in valid_kinds:
            raise ValueError(f"Invalid seed_kind {seed_kind!r}")
        status = str(data.get("status") or StrategySpecSeedStatus.DRAFT.value)
        valid_statuses = {s.value for s in StrategySpecSeedStatus}
        if status not in valid_statuses:
            raise ValueError(f"Invalid status {status!r}")

        return cls(
            hypothesis=hypothesis,
            asset_class=tuple(str(x) for x in data.get("asset_class") or ()),
            market_scope=tuple(str(x) for x in data.get("market_scope") or ()),
            required_data=tuple(str(x) for x in data.get("required_data") or ()),
            confidence=confidence,
            seed_kind=seed_kind,
            status=status,
            holding_period=str(data["holding_period"]) if data.get("holding_period") is not None else None,
            backend_hint=str(data["backend_hint"]) if data.get("backend_hint") is not None else None,
            feature_hints=tuple(str(x) for x in data.get("feature_hints") or ()),
            label_hints=tuple(str(x) for x in data.get("label_hints") or ()),
            risk_notes=tuple(str(x) for x in data.get("risk_notes") or ()),
        )


@dataclass(frozen=True)
class TradeLessonExtractionPayload:
    """Structured trade lesson candidate payload."""

    scope: str
    proposed_change: str
    confidence: float
    review_state: str = "proposed"
    reflection_version: str = "v1"
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "proposed_change": self.proposed_change,
            "confidence": self.confidence,
            "review_state": self.review_state,
            "reflection_version": self.reflection_version,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TradeLessonExtractionPayload:
        proposed_change = str(data.get("proposed_change") or "").strip()
        if not proposed_change:
            raise ValueError("TradeLessonExtractionPayload requires non-empty proposed_change")
        scope = str(data.get("scope") or "strategy").strip()
        if not scope:
            raise ValueError("TradeLessonExtractionPayload requires non-empty scope")
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid confidence: {exc}") from exc
        if not (0.0 <= confidence <= 1.0):
            raise ValueError(f"Confidence {confidence} out of valid bounds [0.0, 1.0]")
        review_state = str(data.get("review_state") or "proposed")
        valid_review_states = {"proposed", "pending_review", "endorsed", "merged", "quarantined", "rejected", "expired"}
        if review_state not in valid_review_states:
            raise ValueError(f"Invalid review_state {review_state!r}")

        return cls(
            scope=scope,
            proposed_change=proposed_change,
            confidence=confidence,
            review_state=review_state,
            reflection_version=str(data.get("reflection_version") or "v1"),
            rationale=str(data.get("rationale") or ""),
        )


# ---------------------------------------------------------------------------
# Admission Decision & Checker
# ---------------------------------------------------------------------------


# Public, licensed external text (news, papers, books, community digests) is
# read for HYPOTHESIS_CARD extraction. Published figures such as "$3 billion"
# in that text describe companies and markets, not the operator's capital, so
# the capital-amount rule does not apply to it. Credentials, PII, private-note
# markers, raw transcripts and broker account references still deny.
_PUBLIC_EXTERNAL_SOURCE_TYPES = frozenset({"news", "paper", "social", "book"})
_SECRET_CLASSES = frozenset({"credential", "pii", "broker_ref", "private_marker"})


def _is_public_external_hypothesis(request: "SemanticExtractionRequest") -> bool:
    return (
        request.normalized_task_type() == ExtractionTaskType.HYPOTHESIS_CARD
        and str(request.source_type or "").strip().lower() in _PUBLIC_EXTERNAL_SOURCE_TYPES
    )


def _masked_preview(value: str, *, secret: bool) -> str:
    """Never echo a possible secret: secret classes keep 2 chars, others 12."""
    keep = 2 if secret else 12
    flat = " ".join(value.split())
    return flat[:keep] + ("\u2026" if len(flat) > keep else "")


def explain_redaction_matches(text: str, *, public_external_text: bool = False) -> list[dict[str, Any]]:
    """Every redaction rule match with what matched and whether it is a secret class."""
    out: list[dict[str, Any]] = []

    def add(category: str, rule: str, match: Any) -> None:
        secret = category in _SECRET_CLASSES
        matched = match.group(0) if hasattr(match, "group") else str(match)
        offset = match.start() if hasattr(match, "start") else text.find(matched)
        out.append({
            "finding": f"{category}:{rule}" if rule else category,
            "category": category,
            "rule": rule,
            "offset": offset,
            "length": len(matched),
            "preview": _masked_preview(matched, secret=secret),
            "secret_class": secret,
        })

    for marker in sorted(_PRIVATE_NOTE_MARKERS):
        if marker in text:
            add("private_marker", marker, marker)
    for pattern in _RAW_TRANSCRIPT_PATTERNS:
        found = pattern.search(text)
        if found:
            add("raw_transcript_prompt", "", found)
            break
    for category, patterns in (
        ("pii", _PII_PATTERNS),
        ("credential", _CREDENTIAL_PATTERNS),
        ("capital_amount", () if public_external_text else _CAPITAL_AMOUNT_PATTERNS),
        ("broker_ref", _BROKER_REF_PATTERNS),
    ):
        for name, pattern in patterns:
            found = pattern.search(text)
            if found:
                add(category, name, found)
    return out

@dataclass(frozen=True)
class AdmissionDecision:
    """Structured decision returned by pre-call admission checks."""

    admitted: bool
    denial_code: Optional[str] = None
    denial_reason: Optional[str] = None
    findings: Tuple[str, ...] = field(default_factory=tuple)
    # One entry per redaction match: rule, class, offset, length, masked
    # preview and whether it is a secret class (credential/PII/account).
    explanations: Tuple[Mapping[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "denial_code": self.denial_code,
            "denial_reason": self.denial_reason,
            "findings": list(self.findings),
            "explanations": [dict(item) for item in self.explanations],
        }


class SemanticExtractionAdmission:
    """Enforces source, redaction, tenant, license, and point-in-time admission.

    Must run BEFORE any model call. If admission fails, model dispatch is
    strictly prohibited (zero model turns).
    """

    PROHIBITED_LICENSES: frozenset[str] = frozenset({
        "prohibited",
        "restricted_commercial",
        "expired",
        "none",
        "unauthorized",
        "unlicensed",
        "proprietary_unlicensed",
    })

    PERMITTED_LICENSES: frozenset[str] = frozenset({
        "internal",
        "open",
        "vendor_research",
        "official_reference",
        "enterprise_research",
        "openalex",
        "mit",
        "apache-2.0",
        "cc-by-4.0",
        # Collector licence scopes (SD §8.2): added explicitly, one by one.
        "collector_public_web",
    })

    @classmethod
    def check(cls, request: SemanticExtractionRequest) -> AdmissionDecision:
        # 1. Source ID admission
        source_id = str(request.source_id or "").strip()
        if not source_id:
            return AdmissionDecision(
                admitted=False,
                denial_code="SOURCE_ID_REQUIRED",
                denial_reason="source_id is required for semantic extraction",
            )

        # 2. Tenant admission
        tenant_id = str(request.tenant_id or "").strip()
        if not tenant_id:
            return AdmissionDecision(
                admitted=False,
                denial_code="TENANT_REQUIRED",
                denial_reason="tenant_id is required for tenant-isolated semantic extraction",
            )
        if re.search(r"[\s/\\'\"]", tenant_id):
            return AdmissionDecision(
                admitted=False,
                denial_code="INVALID_TENANT_ID",
                denial_reason=f"tenant_id {tenant_id!r} contains invalid characters",
            )

        # 3. Source status admission
        status = str(request.source_status or "").strip().lower()
        if not status or status in ("rejected", "prohibited", "quarantined", "expired", "archived", "unverified", "unadmitted", "deleted"):
            return AdmissionDecision(
                admitted=False,
                denial_code="SOURCE_STATUS_REJECTED",
                denial_reason=f"source {request.source_id!r} has rejected or expired status {status!r}",
            )

        # 4. License scope admission
        license_scope = str(request.license_scope or "").strip().lower()
        if not license_scope or license_scope in cls.PROHIBITED_LICENSES or license_scope not in cls.PERMITTED_LICENSES:
            return AdmissionDecision(
                admitted=False,
                denial_code="LICENSE_SCOPE_PROHIBITED",
                denial_reason=f"license_scope {license_scope!r} is prohibited, unlicensed, or not permitted",
            )

        # 5. Point-in-time (as-of) admission
        as_of_dt: Optional[datetime] = None
        event_dt: Optional[datetime] = None
        if request.as_of:
            as_of_dt = _parse_iso(request.as_of)
            if as_of_dt is None:
                return AdmissionDecision(
                    admitted=False,
                    denial_code="MALFORMED_TIMESTAMP",
                    denial_reason=f"as_of timestamp {request.as_of!r} is not a valid ISO-8601 timestamp",
                )
        if request.event_time:
            event_dt = _parse_iso(request.event_time)
            if event_dt is None:
                return AdmissionDecision(
                    admitted=False,
                    denial_code="MALFORMED_TIMESTAMP",
                    denial_reason=f"event_time timestamp {request.event_time!r} is not a valid ISO-8601 timestamp",
                )
        if as_of_dt is not None and event_dt is not None:
            if event_dt > as_of_dt:
                return AdmissionDecision(
                    admitted=False,
                    denial_code="POINT_IN_TIME_VIOLATION",
                    denial_reason=(
                        f"event_time {request.event_time} is after as_of boundary {request.as_of} "
                        "(lookahead breach)"
                    ),
                )

        # 5. Redaction / sensitive data admission
        explanations = explain_redaction_matches(
            request.text or "",
            public_external_text=_is_public_external_hypothesis(request),
        )
        findings = list(dict.fromkeys(item["finding"] for item in explanations))
        if findings:
            return AdmissionDecision(
                admitted=False,
                denial_code="REDACTION_VIOLATION",
                denial_reason=f"text contains sensitive or unredacted information: {', '.join(findings)}",
                findings=tuple(findings),
                explanations=tuple(explanations),
            )

        return AdmissionDecision(admitted=True)


# ---------------------------------------------------------------------------
# Request & Result
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SemanticExtractionRequest:
    """Request object for typed semantic extraction."""

    source_id: str
    text: str
    task_type: ExtractionTaskType | str = ExtractionTaskType.COMPREHENSIVE
    tenant_id: str = "default_tenant"
    source_type: str = "internal_note"
    source_status: str = "raw"
    license_scope: str = "internal"
    event_time: Optional[str] = None
    as_of: Optional[str] = None
    visibility: Optional[str] = "internal"
    trace_id: Optional[str] = None
    operator_id: Optional[str] = None
    model_id: Optional[str] = None
    timeout_seconds: Optional[float] = _TARGET_P95_SECONDS
    max_retries: int = 1
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def normalized_task_type(self) -> ExtractionTaskType:
        if isinstance(self.task_type, ExtractionTaskType):
            return self.task_type
        try:
            return ExtractionTaskType(str(self.task_type).strip().lower())
        except ValueError:
            return ExtractionTaskType.COMPREHENSIVE


@dataclass(frozen=True)
class SemanticExtractionResult:
    """Auditable result of a semantic extraction request."""

    extraction_id: str
    source_id: str
    tenant_id: str
    task_type: str
    status: str  # "completed", "abstained", "failed"
    is_abstained: bool = False
    abstention_reason: Optional[str] = None
    intent: Optional[IntentExtractionPayload] = None
    strategy_seed: Optional[StrategySeedExtractionPayload] = None
    trade_lesson: Optional[TradeLessonExtractionPayload] = None
    supported_fields: Tuple[str, ...] = field(default_factory=tuple)
    source_spans: Tuple[SourceSpan, ...] = field(default_factory=tuple)
    missing_fields: Tuple[str, ...] = field(default_factory=tuple)
    schema_version: str = _SCHEMA_VERSION
    schema_id: str = ""
    model_identity: str = ""
    prompt_identity: str = ""
    config_digest: str = ""
    failure_code: Optional[str] = None
    failure_message: Optional[str] = None
    usage: Optional[Mapping[str, Any]] = None
    cost_usd: Optional[float] = None
    latency_ms: float = 0.0
    retry_count: int = 0
    created_at: str = field(default_factory=_utc_now)
    hypothesis_card: Optional[Mapping[str, Any]] = None
    unsent_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "extraction_id": self.extraction_id,
            "source_id": self.source_id,
            "tenant_id": self.tenant_id,
            "task_type": self.task_type,
            "status": self.status,
            "is_abstained": self.is_abstained,
            "abstention_reason": self.abstention_reason,
            "intent": self.intent.to_dict() if self.intent else None,
            "strategy_seed": self.strategy_seed.to_dict() if self.strategy_seed else None,
            "trade_lesson": self.trade_lesson.to_dict() if self.trade_lesson else None,
            "supported_fields": list(self.supported_fields),
            "source_spans": [span.to_dict() for span in self.source_spans],
            "missing_fields": list(self.missing_fields),
            "schema_version": self.schema_version,
            "schema_id": self.schema_id,
            "model_identity": self.model_identity,
            "prompt_identity": self.prompt_identity,
            "config_digest": self.config_digest,
            "failure_code": self.failure_code,
            "failure_message": self.failure_message,
            "usage": dict(self.usage) if self.usage is not None else None,
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "retry_count": self.retry_count,
            "created_at": self.created_at,
            "unsent_reason": self.unsent_reason,
            "hypothesis_card": dict(self.hypothesis_card) if self.hypothesis_card is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SemanticExtractionResult:
        intent_data = data.get("intent")
        seed_data = data.get("strategy_seed")
        lesson_data = data.get("trade_lesson")
        spans_data = data.get("source_spans") or []

        return cls(
            extraction_id=str(data.get("extraction_id") or str(uuid.uuid4())),
            source_id=str(data.get("source_id") or ""),
            tenant_id=str(data.get("tenant_id") or ""),
            task_type=str(data.get("task_type") or ExtractionTaskType.COMPREHENSIVE.value),
            status=str(data.get("status") or "completed"),
            is_abstained=bool(data.get("is_abstained", False)),
            abstention_reason=str(data["abstention_reason"]) if data.get("abstention_reason") else None,
            intent=IntentExtractionPayload.from_dict(intent_data) if intent_data else None,
            strategy_seed=StrategySeedExtractionPayload.from_dict(seed_data) if seed_data else None,
            trade_lesson=TradeLessonExtractionPayload.from_dict(lesson_data) if lesson_data else None,
            supported_fields=tuple(str(x) for x in data.get("supported_fields") or ()),
            source_spans=tuple(SourceSpan.from_dict(x) for x in spans_data),
            missing_fields=tuple(str(x) for x in data.get("missing_fields") or ()),
            schema_version=str(data.get("schema_version") or _SCHEMA_VERSION),
            schema_id=str(data.get("schema_id") or ""),
            model_identity=str(data.get("model_identity") or ""),
            prompt_identity=str(data.get("prompt_identity") or ""),
            config_digest=str(data.get("config_digest") or ""),
            failure_code=str(data["failure_code"]) if data.get("failure_code") else None,
            failure_message=str(data["failure_message"]) if data.get("failure_message") else None,
            usage=dict(data["usage"]) if data.get("usage") is not None else None,
            cost_usd=float(data["cost_usd"]) if data.get("cost_usd") is not None else None,
            latency_ms=float(data.get("latency_ms", 0.0)),
            retry_count=int(data.get("retry_count", 0)),
            created_at=str(data.get("created_at") or _utc_now()),
            unsent_reason=str(data["unsent_reason"]) if data.get("unsent_reason") else None,
            hypothesis_card=dict(data["hypothesis_card"]) if data.get("hypothesis_card") else None,
        )


# ---------------------------------------------------------------------------
# Strict Extraction Schema for structured extraction
# ---------------------------------------------------------------------------

def get_semantic_extraction_json_schema(task_type: ExtractionTaskType) -> dict[str, Any]:
    """Generates the strict JSON Schema for structured extraction validation."""
    if task_type == ExtractionTaskType.HYPOTHESIS_CARD:
        from services.source_ingestion.hypothesis_card import hypothesis_card_model_schema

        return hypothesis_card_model_schema()
    intent_schema = {
        "type": "object",
        "properties": {
            "primary_intent": {
                "type": "string",
                "enum": [i.value for i in InteractionPrimaryIntent],
            },
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "secondary_intents": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [i.value for i in InteractionPrimaryIntent],
                },
            },
            "requires_human_review": {"type": "boolean"},
            "archive_only": {"type": "boolean"},
            "matched_signals": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
        },
        "required": ["primary_intent", "confidence", "reason"],
        "additionalProperties": False,
    }

    seed_schema = {
        "type": "object",
        "properties": {
            "hypothesis": {"type": "string", "minLength": 1},
            "asset_class": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "market_scope": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "required_data": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "seed_kind": {
                "type": "string",
                "enum": [k.value for k in TrainerSeedKind],
            },
            "status": {
                "type": "string",
                "enum": [s.value for s in StrategySpecSeedStatus],
            },
            "holding_period": {"type": ["string", "null"]},
            "backend_hint": {"type": ["string", "null"]},
            "feature_hints": {"type": "array", "items": {"type": "string"}},
            "label_hints": {"type": "array", "items": {"type": "string"}},
            "risk_notes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["hypothesis", "asset_class", "market_scope", "required_data", "confidence"],
        "additionalProperties": False,
    }

    lesson_schema = {
        "type": "object",
        "properties": {
            "scope": {"type": "string", "minLength": 1},
            "proposed_change": {"type": "string", "minLength": 1},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "review_state": {
                "type": "string",
                "enum": ["proposed", "pending_review", "endorsed", "merged", "quarantined", "rejected", "expired"],
            },
            "reflection_version": {"type": "string"},
            "rationale": {"type": "string"},
        },
        "required": ["scope", "proposed_change", "confidence"],
        "additionalProperties": False,
    }

    span_schema = {
        "type": "object",
        "properties": {
            "field_name": {"type": "string"},
            "start_char": {"type": "integer", "minimum": 0},
            "end_char": {"type": "integer", "minimum": 0},
            "exact_text": {"type": "string"},
        },
        "required": ["field_name", "start_char", "end_char", "exact_text"],
        "additionalProperties": False,
    }

    properties: dict[str, Any] = {
        "is_abstained": {"type": "boolean"},
        "abstention_reason": {
            "type": ["string", "null"],
            "enum": [r.value for r in AbstentionReason] + [None],
        },
        "source_spans": {"type": "array", "items": span_schema},
    }
    required: list[str] = ["is_abstained", "source_spans"]

    then_clause: dict[str, Any] = {
        "properties": {
            "source_spans": {"minItems": 1},
        }
    }

    if task_type == ExtractionTaskType.INTENT:
        properties["intent"] = {"anyOf": [{"type": "null"}, intent_schema]}
        then_clause["required"] = ["intent"]
        then_clause["properties"]["intent"] = intent_schema
    elif task_type == ExtractionTaskType.STRATEGY_SEED:
        properties["strategy_seed"] = {"anyOf": [{"type": "null"}, seed_schema]}
        then_clause["required"] = ["strategy_seed"]
        then_clause["properties"]["strategy_seed"] = seed_schema
    elif task_type == ExtractionTaskType.TRADE_LESSON:
        properties["trade_lesson"] = {"anyOf": [{"type": "null"}, lesson_schema]}
        then_clause["required"] = ["trade_lesson"]
        then_clause["properties"]["trade_lesson"] = lesson_schema
    elif task_type == ExtractionTaskType.COMPREHENSIVE:
        properties["intent"] = {"anyOf": [{"type": "null"}, intent_schema]}
        properties["strategy_seed"] = {"anyOf": [{"type": "null"}, seed_schema]}
        properties["trade_lesson"] = {"anyOf": [{"type": "null"}, lesson_schema]}
        then_clause["anyOf"] = [
            {"required": ["intent"], "properties": {"intent": intent_schema}},
            {"required": ["strategy_seed"], "properties": {"strategy_seed": seed_schema}},
            {"required": ["trade_lesson"], "properties": {"trade_lesson": lesson_schema}},
        ]

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
        "allOf": [
            {
                "if": {
                    "properties": {"is_abstained": {"const": False}}
                },
                "then": then_clause,
                "else": {
                    "required": ["abstention_reason"],
                },
            }
        ],
    }


def compute_schema_id(schema: dict[str, Any]) -> str:
    serialized = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Deterministic Baseline Extractor
# ---------------------------------------------------------------------------

class DeterministicBaselineExtractor:
    """Deterministic, rule-based baseline extractor.

    Serves as the reference baseline for evaluation and fallback.
    Executes the existing production classifier unchanged.
    """

    BASELINE_MODEL_ID = "deterministic-baseline.v1"

    @classmethod
    def _find_spans(cls, text: str, field_name: str, query: str) -> list[SourceSpan]:
        spans: list[SourceSpan] = []
        if not query or not query.strip():
            return spans
        pos = 0
        text_lower = text.lower()
        q_lower = query.lower()
        while True:
            idx = text_lower.find(q_lower, pos)
            if idx == -1:
                break
            end = idx + len(query)
            spans.append(SourceSpan(
                field_name=field_name,
                start_char=idx,
                end_char=end,
                exact_text=text[idx:end],
            ))
            pos = end
            if len(spans) >= 3:  # limit to top 3 spans per field
                break
        return spans

    @classmethod
    def extract(cls, request: SemanticExtractionRequest) -> SemanticExtractionResult:
        start_time = datetime.now(timezone.utc)
        text = request.text.strip()
        task_type = request.normalized_task_type()

        # Check admission first
        admission = SemanticExtractionAdmission.check(request)
        if not admission.admitted:
            return SemanticExtractionResult(
                extraction_id=str(uuid.uuid4()),
                source_id=request.source_id,
                tenant_id=request.tenant_id,
                task_type=task_type.value,
                status="abstained",
                is_abstained=True,
                abstention_reason=AbstentionReason.ADMISSION_DENIED.value,
                failure_code=ExtractionFailureCode.ADMISSION_DENIED.value,
                failure_message=admission.denial_reason,
                model_identity=cls.BASELINE_MODEL_ID,
                prompt_identity=_DEFAULT_PROMPT_VERSION,
                schema_id=compute_schema_id(get_semantic_extraction_json_schema(task_type)),
            )

        if not text:
            return SemanticExtractionResult(
                extraction_id=str(uuid.uuid4()),
                source_id=request.source_id,
                tenant_id=request.tenant_id,
                task_type=task_type.value,
                status="abstained",
                is_abstained=True,
                abstention_reason=AbstentionReason.INSUFFICIENT_EVIDENCE.value,
                failure_code=ExtractionFailureCode.MISSING_SUPPORT.value,
                failure_message="Source text is empty.",
                model_identity=cls.BASELINE_MODEL_ID,
                prompt_identity=_DEFAULT_PROMPT_VERSION,
                schema_id=compute_schema_id(get_semantic_extraction_json_schema(task_type)),
            )

        spans: list[SourceSpan] = []
        supported_fields: list[str] = []
        missing_fields: list[str] = []

        intent_payload: Optional[IntentExtractionPayload] = None
        seed_payload: Optional[StrategySeedExtractionPayload] = None
        lesson_payload: Optional[TradeLessonExtractionPayload] = None

        # 1. Intent extraction via existing production classifier unchanged
        mock_record = InteractionSourceRecord(
            interaction_id=request.source_id,
            source_surface=InteractionSourceSurface.TRAINER.value if hasattr(InteractionSourceSurface, "TRAINER") else "trainer",
            actor_type="user",
            persona_refs=["persona-default"],
            session_id=f"session-{request.source_id}",
            raw_ref="evidence://source/deterministic-baseline",
            summary=text,
            evidence_refs=[
                {
                    "ref": "evidence://source/deterministic-baseline",
                    "kind": "raw_interaction",
                    "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                }
            ],
            visibility=InteractionVisibility.SHARED.value if hasattr(InteractionVisibility, "SHARED") else "shared",
            redaction_status=InteractionRedactionStatus.PASSED.value,
        )
        raw_intent = classify_interaction_intent(mock_record)

        primary_intent_val = raw_intent.primary_intent.value
        confidence_val = raw_intent.confidence
        matched_signals_list = list(raw_intent.matched_signals)
        secondary_intents_list = [x.value for x in raw_intent.secondary_intents]
        requires_human_review = raw_intent.requires_human_review
        archive_only = raw_intent.archive_only
        reason = raw_intent.reason

        if task_type in (ExtractionTaskType.INTENT, ExtractionTaskType.COMPREHENSIVE):
            intent_payload = IntentExtractionPayload(
                primary_intent=primary_intent_val,
                confidence=confidence_val,
                secondary_intents=tuple(secondary_intents_list),
                requires_human_review=requires_human_review,
                archive_only=archive_only,
                matched_signals=tuple(matched_signals_list),
                reason=reason,
            )

            # Find spans for matched signals / primary intent
            for sig in matched_signals_list:
                sig_clean = sig.split(":")[-1] if ":" in sig else sig
                found = cls._find_spans(text, "intent.primary_intent", sig_clean)
                spans.extend(found)

            if not any(s.field_name == "intent.primary_intent" for s in spans):
                for kw in ("策略", "strategy", "回測", "backtest", "套利", "arbitrage", "選股", "交易"):
                    found = cls._find_spans(text, "intent.primary_intent", kw)
                    if found:
                        spans.extend(found)
                        break

            if any(s.field_name == "intent.primary_intent" for s in spans):
                if "intent.primary_intent" not in supported_fields:
                    supported_fields.append("intent.primary_intent")
            else:
                missing_fields.append("intent.primary_intent")

        # 2. Strategy Spec Seed extraction via production StrategySpecSeedBuilder
        if task_type in (ExtractionTaskType.STRATEGY_SEED, ExtractionTaskType.COMPREHENSIVE):
            try:
                bundle = EvidenceBundle(
                    evidence_bundle_id=f"evb-{request.source_id}",
                    source_ids=[request.source_id],
                    evidence_item_ids=[f"evi-{request.source_id}"],
                    summary=text[:200],
                    citation_refs=[f"{request.source_id}#1"],
                    confidence=0.75,
                    license_scope="internal",
                    access_scope=["research"],
                    created_by=cls.BASELINE_MODEL_ID,
                )
                item = EvidenceItem(
                    evidence_item_id=f"evi-{request.source_id}",
                    source_id=request.source_id,
                    item_type="text_chunk",
                    content_ref=request.source_id,
                    citation_label=request.source_id,
                    body=text,
                    confidence=0.75,
                    access_scope=["research"],
                )
                record = SourceRecord(
                    source_id=request.source_id,
                    connector_id="deterministic_baseline",
                    source_type="internal_note",
                    title=text[:60],
                    content_ref=request.source_id,
                    metadata=dict(request.metadata or {}),
                )
                built_seed = StrategySpecSeedBuilder().build_seed(
                    bundle,
                    source_records=[record],
                    evidence_items=[item],
                )

                hypo_candidate = built_seed.hypothesis.strip()
                if hypo_candidate.startswith("Evidence suggests: "):
                    hypo_candidate = hypo_candidate[len("Evidence suggests: "):].strip()

                colon_parts = re.split(r"[:：\n]", text, maxsplit=1)
                prefix_candidate = colon_parts[0].strip() if colon_parts else ""
                if prefix_candidate and 4 <= len(prefix_candidate) <= 80:
                    hypo_candidate = prefix_candidate

                hypo_spans = cls._find_spans(text, "strategy_seed.hypothesis", hypo_candidate)
                if not hypo_spans and prefix_candidate:
                    hypo_spans = cls._find_spans(text, "strategy_seed.hypothesis", prefix_candidate)
                    if hypo_spans:
                        hypo_candidate = prefix_candidate

                # Normalize asset_class, market_scope, required_data from built_seed and text keywords
                inferred_ac: list[str] = []
                for ac in built_seed.asset_class:
                    if ac.lower() in ("equity", "equities", "stock"):
                        inferred_ac.append("equities")
                    elif ac != "unspecified":
                        inferred_ac.append(ac.lower())
                lowered_text = text.lower()
                if ("期" in lowered_text or "futures" in lowered_text) and "futures" not in inferred_ac:
                    inferred_ac.append("futures")
                if ("選擇權" in lowered_text or "option" in lowered_text) and "options" not in inferred_ac:
                    inferred_ac.append("options")
                if ("加密" in lowered_text or "比特幣" in lowered_text or "crypto" in lowered_text) and "crypto" not in inferred_ac:
                    inferred_ac.append("crypto")
                if ("股" in lowered_text or "stock" in lowered_text or "equity" in lowered_text) and "equities" not in inferred_ac:
                    inferred_ac.append("equities")
                if not inferred_ac:
                    inferred_ac = ["equities"]

                inferred_ms: list[str] = []
                for ms in built_seed.market_scope:
                    if ms.lower() in ("taiwan", "twse", "tpex", "tw"):
                        inferred_ms.append("tw")
                    elif ms.lower() in ("us", "s&p"):
                        inferred_ms.append("us")
                    elif ms.lower() in ("global",):
                        inferred_ms.append("global")
                    elif ms != "unspecified":
                        inferred_ms.append(ms.lower())
                if ("台" in lowered_text or "taiwan" in lowered_text or "twse" in lowered_text or "tpex" in lowered_text) and "tw" not in inferred_ms:
                    inferred_ms.append("tw")
                if ("美" in lowered_text or "us" in lowered_text or "s&p" in lowered_text) and "us" not in inferred_ms:
                    inferred_ms.append("us")
                if ("全球" in lowered_text or "global" in lowered_text) and "global" not in inferred_ms:
                    inferred_ms.append("global")
                if not inferred_ms:
                    inferred_ms = ["tw"]

                inferred_rd: list[str] = []
                for rd in built_seed.required_data:
                    if "ohlcv" in rd.lower():
                        inferred_rd.append("ohlcv")
                    elif rd != "governed source evidence":
                        inferred_rd.append(rd.lower())
                if any(k in lowered_text for k in ("k", "價量", "ohlcv", "成交量", "行情", "tick", "線", "報價")) and "ohlcv" not in inferred_rd:
                    inferred_rd.append("ohlcv")
                if any(k in lowered_text for k in ("財報", "營收", "fundamental", "殖利率", "本益比")) and "fundamental" not in inferred_rd:
                    inferred_rd.append("fundamental")
                if any(k in lowered_text for k in ("盤口", "委託簿", "orderbook", "l2")) and "orderbook" not in inferred_rd:
                    inferred_rd.append("orderbook")
                if any(k in lowered_text for k in ("籌碼", "融資", "sentiment", "散戶", "alternative")) and "alternative" not in inferred_rd:
                    inferred_rd.append("alternative")
                if any(k in lowered_text for k in ("總體", "總經", "利率", "cpi", "macro", "聯準會")) and "macro" not in inferred_rd:
                    inferred_rd.append("macro")
                if not inferred_rd:
                    inferred_rd = ["ohlcv"]

                seed_payload = StrategySeedExtractionPayload(
                    hypothesis=hypo_candidate,
                    asset_class=tuple(inferred_ac),
                    market_scope=tuple(inferred_ms),
                    holding_period=built_seed.holding_period,
                    required_data=tuple(inferred_rd),
                    backend_hint=built_seed.backend_hint,
                    feature_hints=tuple(built_seed.feature_hints),
                    label_hints=tuple(built_seed.label_hints),
                    risk_notes=tuple(built_seed.risk_notes),
                    confidence=built_seed.confidence,
                    status=built_seed.status.value if hasattr(built_seed.status, "value") else str(built_seed.status),
                )

                if hypo_spans:
                    spans.extend(hypo_spans)
                    if "strategy_seed.hypothesis" not in supported_fields:
                        supported_fields.append("strategy_seed.hypothesis")
                else:
                    missing_fields.append("strategy_seed.hypothesis")

                # Spans for asset_class, market_scope, required_data
                for kw in ("期貨", "台指期", "futures", "選擇權", "options", "比特幣", "crypto", "股票", "equities", "equity"):
                    if kw in text:
                        spans.extend(cls._find_spans(text, "strategy_seed.asset_class", kw))
                if any(s.field_name == "strategy_seed.asset_class" for s in spans):
                    if "strategy_seed.asset_class" not in supported_fields:
                        supported_fields.append("strategy_seed.asset_class")

                for kw in ("台股", "台灣", "Taiwan", "TWSE", "美股", "美", "US", "S&P", "全球", "global"):
                    if kw in text:
                        spans.extend(cls._find_spans(text, "strategy_seed.market_scope", kw))
                if any(s.field_name == "strategy_seed.market_scope" for s in spans):
                    if "strategy_seed.market_scope" not in supported_fields:
                        supported_fields.append("strategy_seed.market_scope")

                for kw in ("日K", "價量", "OHLCV", "ohlcv", "報價", "成交量", "財報", "fundamental", "盤口", "orderbook", "L2", "籌碼", "融資", "總體", "macro"):
                    if kw in text:
                        spans.extend(cls._find_spans(text, "strategy_seed.required_data", kw))
                if any(s.field_name == "strategy_seed.required_data" for s in spans):
                    if "strategy_seed.required_data" not in supported_fields:
                        supported_fields.append("strategy_seed.required_data")
            except Exception:
                missing_fields.append("strategy_seed.hypothesis")

        # 3. Trade Lesson extraction
        if task_type in (ExtractionTaskType.TRADE_LESSON, ExtractionTaskType.COMPREHENSIVE):
            lesson_markers = [
                ("教訓", "review"),
                ("檢討", "execution"),
                ("優化", "strategy_spec"),
                ("調整", "execution"),
                ("lesson", "review"),
                ("proposed change", "execution"),
            ]
            matched_lesson_marker = None
            for marker, scope_name in lesson_markers:
                if marker in text:
                    matched_lesson_marker = (marker, scope_name)
                    break

            if matched_lesson_marker or primary_intent_val == "trade_lesson":
                scope_val = matched_lesson_marker[1] if matched_lesson_marker else "execution"
                sentences = re.split(r"[。！？\n.!?]", text)
                change_sent = ""
                for s in sentences:
                    s_clean = s.strip()
                    if any(kw in s_clean for kw in ("改", "停損", "調整", "優化", "change", "improve", "adjust", "reduce", "increase")):
                        change_sent = s_clean
                        break
                if not change_sent and sentences:
                    change_sent = sentences[0].strip()

                if change_sent and len(change_sent) >= 3:
                    lesson_spans = cls._find_spans(text, "trade_lesson.proposed_change", change_sent)
                    if not lesson_spans and matched_lesson_marker:
                        lesson_spans = cls._find_spans(text, "trade_lesson.proposed_change", matched_lesson_marker[0])
                        if lesson_spans:
                            change_sent = matched_lesson_marker[0]
                    lesson_payload = TradeLessonExtractionPayload(
                        scope=scope_val,
                        proposed_change=change_sent,
                        confidence=0.70,
                    )
                    if lesson_spans:
                        spans.extend(lesson_spans)
                        if "trade_lesson.proposed_change" not in supported_fields:
                            supported_fields.append("trade_lesson.proposed_change")
                    else:
                        missing_fields.append("trade_lesson.proposed_change")
                else:
                    missing_fields.append("trade_lesson.proposed_change")
            elif task_type == ExtractionTaskType.TRADE_LESSON:
                missing_fields.append("trade_lesson.proposed_change")

        # Determine abstention
        is_abstained = False
        abstention_reason: Optional[str] = None
        if task_type == ExtractionTaskType.STRATEGY_SEED:
            if seed_payload is None:
                is_abstained = True
                abstention_reason = AbstentionReason.INSUFFICIENT_EVIDENCE.value
        elif task_type == ExtractionTaskType.TRADE_LESSON:
            if lesson_payload is None:
                is_abstained = True
                abstention_reason = AbstentionReason.INSUFFICIENT_EVIDENCE.value
        elif task_type == ExtractionTaskType.INTENT:
            if primary_intent_val == InteractionPrimaryIntent.NON_STRATEGY.value:
                is_abstained = True
                abstention_reason = AbstentionReason.INSUFFICIENT_EVIDENCE.value
            elif confidence_val < _LOW_CONFIDENCE_THRESHOLD:
                is_abstained = True
                abstention_reason = AbstentionReason.CONFIDENCE_BELOW_THRESHOLD.value
            elif requires_human_review:
                is_abstained = True
                abstention_reason = AbstentionReason.AMBIGUOUS_INTENT.value
        elif task_type == ExtractionTaskType.COMPREHENSIVE:
            if primary_intent_val == InteractionPrimaryIntent.NON_STRATEGY.value and seed_payload is None and lesson_payload is None:
                is_abstained = True
                abstention_reason = AbstentionReason.INSUFFICIENT_EVIDENCE.value
            elif requires_human_review and seed_payload is None and lesson_payload is None:
                is_abstained = True
                abstention_reason = AbstentionReason.AMBIGUOUS_INTENT.value

        end_time = datetime.now(timezone.utc)
        latency_ms = (end_time - start_time).total_seconds() * 1000.0

        schema = get_semantic_extraction_json_schema(task_type)
        schema_id = compute_schema_id(schema)

        return SemanticExtractionResult(
            extraction_id=str(uuid.uuid4()),
            source_id=request.source_id,
            tenant_id=request.tenant_id,
            task_type=task_type.value,
            status="abstained" if is_abstained else "completed",
            is_abstained=is_abstained,
            abstention_reason=abstention_reason,
            intent=intent_payload,
            strategy_seed=seed_payload,
            trade_lesson=lesson_payload,
            supported_fields=tuple(supported_fields),
            source_spans=tuple(spans),
            missing_fields=tuple(missing_fields),
            schema_version=_SCHEMA_VERSION,
            schema_id=schema_id,
            model_identity=cls.BASELINE_MODEL_ID,
            prompt_identity=_DEFAULT_PROMPT_VERSION,
            config_digest=hashlib.sha256(b"deterministic").hexdigest()[:16],
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            cost_usd=0.0,
            latency_ms=latency_ms,
            retry_count=0,
        )
