"""Data models for Agora live widget data adapters and allowlisted query contract."""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


class WidgetDataStatus(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"


class WidgetUnavailableReason(str, Enum):
    UNWIRED_WIDGET_TYPE = "UNWIRED_WIDGET_TYPE"
    STALE_DATA = "STALE_DATA"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    TENANT_MISMATCH = "TENANT_MISMATCH"
    FILTERED_CUTOFF = "FILTERED_CUTOFF"
    DATA_MISSING = "DATA_MISSING"
    LIVE_PROFILE_NO_FIXTURES = "LIVE_PROFILE_NO_FIXTURES"
    # factor_series (SD_FREEZE_DATA_FACTOR §4.3.8)
    RULE_NOT_FOUND = "RULE_NOT_FOUND"
    RULE_DIGEST_MISMATCH = "RULE_DIGEST_MISMATCH"
    DATASET_NOT_ENTITLED = "DATASET_NOT_ENTITLED"
    DATASET_UNAVAILABLE = "DATASET_UNAVAILABLE"
    WINDOW_TOO_LARGE = "WINDOW_TOO_LARGE"
    INVALID_RULE = "INVALID_RULE"
    INVALID_REQUEST = "INVALID_REQUEST"
    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    PIT_VIOLATION = "PIT_VIOLATION"
    RATE_LIMITED = "RATE_LIMITED"
    COST_CAP_EXCEEDED = "COST_CAP_EXCEEDED"
    # Data V2 (SD_FREEZE_DATA_FACTOR §2)
    SOURCE_NOT_SUPPORTED = "SOURCE_NOT_SUPPORTED"
    REGISTRY_PIN_INVALID = "REGISTRY_PIN_INVALID"
    # Owner cannot reproduce state as of the requested historical cutoff (fail closed).
    HISTORICAL_CUTOFF_UNSUPPORTED = "HISTORICAL_CUTOFF_UNSUPPORTED"


class WidgetLineageRef(BaseModel):
    model_config = {"extra": "forbid"}

    source_name: str = Field(min_length=1)
    record_count: int = Field(ge=0)
    point_in_time: str = Field(min_length=1)
    query_hash: str = Field(min_length=1)
    pipeline_version: str = "v1"


class WidgetDataQueryRequest(BaseModel):
    model_config = {"extra": "forbid"}

    tenant_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    widget_type: str = Field(min_length=1)
    cutoff: Optional[str] = None
    params: Dict[str, Any] = Field(default_factory=dict)
    # Set only by the v2 dispatcher (never accepted from a legacy body: see
    # ``TradingDataService.query_widget_data`` / router legacy-key check).
    data_source_id: Optional[str] = None


class WidgetDataQueryResponse(BaseModel):
    model_config = {"extra": "forbid"}

    widget_type: str = Field(min_length=1)
    status: Literal["ok", "degraded", "unavailable", "denied"]
    source: str = Field(min_length=1)
    as_of: str = Field(min_length=1)
    cutoff: str = Field(min_length=1)
    lineage: List[WidgetLineageRef] = Field(default_factory=list)
    data: Any = Field(default_factory=dict)
    unavailable_reason: Optional[str] = None


class TradingSourceQueryV2(BaseModel):
    """Closed ordinary-source query (data_v2.schema.json TradingSourceQueryV2)."""

    model_config = {"extra": "forbid"}

    strategy_id: Optional[str] = Field(default=None, min_length=1)
    limit: Optional[int] = Field(default=None, ge=1, le=10000)


_UTC_INSTANT = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z$"


class FactorWindowV2(BaseModel):
    """Closed {start,end} window (data_v2.schema.json FactorSeriesQueryV2.window)."""

    model_config = {"extra": "forbid"}

    start: str = Field(pattern=_UTC_INSTANT)
    end: str = Field(pattern=_UTC_INSTANT)


class FactorSeriesQueryV2(BaseModel):
    model_config = {"extra": "forbid"}

    rule_ref: str = Field(min_length=1)
    rule_digest: str = Field(min_length=1)
    evaluator_semantics_version: Literal["factor_rule_eval.v2"]
    dataset_ref: str = Field(min_length=1)
    instrument: str = Field(min_length=1)
    frequency: Literal["1d", "1m", "5m", "15m", "30m", "60m"]
    window: FactorWindowV2


class WidgetDataQueryRequestV2(BaseModel):
    """Canonical Data V2 command; tenant/user always derive from authenticated scope."""

    model_config = {"extra": "forbid"}

    request_version: Literal["2.0"]
    widget_type: str = Field(min_length=1)
    data_source_id: str = Field(min_length=1)
    query: Dict[str, Any]
    registry_version: str = Field(pattern=r"^widget_registry\.v[1-9][0-9]*$")
    registry_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    cutoff: Optional[str] = None
