"""Decision case file composer (SD-MEMORY-KNOWLEDGE-INTEGRATION M3).

A library of the knowledge plane, not a service and not a store.  Given one
decision subject it returns a bounded, cited case file with four groups:

* ``facts``            structured facts read from OWNER APIs only (registry,
                       research backtest/gate verdicts, strategy pool, member
                       virtual books).  Never read from the search index.
* ``similar_history``  retired/rejected/removed strategies and negative memory.
* ``lessons``          memory retrieved with a query and tag filters built from
                       the subject, scoped to what the caller may read.
* ``evidence``         excerpts through the governed search gateway.

The caller persists the returned dict in its own decision record.  Execution
never reads it.  A missing owner is recorded as an unavailable group/source
with a reason; nothing is invented or silently skipped.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from services.service_token_file import configured_service_token

SCHEMA_VERSION = "decision_case_file.v1"
GROUPS = ("facts", "similar_history", "lessons", "evidence")
DECISION_TYPES = frozenset({
    "trial_admission", "member_removal", "weight_change",
    "evolution_proposal", "research_demand", "consult",
})
_NEEDS_MEMBER_REFS = DECISION_TYPES - {"research_demand", "consult"}
_COMMITTEE_SCOPE = "persona_and_committee"
_PRIVATE_SCOPE = "persona_private"


class CaseFileError(ValueError):
    """Fail-closed: the subject cannot yield a valid case file."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class Budgets:
    # Coordinator starting values (policy proposals, not operator decisions).
    max_items_per_group: int = 8
    max_excerpt_chars: int = 400
    max_total_chars: int = 12000


@dataclass(frozen=True)
class Subject:
    decision_type: str
    persona_id: str
    tenant_id: str
    strategy_family: str
    underlyings: tuple = ()
    instrument_class: str = ""
    member_artifact_refs: tuple = ()
    backtest_run_refs: tuple = ()
    persona_capital_binding_id: str = ""
    regime_tag: str = ""
    strategy_families: tuple = ()
    missing_datasets: tuple = ()
    # The actual question being decided (e.g. a meeting topic). Used only to
    # build the Search evidence query; "" keeps every existing consumer's query.
    question: str = ""


MAX_QUESTION_CHARS = 500


@dataclass(frozen=True)
class Caller:
    actor_id: str
    actor_roles: tuple
    session_id: str
    persona_id: str = ""  # the persona the caller IS; "" for operators/services
    # Durable id of the caller-owned event that triggered this decision (OODA
    # packet, meeting, consult request, research demand, evolution decision).
    # Forwarded to Search as query-log attribution only; never part of the case
    # file body or digest. "" or an invalid ref is logged as missing by Search.
    source_event_id: str = ""


@dataclass(frozen=True)
class OwnerEndpoint:
    base_url: str
    token: str = ""


@dataclass(frozen=True)
class Owners:
    registry: Optional[OwnerEndpoint] = None
    research: Optional[OwnerEndpoint] = None
    pool: Optional[OwnerEndpoint] = None
    telemetry: Optional[OwnerEndpoint] = None
    memory: Optional[OwnerEndpoint] = None
    search: Optional[OwnerEndpoint] = None

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *,
                 token_keys: Optional[Mapping[str, str]] = None) -> "Owners":
        """Owner endpoints from deployment env.

        ``token_keys`` lets one caller name its own issued credential for an owner
        (e.g. ``{"research": "CONSULTATION_CASE_FILE_RESEARCH_READ_TOKEN"}``).  When
        that credential is configured (``<KEY>`` or ``<KEY>_FILE``) it is the only
        one used for that owner; when it is not configured at all the shared
        default key applies.  A configured but unreadable file yields no
        credential (fail closed), never the shared default.
        """
        env = os.environ if env is None else env
        overrides = dict(token_keys or {})

        def ep(url_key: str, token_key: str, owner: str = "") -> Optional[OwnerEndpoint]:
            url = (env.get(url_key) or "").strip()
            if not url:
                return None
            own_key = overrides.get(owner)
            if own_key and ((env.get(own_key) or "").strip() or (env.get(own_key + "_FILE") or "").strip()):
                token_key = own_key
            try:  # honours <TOKEN>_FILE (rotating issued principal); unreadable file => no credential
                token = configured_service_token(token_key, env)
            except RuntimeError:
                token = ""
            return OwnerEndpoint(url.rstrip("/"), token)

        return cls(
            registry=ep("PANTHEON_REGISTRY_API_URL", "PANTHEON_REGISTRY_SERVICE_TOKEN", "registry"),
            research=ep("PANTHEON_RESEARCH_API_URL", "PANTHEON_RESEARCH_SERVICE_TOKEN", "research"),
            pool=ep("PANTHEON_PERSONA_API_URL", "PANTHEON_PERSONA_SERVICE_TOKEN", "pool"),
            telemetry=ep("PANTHEON_TELEMETRY_API_URL", "PANTHEON_TELEMETRY_SERVICE_TOKEN", "telemetry"),
            memory=ep("PANTHEON_MEMORY_API_URL", "PANTHEON_MEMORY_SERVICE_TOKEN", "memory"),
            search=ep("PANTHEON_SEARCH_API_URL", "PANTHEON_SEARCH_SERVICE_TOKEN", "search"),
        )


class OwnerUnavailable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def http_json(endpoint: Optional[OwnerEndpoint], path: str, *, tenant_id: str,
              method: str = "GET", body: Optional[dict] = None,
              params: Optional[Sequence[tuple]] = None, timeout: float = 15.0) -> Any:
    """One fixed-owner JSON call.  URLs are never caller- or model-selected."""
    if endpoint is None or not endpoint.base_url:
        raise OwnerUnavailable("owner_unconfigured")
    url = endpoint.base_url + path
    if params:
        url += "?" + urllib.parse.urlencode(list(params))
    headers = {"X-Tenant-Id": tenant_id, "Accept": "application/json"}
    if endpoint.token:
        headers["Authorization"] = f"Bearer {endpoint.token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
            d = payload.get("detail", payload) if isinstance(payload, dict) else payload
            detail = d.get("error") or d.get("reason") or "" if isinstance(d, dict) else str(d)
        except Exception:
            pass
        raise OwnerUnavailable(f"http_{exc.code}" + (f":{str(detail)[:80]}" if detail else "")) from exc
    except (OSError, ValueError) as exc:
        if _is_timeout(exc):  # bounded by ``timeout``; name it instead of a generic transport error
            raise OwnerUnavailable(f"owner_timeout:{timeout:g}s") from exc
        raise OwnerUnavailable(f"owner_unreachable:{type(exc).__name__}") from exc


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):  # socket.timeout is TimeoutError on py>=3.10
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError)


SEARCH_TIMEOUT_ENV = "PANTHEON_CASE_FILE_SEARCH_TIMEOUT_SECONDS"
SEARCH_TIMEOUT_DEFAULT = 8.0
SEARCH_TIMEOUT_BOUNDS = (1.0, 15.0)


def search_timeout_seconds(env: Optional[Mapping[str, str]] = None) -> float:
    """Upper bound for one governed-search call while composing a case file.

    The search gateway is one of four sources; a slow gateway must not hold the
    whole composition (and the consultation lease) for the generic owner timeout.
    """
    env = os.environ if env is None else env
    try:
        value = float((env.get(SEARCH_TIMEOUT_ENV) or "").strip() or SEARCH_TIMEOUT_DEFAULT)
    except ValueError:
        value = SEARCH_TIMEOUT_DEFAULT
    if value != value:  # NaN
        value = SEARCH_TIMEOUT_DEFAULT
    return min(max(value, SEARCH_TIMEOUT_BOUNDS[0]), SEARCH_TIMEOUT_BOUNDS[1])


# One retry, and only for a transient timeout of the evidence query.  Search writes a query-log row for
# every query it serves, so an attempt whose response was lost may leave its own row under the same request_id.
SEARCH_QUERY_MAX_ATTEMPTS = 2
SEARCH_RETRY_BACKOFF_SECONDS = 0.25
# A research demand is composed inside callers that wait 10 s (meeting output dispatch) or 15 s (the Persona
# cycle's owner call), so its retry may only use what is left of this budget, counted from the start of
# the composition; the rest of the shorter wait is for transit, saving the demand and answering.
RESEARCH_DEMAND_SEARCH_BUDGET_SECONDS = 8.0


def _is_search_timeout(reason: str) -> bool:
    return reason.startswith("owner_timeout:") or reason == "http_504:search_timeout"


def _search_query(endpoint: Optional[OwnerEndpoint], *, tenant_id: str, body: dict,
                  sleep: Callable[[float], None], deadline: Optional[float],
                  clock: Callable[[], float]) -> Any:
    """POST the identical evidence query, at most twice; the last failure is the one reported.

    With a ``deadline`` the retry waits no longer than the time left before it, and is skipped when
    less than the minimum Search timeout would remain."""
    timeout = search_timeout_seconds()
    for attempt in range(1, SEARCH_QUERY_MAX_ATTEMPTS + 1):
        try:
            return http_json(endpoint, "/api/search/v2/query", tenant_id=tenant_id,
                             method="POST", body=body, timeout=timeout)
        except OwnerUnavailable as exc:
            if attempt == SEARCH_QUERY_MAX_ATTEMPTS or not _is_search_timeout(exc.reason):
                raise
            if deadline is not None:
                left = math.floor((deadline - clock() - SEARCH_RETRY_BACKOFF_SECONDS) * 10) / 10
                if left < SEARCH_TIMEOUT_BOUNDS[0]:
                    raise
                timeout = min(timeout, left)
            sleep(SEARCH_RETRY_BACKOFF_SECONDS)


def _clip(text: Any, limit: int) -> str:
    s = text if isinstance(text, str) else json.dumps(text, sort_keys=True, default=str, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: max(0, limit - 1)] + "…"


def _clip_for_json(text: Any, limit: int) -> Optional[str]:
    if limit < 2:
        return None
    s = text if isinstance(text, str) else json.dumps(text, sort_keys=True, default=str, ensure_ascii=False)
    s = " ".join(s.split())
    if len(json.dumps(s, sort_keys=True, default=str)) <= limit:
        return s
    if not s or len(json.dumps(s[:1] + "…", sort_keys=True, default=str)) > limit:
        return None
    lo, hi = 1, min(len(s), limit)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(json.dumps(s[:mid] + "…", sort_keys=True, default=str)) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo] + "…"


def _bound_subject_value(val: Any, limit: int, max_items: int, depth: int = 0) -> Any:
    if val is None or limit < 1:
        return None
    if isinstance(val, (int, float, bool)):
        return val if len(json.dumps(val, sort_keys=True, default=str)) <= limit else _clip_for_json(str(val), limit)
    if isinstance(val, str) or depth >= 3:
        return _clip_for_json(val if isinstance(val, str) else str(val), limit)
    if isinstance(val, (list, tuple)):
        if len(json.dumps([], sort_keys=True, default=str)) > limit:
            return None
        out_list: list[Any] = []
        for x in list(val)[:max_items]:
            if x is None:
                continue
            overhead = len(json.dumps([*out_list, None], sort_keys=True, default=str)) - 4
            avail = limit - overhead
            if avail < 1:
                break
            nx = _bound_subject_value(x, avail, max_items, depth + 1)
            if nx is None:
                continue
            if len(json.dumps([*out_list, nx], sort_keys=True, default=str)) <= limit:
                out_list.append(nx)
        if val and not out_list:
            return None
        return out_list
    if isinstance(val, Mapping):
        if len(json.dumps({}, sort_keys=True, default=str)) > limit:
            return None
        nested: dict[str, Any] = {}
        key_limit = min(64, max(14, limit // 2))
        for mk, mv in val.items():
            if mv is None:
                continue
            nk = _clip_for_json(str(mk), key_limit)
            if not nk or nk in nested:
                continue
            overhead = len(json.dumps({**nested, nk: None}, sort_keys=True, default=str)) - 4
            avail = limit - overhead
            if avail < 1:
                continue
            nv = _bound_subject_value(mv, avail, max_items, depth + 1)
            if nv is None:
                continue
            cand = {**nested, nk: nv}
            if len(json.dumps(cand, sort_keys=True, default=str)) <= limit:
                nested = cand
        if val and not nested:
            return None
        return nested
    return _clip_for_json(str(val), limit)


def _bound_subject_fields(subject_fields: Any, budgets: Budgets) -> dict[str, Any]:
    if not isinstance(subject_fields, Mapping) or not subject_fields:
        return {}
    limit = max(2, int(budgets.max_excerpt_chars))
    res = _bound_subject_value(subject_fields, limit, budgets.max_items_per_group, depth=0)
    return res if isinstance(res, dict) and len(json.dumps(res, sort_keys=True, default=str)) <= limit else {}


def _item_char_size(item: Mapping[str, Any]) -> int:
    excerpt_len = len(str(item.get("excerpt") or ""))
    sf = item.get("subject_fields")
    sf_json = json.dumps(sf if sf is not None else {}, sort_keys=True, default=str)
    return excerpt_len + len(sf_json)


def _item(group: str, kind: str, owner: str, source_id: str, excerpt: Any, *,
          score: Optional[float], mode: str, budgets: Budgets,
          subject_fields: Optional[dict] = None, **extra: Any) -> dict:
    return {
        "item_id": f"{group}:{kind}:{source_id}",
        "group": group, "kind": kind, "source_owner": owner, "source_id": str(source_id),
        "excerpt": _clip(excerpt, budgets.max_excerpt_chars),
        "retrieval_score": score, "retrieval_mode": mode,
        "subject_fields": _bound_subject_fields(subject_fields, budgets), **extra,
    }


class _Group:
    def __init__(self, name: str):
        self.name, self.items, self.unavailable, self.truncated = name, [], [], False
        self.search = None  # the bounded Search request actually sent (question-driven queries only)
        self.reason = ""  # fixed reason for an empty group, including no_question
        self.question: Optional[dict] = None  # evidence only: the typed question the request was built from
        self.known_underlyings: list = []  # facts only: codes read from registry entries
        self.known_mechanisms: list = []  # facts only: strategy logic kinds read from registry entries

    def missing(self, owner: str, reason: str) -> None:
        self.unavailable.append({"owner": owner, "reason": reason})

    def render(self, budgets: Budgets, with_search: bool = False) -> dict:
        items = self.items[: budgets.max_items_per_group]
        truncated = self.truncated or len(self.items) > len(items)
        if self.unavailable and not items:
            status = "unavailable"
        elif self.unavailable:
            status = "partial"
        else:
            status = "ok" if items else "empty"
        out = {"status": status, "items": items, "truncated": truncated,
               "unavailable": list(self.unavailable)}
        if status == "unavailable":
            out["reason"] = "; ".join(f"{u['owner']}:{u['reason']}" for u in self.unavailable)
        elif status == "empty" and self.reason:
            out["reason"] = self.reason
        if self.question:
            out["question"] = self.question
        if with_search and self.search:
            out.update(self.search)
        return out


def _validate(subject: Subject, caller: Caller) -> None:
    if subject.decision_type not in DECISION_TYPES:
        raise CaseFileError("unknown_decision_type", subject.decision_type)
    for name in ("persona_id", "tenant_id", "strategy_family"):
        if not str(getattr(subject, name) or "").strip():
            raise CaseFileError("subject_field_missing", name)
    if subject.decision_type in _NEEDS_MEMBER_REFS and not subject.member_artifact_refs:
        raise CaseFileError("subject_field_missing", "member_artifact_refs")
    if not (caller.actor_id and caller.session_id and caller.actor_roles):
        raise CaseFileError("caller_context_missing", "actor_id/actor_roles/session_id")


def lesson_query(subject: Subject) -> tuple:
    """Query text and tag filters built from the decision content (no fixed query)."""
    families = tuple(dict.fromkeys((subject.strategy_family, *subject.strategy_families)))
    terms = [*families, *subject.underlyings, *subject.missing_datasets, subject.instrument_class,
             subject.decision_type.replace("_", " "), subject.regime_tag]
    tags = [*(f"family:{f}" for f in families), f"decision:{subject.decision_type}"]
    tags += [f"dataset:{d}" for d in subject.missing_datasets]
    tags += [f"underlying:{u}" for u in subject.underlyings]
    if subject.instrument_class:
        tags.append(f"instrument:{subject.instrument_class}")
    if subject.regime_tag:
        tags.append(f"regime:{subject.regime_tag}")
    return " ".join(t for t in terms if t), tags


QUESTION_VERSION = "evidence_question.v1"
NO_QUESTION_REASON = "no_question"
_MAX_QUESTION_UNDERLYINGS = 4
_MAX_KEYWORD_TERMS = 8
_MECHANISM_FILLER = frozenset({"close", "to", "of", "and", "the", "on", "by", "based", "for", "in", "a"})
_SECURITY_VOCABULARY = Path(__file__).resolve().parents[1] / "source_ingestion" / "l2_relevance_vocabulary.json"
_CODE_RE = re.compile(r"^(?:[0-9]{4,6}[A-Z]?|[A-Z]{1,5})$")
# Internal identifiers that must never reach a Search query: persona/strategy/artifact/meeting/run ids, ISO weeks,
# meeting type codes, snake_case names (families, dataset keys), long hex/uuid fragments.
INTERNAL_ID_PATTERNS = (
    re.compile(r"(?i)\b[a-z][a-z0-9]*(?:-[a-z0-9]+)*-[0-9a-f]{8,}[a-z0-9-]*\b"),
    re.compile(r"(?i)\b(?:persona|strategy|artifact|meeting|casefile|backtest|demand|packet|decision|run|pcb)[-_:][\w:-]{3,}"),
    re.compile(r"(?i)\b\d{4}-?W\d{2}\b"),
    re.compile(r"\bMT-\d\b"),
    re.compile(r"\b[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+\b"),
    re.compile(r"(?i)\b[0-9a-f]{12,}\b"),
)
# ASCII-bounded counterparts for scrubbing so CJK characters adjacent to an internal id are preserved.
_SCRUB_ID_PATTERNS = (
    re.compile(r"(?i)(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:-[a-z0-9]+)*-[0-9a-f]{8,}[a-z0-9-]*(?![A-Za-z0-9_])"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])(?:persona|strategy|artifact|meeting|casefile|backtest|demand|packet|decision|run|pcb)[-_:][A-Za-z0-9_:-]{3,}(?![A-Za-z0-9_])"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])\d{4}-?W\d{2}(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])MT-\d(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+(?![A-Za-z0-9_])"),
    re.compile(r"(?i)(?<![A-Za-z0-9_])[0-9a-f]{12,}(?![A-Za-z0-9_])"),
)
_EXCHANGE_PREFIX_RE = re.compile(r"^(?:TWSE|TPEX|TPE|TW|OTC|TAI)\s*:\s*", re.I)
_PAREN_UNDERLYING_RE = re.compile(r"\(\s*([0-9]{4,6}[A-Z]?|[A-Z]{1,5})(?:\.[A-Z]{2,5})?\s*\)")
_QUESTION_SUFFIX_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9.])([0-9]{4,6}[A-Z]?)\.(?:TWSE|TPEX|TWO|TW)(?![A-Za-z0-9])",
    re.I,
)
_QUESTION_PREFIX_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:TWSE|TPEX|TPE|TW|OTC|TAI)\s*:\s*|(?:代號|代碼|股號|證券代號|stock code|ticker)\s*:?\s*)([0-9]{4,6}[A-Z]?)(?![0-9A-Za-z])",
    re.I,
)
_QUESTION_PAREN_CODE_RE = re.compile(
    r"\(\s*([0-9]{4,6}[A-Z]?)(?P<sfx>\.(?:TWSE|TPEX|TWO|TW))?\s*\)",
    re.I,
)
_QUESTION_BARE_CODE_RE = re.compile(r"(?<![A-Za-z0-9.])([0-9]{4,6}[A-Z]?)(?![A-Za-z0-9.])")


def contains_internal_id(text: Any) -> bool:
    return any(p.search(str(text or "")) for p in INTERNAL_ID_PATTERNS)


def _scrub_internal_ids(text: Any) -> str:
    out = str(text or "")
    for pattern in _SCRUB_ID_PATTERNS:
        out = pattern.sub(" ", out)
    if contains_internal_id(out):
        for pattern in INTERNAL_ID_PATTERNS:
            out = pattern.sub(" ", out)
    return " ".join(out.replace("()", " ").split())


@lru_cache(maxsize=1)
def _security_names_by_code() -> Mapping[str, str]:
    """code -> name from the checked-in L2 vocabulary (no new list, no model); unreadable file => codes only."""
    try:
        raw = json.loads(_SECURITY_VOCABULARY.read_text(encoding="utf-8")).get("security_names") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    out: dict = {}
    for name, code in raw.items():
        out.setdefault(str(code).strip(), str(name).strip())
    return out


def _security_codes_by_name() -> dict[str, str]:
    return {name: code for code, name in _security_names_by_code().items()}


@lru_cache(maxsize=4)
def _security_name_collisions_for(path_str: str) -> tuple[str, ...]:
    try:
        raw = json.loads(Path(path_str).read_text(encoding="utf-8")).get("name_collisions") or ()
    except (OSError, ValueError, AttributeError):
        return ()
    return tuple(str(p).strip() for p in raw if str(p).strip())


def normalize_underlying(value: Any) -> str:
    """Normalize tickers, exchange prefixes, full-width text, and L2 Chinese names to a bare security code."""
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not raw:
        return ""
    stripped = _EXCHANGE_PREFIX_RE.sub("", raw).strip()
    code = stripped.split(".")[0].strip().upper()
    if _CODE_RE.match(code):
        return code
    zh_name = stripped.replace("臺", "台")
    codes_by_name = _security_codes_by_name()
    if zh_name in codes_by_name:
        return codes_by_name[zh_name]
    match = _PAREN_UNDERLYING_RE.search(stripped.upper())
    return match.group(1) if match else ""


def _mask_span(text: str, start: int, end: int) -> str:
    return text[:start] + (" " * (end - start)) + text[end:]


def _is_probable_year(code: str) -> bool:
    return len(code) == 4 and code.isdigit() and 1900 <= int(code) <= 2099


_RANGE_NUMBER_PAT = r"(?:\(\s*)?\d+(?:,\d{3})*(?:\.\d+)?(?:\s*\))?"
_RANGE_DELIM_PAT = r"(?:[-‐‑‒–—―−~〜至到/、]|\bto\b)"
_STRICT_RANGE_DELIM_PAT = r"(?:[-‐‑‒–—―−~〜至到]|\bto\b)"
_DIRECTIONAL_TRANSITION_VERB_PAT = (
    r"(?:(?:調升|調降|上調|下調|上修|下修|調高|調低|調整|修正|提高|降低|拉升|拉高|拉回|回落|反彈"
    r"|上漲|下跌|大漲|大跌|飆漲|暴漲|暴跌|走揚|走高|走低|走跌|攀升|回升|回跌|下滑|滑落|下探|跳升|跳增"
    r"|增加|減少|擴增|擴大|縮減|升|降|漲|跌|增|減|改|變|變更)[至到為成]"
    r"|(?:上看|下看|站上|跌破|突破|升破|下探|喊[至到]))"
)
_NUMERIC_ONLY_TRANSITION_VERB_PAT = (
    r"(?:(?:調升|調降|上調|下調|上修|下修|調高|調低|提高|降低|拉升|拉高|拉回|回落|反彈"
    r"|上漲|下跌|大漲|大跌|飆漲|暴漲|暴跌|走揚|走高|走低|走跌|攀升|回升|回跌|下滑|滑落|下探|跳升|跳增"
    r"|增加|減少|擴增|擴大|縮減|升|降|漲|跌|增|減)[至到]"
    r"|(?:上看|下看|站上|跌破|突破|升破|喊[至到]))"
)
_RANGE_TRANSITION_VERB_PAT = (
    r"(?:" + _DIRECTIONAL_TRANSITION_VERB_PAT + r"|與|和|及|或|\band\b|\bor\b)"
)
_DIRECT_VALUE_CUE_PAT = (
    r"(?:目標價|合理價|公允價|股價|收盤價|開盤價|盤中價|現價|市價|均價|成本價|成交價"
    r"|參考價|承銷價|發行價|認購價|轉換價|履約價|報價|價格|價位|支撐價|壓力價|停損價|停利價"
    r"|目標區間|價格區間|區間|員工人數|員工數|人數|名額|數量|張數|股數)"
)
_METRIC_CUE_PAT = (
    r"(?:金額|估值|成本|預算|資本支出|營收|獲利|毛利|淨利|盈餘|配息|股利|股息|成交量|出貨量|產能)"
)
_HEADCOUNT_CUE_PAT = r"(?:徵才|招募|聘用|聘請|招聘|擴編|裁員|解僱|資遣)"
_VALUE_LINK_PAT = (
    r"(?:區間|落在|介於|[由從自]|為|是|在|約|近|逾|達|破|超過|來到|挑戰|回測"
    r"|估[計為]?|預估[為]?|設[定]?為|定為|訂為|維持[在]?|[:：=]|"
    + _DIRECTIONAL_TRANSITION_VERB_PAT
    + r")"
)
_VALUE_RANGE_CHAIN_PAT = (
    r"(?:\s*" + _RANGE_NUMBER_PAT + r"\s*(?:" + _STRICT_RANGE_DELIM_PAT + r"|" + _DIRECTIONAL_TRANSITION_VERB_PAT + r")){0,2}"
)
_PRECEDE_VALUE_CONTEXT_RE = re.compile(
    r"(?:"
    + _DIRECT_VALUE_CUE_PAT
    + r"(?:\s*" + _VALUE_LINK_PAT + r"){0,2}"
    + _VALUE_RANGE_CHAIN_PAT
    + r"|"
    + _METRIC_CUE_PAT
    + r"(?:\s*" + _VALUE_LINK_PAT + r"){1,2}"
    + _VALUE_RANGE_CHAIN_PAT
    + r"|"
    + _HEADCOUNT_CUE_PAT
    + r"(?:\s*(?:人數|名額|員工|工程師|人員|" + _VALUE_LINK_PAT + r")){0,2}"
    + _VALUE_RANGE_CHAIN_PAT
    + r"|(?:(?:" + _DIRECT_VALUE_CUE_PAT + r"|" + _METRIC_CUE_PAT + r"|" + _HEADCOUNT_CUE_PAT + r")"
    + r"\s*介於\s*" + _RANGE_NUMBER_PAT + r"\s*(?:與|和|及|到|至))"
    + r"|"
    + _NUMERIC_ONLY_TRANSITION_VERB_PAT
    + r"|(?<![A-Za-z])(?:target\s+price|price\s+target|fair\s+value|share\s+price|stock\s+price)"
    + r"(?:\s*(?:is|at|of|to|from|raised\s+to|cut\s+to|lowered\s+to|hiked\s+to|[:=])){0,2}"
    + _VALUE_RANGE_CHAIN_PAT
    + r")\s*$",
    re.I,
)
_CURRENCY_PREFIX_PAT = (
    r"(?:(?:NT|US|HK|CA|AU|SG)\s*\$|[$¥€£₩]"
    r"|(?<![A-Za-z0-9])(?:USD|TWD|NTD|HKD|CNY|RMB|JPY|EUR|GBP|KRW|AUD|CAD|CHF|SGD)"
    r"|(?:新台幣|新臺幣|台幣|臺幣|美元|美金|港幣|人民幣|日圓|日元|歐元|英鎊|韓元))"
)
_PRECEDE_CURRENCY_RE = re.compile(
    _CURRENCY_PREFIX_PAT
    + r"(?:\s*" + _RANGE_NUMBER_PAT + r"\s*(?:" + _RANGE_DELIM_PAT + r"|" + _RANGE_TRANSITION_VERB_PAT + r")){0,2}\s*$",
    re.I,
)
_PRECEDE_RANGE_CUE_RE = re.compile(
    r"(?:[由從自]|(?<![A-Za-z])from|介於|落在|目標價|區間|價格|價位|報價|股價|收盤價|均價|成本|估值|金額|營收|獲利|毛利|淨利|配息|股利|股息|資本支出|買超|賣超|成交量|張數|股數|數量|人數|名額|徵才|招募|聘用|擴編|裁員|新增|預估|估)\s*$",
    re.I,
)
_SCALE_BOUNDARY_RE = (
    r"(?:元|塊|股|張|口|手|片|顆|支|部|座|家|人|名|位|筆|件|次|噸|公噸|桶|點|倍"
    r"|美[元金]|[新]?[台臺]幣|港幣|日[圓元]|歐元|人民幣|$|[\s,。、;!?)\]]|[以上下內外左右附近約餘的嗎呢了吧])"
)
_YUANTA_FOLLOW = (
    r"(?:金|證|投顧|投信|期貨|銀|寶華|研究|報告|評等|評價|目標價|看[多空好壞]|估|預估|預期"
    r"|指出|認為|分析|喊|上調|下調|調升|調降|買進|賣出|加碼|減碼|中立|維持|重申|首評|出具"
    r"|最新|觀點|點評|法說|台灣|高股息|美債|etf|\s|$|[，,。、；;！？!?）)])"
)
_UNIT_CORE_PAT = (
    r"(?:"
    r"[餘多]?(?:"
    r"元(?!大" + _YUANTA_FOLLOW + r"|太(?![貴高低多小少便宜])|富|月|旦|素|件|年|宇)"
    r"|塊(?!狀)"
    r"|股(?![價票東利息市本權號性數王后災神評債])"
    r"|張(?![忠榮國建淑明文])"
    r"|點(?![評火名睛燈])"
    r"|人(?!工|形|事|力|壽|氣|脈|文|機|品|生|類|性|為|造|體|物)"
    r"|名(?!列|單|稱|次|義|牌|譽|聲|氣|目|字|片)"
    r"|位(?!階|於|置|元|移|居|數|次|列|址)"
    r"|戶(?!外|籍|口|頭)"
    r"|(?:萬|億|兆|千|百)" + _SCALE_BOUNDARY_RE +
    r"|(?:新台幣|新臺幣|台幣|臺幣|美元|美金|港幣|人民幣|日圓|日元|歐元|英鎊|韓元|韓圜|澳幣|加幣|瑞郎)"
    r"|(?:個?百分點|大點|大關|基點|口(?![碑徑])|手(?![機續段法腕])|倍|片|顆|支(?![撐出付援配])"
    r"|部(?![位門署分])|座(?![談])|家(?![族])|件|筆|檔(?![期案])|公噸|噸|桶|公斤|公克|公里|公尺|坪|平方公尺|小時|分鐘|個月|天(?![線價]))"
    r")"
    r"|%|/(?:股|張|口|片|顆|噸|桶|元|年|月|季|日)"
    r"|(?:usd|twd|ntd|hkd|cny|rmb|jpy|eur|gbp|krw|aud|cad|chf|sgd|nt\$|us\$|hk\$"
    r"|dollars?|cents?|yuan|yen|shares?|lots?|contracts?|units?|pts?|points?|bps?|percent|pct"
    r"|people|persons?|employees?|staff|engineers?|workers?|hires?|headcounts?|jobs?"
    r"|million|billion|trillion|mn|bn|nm|mm|cm|km|kg|mw|gw|kw|gb|tb|mb|mhz|ghz|tons?|tonnes?|barrels?|bbl|wafers?|pcs|pieces?)(?![A-Za-z0-9])"
    r")"
)
_FOLLOW_UNIT_DIRECT_RE = re.compile(r"^\s*" + _UNIT_CORE_PAT, re.I)
_FOLLOW_PURE_RANGE_UNIT_RE = re.compile(
    r"^(?:\s*" + _RANGE_DELIM_PAT + r"\s*" + _RANGE_NUMBER_PAT + r"){1,3}\s*" + _UNIT_CORE_PAT,
    re.I,
)
_FOLLOW_TRANSITION_RANGE_UNIT_RE = re.compile(
    r"^\s*" + _RANGE_TRANSITION_VERB_PAT + r"\s*" + _RANGE_NUMBER_PAT
    + r"(?:\s*" + _RANGE_DELIM_PAT + r"\s*" + _RANGE_NUMBER_PAT + r"){0,2}\s*" + _UNIT_CORE_PAT,
    re.I,
)
_COMMA_GROUP_FOLLOW_RE = re.compile(r"^,\d{3}(?!\d)")


def _span_has_monetary_or_quantity_unit(text: str, start: int, end: int) -> bool:
    before = text[:start]
    after = text[end:]
    if _COMMA_GROUP_FOLLOW_RE.match(after):
        return True
    if _PRECEDE_CURRENCY_RE.search(before):
        return True
    if _PRECEDE_VALUE_CONTEXT_RE.search(before):
        return True
    if _FOLLOW_UNIT_DIRECT_RE.match(after):
        return True
    if _FOLLOW_PURE_RANGE_UNIT_RE.match(after):
        return True
    return bool(_PRECEDE_RANGE_CUE_RE.search(before) and _FOLLOW_TRANSITION_RANGE_UNIT_RE.match(after))


def _has_monetary_or_quantity_unit(text: str, start: int, end: int) -> bool:
    if _span_has_monetary_or_quantity_unit(text, start, end):
        return True
    before_r = text[:start].rstrip()
    after_l = text[end:].lstrip()
    if before_r.endswith("(") and after_l.startswith(")"):
        close_end = end + (len(text[end:]) - len(after_l)) + 1
        if _span_has_monetary_or_quantity_unit(text, len(before_r) - 1, close_end):
            return True
    if after_l.startswith(")"):
        open_idx = text[:start].rfind("(")
        if open_idx > text[:start].rfind(")"):
            close_end = end + (len(text[end:]) - len(after_l)) + 1
            if _span_has_monetary_or_quantity_unit(text, open_idx, close_end):
                return True
    if before_r.endswith("(") and (
        _PRECEDE_CURRENCY_RE.search(before_r[:-1])
        or _PRECEDE_VALUE_CONTEXT_RE.search(before_r[:-1])
    ):
        return True
    return False


_AMBIGUOUS_SECURITY_NAMES = frozenset({"統一"})
_AMBIGUOUS_NAME_BLOCKED_FOLLOW = {"統一": ("超", "證", "投信", "期貨", "實", "發票", "編號", "7-", "星巴克", "獅")}
_PREFERRED_SHARE_SUFFIXES = ("甲特", "乙特", "丙特", "丁特", "特別股")
_NAME_PREFIX_BLOCKED_FOLLOW: Mapping[str, tuple[str, ...]] = {
    "長榮": ("航太", "航空", "航", "鋼", "國際", "儲運", "桂冠", "交響", "大學", "中學"),
    "中鋼": ("構", "碳", "鋁", "運通", "保", "機械", "住"),
    "台塑": ("石化", "化", "勝科", "生醫", "網", "重工"),
    "南亞": ("電路板", "電"),
    "宏碁": ("遊戲", "資訊", "智醫", "智通", "雲架構"),
    "緯創": ("軟體", "醫學"),
    "陽明": ("山", "交大", "大學", "交通", "醫"),
    "富邦金": _PREFERRED_SHARE_SUFFIXES,
    "國泰金": _PREFERRED_SHARE_SUFFIXES,
    "中信金": _PREFERRED_SHARE_SUFFIXES,
    "兆豐金": _PREFERRED_SHARE_SUFFIXES,
    "玉山金": _PREFERRED_SHARE_SUFFIXES,
    "開發金": _PREFERRED_SHARE_SUFFIXES,
}
_EXPLICIT_YEAR_CODE_COMPANIES: Mapping[str, str] = {
    "中鋼構": "2013",
}


def _blocked_name_prefix_suffix(name: str, after: str) -> str:
    for suffix in _NAME_PREFIX_BLOCKED_FOLLOW.get(name, ()):
        if after.startswith(suffix):
            return suffix
    return ""
_AMBIGUOUS_NAME_COMPANY_FOLLOW = ("企業", "集團", "公司", "食品", "飲料", "麵食", "乳品")
_AMBIGUOUS_NAME_ADVERB_PRECEDE = frozenset("請應須需要先把將再並以可會能已未不沒非為使讓更最皆均共")
_AMBIGUOUS_NAME_EQUITY_CUE_RE = re.compile(
    r"^(?:\s*(?:的|之)?\s*(?:(?:(?:19|20)?\d{2}年|第[一二三四1-4]季|[QqHh][1-4]|上?下半年|(?:1[0-2]|[1-9])月|今年|去年|近期|最新)\s*)*)"
    r"(?:財報|營收|股價|股票|個股|法說會?|毛利率?|獲利|盈餘|每股盈餘|配息|股利|股息|除權息|除息|除權|殖利率|本益比|市值|財測|目標價|漲停|跌停|庫藏股|增資|減資|併購|股東會?|資本支出|基本面|展望|籌碼|外資|法人|股權|持股|部位|表現|走勢|評等|評價|(?:eps|pe|pb|roe|roa|earnings|revenue|dividend|stock|shares|valuation|margin|guidance|capex)(?![a-z0-9]))",
    re.I,
)
_AMBIGUOUS_NAME_STOCK_PRECEDE_RE = re.compile(
    r"(?:台股|個股|標的|成分股|權值股|股票|買進|賣出|加碼|減碼|持有|做多|放空|看多|看空)\s*[:：]?\s*$"
)
_AMBIGUOUS_NAME_PEER_PRECEDE_RE = re.compile(r"[、,，/與和及跟]\s*$")
_AMBIGUOUS_NAME_CLAUSE_END_RE = re.compile(r"^(?:\s*$|\s*[?？。，,、；;！!）)])")


def _is_valid_security_name_mention(
    masked_zh: str, name: str, idx: int, prior_hits: Sequence[tuple[int, str]]
) -> bool:
    if name not in _AMBIGUOUS_SECURITY_NAMES:
        return True
    if masked_zh.strip() == name:
        return True
    before = masked_zh[:idx]
    after = masked_zh[idx + len(name):]
    after_l = after.lstrip()
    if any(after_l.lower().startswith(b.lower()) for b in _AMBIGUOUS_NAME_BLOCKED_FOLLOW.get(name, ())):
        return False
    if any(after_l.startswith(c) for c in _AMBIGUOUS_NAME_COMPANY_FOLLOW):
        return True
    prev_char = before.rstrip()[-1:]
    if prev_char not in _AMBIGUOUS_NAME_ADVERB_PRECEDE and _AMBIGUOUS_NAME_EQUITY_CUE_RE.match(after):
        return True
    if _AMBIGUOUS_NAME_STOCK_PRECEDE_RE.search(before):
        return True
    if prior_hits and _AMBIGUOUS_NAME_PEER_PRECEDE_RE.search(before) and _AMBIGUOUS_NAME_CLAUSE_END_RE.match(after):
        return True
    return False


_NAME_FOLLOW_PAREN_CODE_RE = re.compile(
    r"^(?P<tail>[^\s()\[\]{},、;:。!?/\\|&+~—「」『』【】《》〈〉\"']*)"
    r"[」』】》〉\"']?\s*"
    r"(?P<p_span>\(\s*"
    r"(?:(?P<exch>TWSE|TPEX|TPE|TW|OTC|TAI)\s*:\s*)?"
    r"(?P<code>[0-9]{4,6}[A-Z]?)"
    r"(?P<sfx>\.(?:TWSE|TPEX|TWO|TW))?\s*\))",
    re.I,
)
_NAME_FOLLOW_EXPLICIT_CODE_RE = re.compile(
    r"^(?P<tail>[^\s()\[\]{},、;:。!?/\\|&+~—「」『』【】《》〈〉\"']+)"
    r"(?:"
    r"\s*(?<![A-Za-z0-9])(?P<exch>TWSE|TPEX|TPE|TW|OTC|TAI)\s*:\s*(?P<code1>[0-9]{4,6}[A-Z]?)(?![A-Za-z0-9])"
    r"|\s*(?<![A-Za-z0-9.])(?P<code2>[0-9]{4,6}[A-Z]?)(?P<sfx>\.(?:TWSE|TPEX|TWO|TW))(?![A-Za-z0-9])"
    r"|\s+(?P<code3>[0-9]{4,6}[A-Z]?)(?![A-Za-z0-9.])"
    r")",
    re.I,
)
_NON_COMPANY_SUFFIX_CHARS = frozenset(
    "與和及跟或比較對勝優遜從至到的之在於被由把將為向給讓是有無不非未已也都均皆又再而但卻若如以等"
)
_NON_COMPANY_SUFFIX_WORDS = (
    "vs", "v.s", "and", "or", "versus",
    "轉投資", "子公司", "母公司", "旗下", "供應", "客戶", "對手", "競爭", "合作", "夥伴",
    "併購", "收購", "入股", "持股", "投資", "代工", "委外", "法說", "財報", "營收",
    "股價", "目標價", "毛利", "獲利", "盈餘", "配息", "股利", "股息", "殖利率", "本益比",
    "市值", "展望", "表現", "走勢", "評等", "評價", "上調", "下調", "調升", "調降",
    "看好", "看壞", "買進", "賣出", "加碼", "減碼", "提到", "宣布", "發表", "公布",
    "今年", "去年", "明年", "近期", "最新",
    "擴廠", "擴產", "徵才", "招募", "聘用", "擴編", "裁員", "新增", "增加", "減少",
    "建廠", "設廠", "投產", "量產", "調漲", "漲價", "降價", "買超", "賣超",
    "挑戰", "突破", "跌破", "站上", "上看", "下看",
    "年報", "季報", "半年報", "月報", "簡報", "報告", "摘要", "新聞", "公告", "重訊",
    "股東會", "研究", "分析", "重點", "回顧", "議題", "策略", "風險", "營運", "業績",
    "訂單", "出貨", "行情", "盤勢",
)


def _is_company_name_suffix(tail: str, codes_by_name: Mapping[str, str]) -> bool:
    if not tail:
        return True
    if len(tail) > 8:
        return False
    if any(ch in _NON_COMPANY_SUFFIX_CHARS for ch in tail):
        return False
    tail_low = tail.lower()
    if any(word in tail_low for word in _NON_COMPANY_SUFFIX_WORDS):
        return False
    return not any(other_name in tail for other_name in codes_by_name)


_NAME_PRECEDE_CODE_RE = re.compile(
    r"(?:"
    r"(?P<p_span>\(\s*(?:(?P<p_exch>TWSE|TPEX|TPE|TW|OTC|TAI)\s*:\s*)?(?P<p_code>[0-9]{4,6}[A-Z]?)(?P<p_sfx>\.(?:TWSE|TPEX|TWO|TW))?\s*\))\s*"
    r"|(?<![A-Za-z0-9])(?P<exch>TWSE|TPEX|TPE|TW|OTC|TAI)\s*:\s*(?P<code1>[0-9]{4,6}[A-Z]?)(?:\s*[-:/]\s*|\s*)"
    r"|(?<![A-Za-z0-9.])(?P<code2>[0-9]{4,6}[A-Z]?)(?P<sfx>\.(?:TWSE|TPEX|TWO|TW))(?:\s*[-:/]\s*|\s*)"
    r"|(?<![A-Za-z0-9.])(?P<code3>[0-9]{4,6}[A-Z]?)(?:\s*[-:/]\s*|\s*)"
    r")[「『【《〈\"']?$",
    re.I,
)
_NAME_EXTENSION_TOKEN_RE = re.compile(r"^([^\s()\[\]{},、;:。!?/\\|&+~—「」『』【】《》〈〉\"']+)")
_PRECEDE_CODE_NON_EXTENSION_WORDS = _NON_COMPANY_SUFFIX_WORDS + (
    "海運", "貨櫃", "運價", "資本支出", "基本面", "籌碼", "外資", "法人",
    "股權", "部位", "擴產", "產能", "盤價", "權重", "集團", "企業", "公司",
    "電腦", "塑膠", "投控", "資通",
)


def _starts_with_company_name_extension(
    name: str, after: str, codes_by_name: Mapping[str, str]
) -> tuple[bool, str]:
    if not after:
        return False, ""
    blocked = _blocked_name_prefix_suffix(name, after)
    if blocked:
        return True, blocked
    token_m = _NAME_EXTENSION_TOKEN_RE.match(after)
    if not token_m:
        return False, ""
    if after[0] in _NON_COMPANY_SUFFIX_CHARS:
        return False, ""
    after_low = after.lower()
    if any(after_low.startswith(w) for w in _PRECEDE_CODE_NON_EXTENSION_WORDS):
        return False, ""
    if any(after.startswith(other_name) for other_name in codes_by_name):
        return False, ""
    token = token_m.group(1)
    if _is_company_name_suffix(token, codes_by_name):
        return True, token
    return True, ""


def _explicit_different_code_after_name(
    orig_zh: str,
    name: str,
    code: str,
    idx: int,
    codes_by_name: Mapping[str, str],
    explicit_codes: frozenset[str],
) -> Optional[tuple[int, str, str]]:
    after_start = idx + len(name)
    after = orig_zh[after_start:]
    m = _NAME_FOLLOW_PAREN_CODE_RE.match(after)
    if m:
        tail = m.group("tail")
        other_code = m.group("code").upper()
        c_start = after_start + m.start("code")
        p_start = after_start + m.start("p_span")
        p_end = after_start + m.end("p_span")
        has_exchange = bool(m.group("exch") or m.group("sfx"))
        year_ok = (
            (not _is_probable_year(other_code))
            or has_exchange
            or (other_code in explicit_codes)
            or (_EXPLICIT_YEAR_CODE_COMPANIES.get(name + tail) == other_code)
        )
        if (
            other_code != code
            and year_ok
            and not (not has_exchange and _has_monetary_or_quantity_unit(orig_zh, p_start, p_end))
            and _is_company_name_suffix(tail, codes_by_name)
        ):
            return c_start, other_code, (name + tail) if tail else ""
    m = _NAME_FOLLOW_EXPLICIT_CODE_RE.match(after)
    if m:
        tail = m.group("tail")
        code_group = "code1" if m.group("code1") else ("code2" if m.group("code2") else "code3")
        other_code = m.group(code_group).upper()
        has_exchange = bool(m.group("exch") or m.group("sfx"))
        c_start = after_start + m.start(code_group)
        c_end = after_start + m.end(code_group)
        followed_by_year_unit = orig_zh[c_end:].lstrip().startswith("年")
        year_ok = (
            (not _is_probable_year(other_code))
            or has_exchange
            or (other_code in explicit_codes)
            or (
                _EXPLICIT_YEAR_CODE_COMPANIES.get(name + tail) == other_code
                and not followed_by_year_unit
            )
        )
        if (
            other_code != code
            and not (code_group == "code3" and _has_monetary_or_quantity_unit(orig_zh, c_start, c_end))
            and year_ok
            and _is_company_name_suffix(tail, codes_by_name)
        ):
            return c_start, other_code, name + tail
    return None


def _explicit_different_code_before_name(
    orig_zh: str,
    name: str,
    code: str,
    idx: int,
    codes_by_name: Mapping[str, str],
    known_codes: set[str],
    explicit_codes: frozenset[str],
) -> Optional[tuple[int, str, str]]:
    before = orig_zh[:idx]
    after = orig_zh[idx + len(name):]
    m = _NAME_PRECEDE_CODE_RE.search(before)
    if not m:
        return None
    if m.group("p_code"):
        code_group = "p_code"
    elif m.group("code1"):
        code_group = "code1"
    elif m.group("code2"):
        code_group = "code2"
    else:
        code_group = "code3"
    other_code = m.group(code_group).upper()
    c_start = m.start(code_group)
    is_paren = code_group == "p_code"
    is_bare = code_group == "code3"
    span_start = m.start("p_span") if is_paren else m.start(code_group)
    span_end = m.end("p_span") if is_paren else m.end(code_group)
    has_exchange = bool(m.group("p_exch") or m.group("p_sfx") or m.group("exch") or m.group("sfx"))
    if other_code == code or other_code in known_codes:
        return None
    if (is_bare or (is_paren and not has_exchange)) and _has_monetary_or_quantity_unit(
        orig_zh, span_start, span_end
    ):
        return None
    is_ext, ext_suffix = _starts_with_company_name_extension(name, after, codes_by_name)
    if not is_ext:
        return None
    year_ok = (
        (not _is_probable_year(other_code))
        or has_exchange
        or (other_code in explicit_codes)
        or (bool(ext_suffix) and _EXPLICIT_YEAR_CODE_COMPANIES.get(name + ext_suffix) == other_code)
    )
    if not year_ok:
        return None
    if other_code.startswith("00") and not _blocked_name_prefix_suffix(name, after):
        return None
    return c_start, other_code, (name + ext_suffix) if ext_suffix else ""


def _surface_underlying_name(value: Any, code: str) -> str:
    """Return a non-canonical surface name (e.g. 臺積電) when an explicit underlying carries one."""
    canonical = _security_names_by_code().get(code)
    if not canonical:
        return ""
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not raw:
        return ""
    stripped = _EXCHANGE_PREFIX_RE.sub("", raw).strip()
    candidate = re.sub(r"\s*\([^)]*\)\s*$", "", stripped).strip()
    if candidate and candidate != canonical and candidate.replace("臺", "台") == canonical:
        return candidate
    return ""


def _extract_question_underlyings_with_surface(
    typed: str, *, explicit_codes: Iterable[str] = ()
) -> tuple[list[str], dict[str, list[str]]]:
    """Extract security codes and any non-canonical surface names (e.g. 臺積電) from a typed question."""
    text = unicodedata.normalize("NFKC", str(typed or ""))
    if not text:
        return [], {}
    collisions = _security_name_collisions_for(str(_SECURITY_VOCABULARY))
    masked = text
    masked_zh = text.replace("臺", "台")
    for phrase in sorted(collisions, key=len, reverse=True):
        norm_phrase = unicodedata.normalize("NFKC", phrase)
        if not norm_phrase:
            continue
        masked = re.sub(
            re.escape(norm_phrase),
            lambda m: " " * (m.end() - m.start()),
            masked,
            flags=re.I,
        )
        zh_phrase = norm_phrase.replace("臺", "台")
        masked_zh = re.sub(
            re.escape(zh_phrase),
            lambda m: " " * (m.end() - m.start()),
            masked_zh,
            flags=re.I,
        )
    orig_zh = masked_zh
    explicit_code_set = frozenset(str(c).strip().upper() for c in explicit_codes if str(c).strip())
    hits: list[tuple[int, str]] = []
    surface_by_code: dict[str, list[str]] = {}
    known_codes = set(_security_names_by_code())
    codes_by_name = _security_codes_by_name()
    for name in sorted(codes_by_name, key=len, reverse=True):
        code = codes_by_name[name]
        start = 0
        while True:
            idx = masked_zh.find(name, start)
            if idx < 0:
                break
            bound = _explicit_different_code_after_name(
                orig_zh, name, code, idx, codes_by_name, explicit_code_set
            ) or _explicit_different_code_before_name(
                orig_zh, name, code, idx, codes_by_name, known_codes, explicit_code_set
            )
            if bound is not None:
                c_start, other_code, suppressed_full = bound
                hits.append((c_start, other_code))
                if suppressed_full:
                    masked_zh = re.sub(
                        re.escape(suppressed_full),
                        lambda m: " " * (m.end() - m.start()),
                        masked_zh,
                    )
                else:
                    masked_zh = _mask_span(masked_zh, idx, idx + len(name))
                start = idx + len(name)
                continue
            blocked_suffix = _blocked_name_prefix_suffix(name, orig_zh[idx + len(name):])
            if blocked_suffix:
                masked_zh = _mask_span(masked_zh, idx, idx + len(name) + len(blocked_suffix))
                start = idx + len(name) + len(blocked_suffix)
                continue
            if _is_valid_security_name_mention(masked_zh, name, idx, hits):
                surface = text[idx:idx + len(name)]
                if surface != name:
                    variants = surface_by_code.setdefault(code, [])
                    if surface not in variants:
                        variants.append(surface)
                hits.append((idx, code))
                masked_zh = _mask_span(masked_zh, idx, idx + len(name))
            start = idx + len(name)
    for m in _QUESTION_SUFFIX_CODE_RE.finditer(masked):
        hits.append((m.start(1), m.group(1).upper()))
    for m in _QUESTION_PREFIX_CODE_RE.finditer(masked):
        hits.append((m.start(1), m.group(1).upper()))
    for m in _QUESTION_PAREN_CODE_RE.finditer(masked):
        code = m.group(1).upper()
        has_sfx = bool(m.group("sfx"))
        if (
            (not _is_probable_year(code) or has_sfx)
            and (has_sfx or not _has_monetary_or_quantity_unit(masked, m.start(), m.end()))
        ):
            hits.append((m.start(1), code))
    for m in _QUESTION_BARE_CODE_RE.finditer(masked):
        code = m.group(1).upper()
        if (
            (code.startswith("00") or (code in known_codes and not _is_probable_year(code)))
            and not _has_monetary_or_quantity_unit(masked, m.start(1), m.end(1))
        ):
            hits.append((m.start(1), code))
    out: list[str] = []
    for _pos, code in sorted(hits, key=lambda pair: pair[0]):
        if code not in out:
            out.append(code)
    return out, surface_by_code


def _extract_question_underlyings(typed: str, *, explicit_codes: Iterable[str] = ()) -> list[str]:
    """Extract security codes mentioned by name or code in a typed question (collision- and year-safe)."""
    codes, _surfaces = _extract_question_underlyings_with_surface(typed, explicit_codes=explicit_codes)
    return codes


def _mechanism_terms(kind: str) -> list:
    return [w for w in str(kind or "").lower().replace("-", "_").split("_")
            if len(w) >= 3 and w not in _MECHANISM_FILLER and w.isalpha()]


def build_evidence_question(subject: Subject, *, registry_underlyings: Sequence[str] = (),
                            registry_mechanisms: Sequence[str] = (),
                            persona_instruments: Optional[Callable[[], Sequence[str]]] = None) -> dict:
    """The one place the Search evidence question is built (all composing call sites).

    Underlyings: the subject, then any names/codes mentioned in the typed question, then registry entries already
    read by the facts group, then - only when all of those are empty - the persona record (``persona_instruments``
    is called at most once).  Returns ``{"query": "", ..., "missing": [...]}`` when neither an underlying nor a
    mechanism is known: the caller then sends nothing.
    """
    raw_typed = (
        _scrub_internal_ids(" ".join(unicodedata.normalize("NFKC", str(subject.question or "")).split()))[:200]
        if subject.question
        else ""
    )
    subject_codes = [c for c in (normalize_underlying(v) for v in subject.underlyings) if c]
    question_codes, question_surfaces = (
        _extract_question_underlyings_with_surface(raw_typed, explicit_codes=subject_codes)
        if raw_typed
        else ([], {})
    )
    typed = raw_typed if (len(raw_typed.replace(" ", "")) >= 4 or question_codes) else ""
    codes: list = []
    source = ""
    for label, values in (("subject", subject.underlyings), ("subject", question_codes),
                          ("registry", registry_underlyings)):
        for v in values:
            c = normalize_underlying(v)
            if c and c not in codes:
                codes.append(c)
                source = source or label
    if not codes and persona_instruments is not None:
        for v in persona_instruments() or ():
            c = normalize_underlying(v)
            if c and c not in codes:
                codes.append(c)
                source = "persona_record"
    codes = codes[:_MAX_QUESTION_UNDERLYINGS]
    surface_by_code: dict[str, list[str]] = {}
    for v in subject.underlyings:
        c = normalize_underlying(v)
        if c and c in codes:
            surface = _surface_underlying_name(v, c)
            if surface:
                variants = surface_by_code.setdefault(c, [])
                if surface not in variants:
                    variants.append(surface)
    for c in codes:
        for surface in question_surfaces.get(c, ()):
            variants = surface_by_code.setdefault(c, [])
            if surface not in variants:
                variants.append(surface)
    kinds = list(dict.fromkeys(str(k).strip() for k in registry_mechanisms if str(k).strip()))[:2]
    mechanism_words = list(dict.fromkeys(w for k in kinds for w in _mechanism_terms(k)))
    phrases = [" ".join(str(k).lower().replace("-", "_").split("_")) for k in kinds]
    out: dict = {"version": QUESTION_VERSION, "query": "", "keyword_terms": [], "underlyings": codes,
                 "mechanism_terms": mechanism_words, "underlying_source": source}
    if not codes and not mechanism_words:
        out["missing"] = ["underlying", "mechanism"]
        return out
    names = _security_names_by_code()
    labels = [f"{names[c]} ({c})" if c in names else c for c in codes]
    keyword_terms: list = []
    for c in codes:
        primary_name = surface_by_code[c][0] if surface_by_code.get(c) else names.get(c)
        for term in ((primary_name,) if primary_name else ()) + (c,):
            if term not in keyword_terms:
                keyword_terms.append(term)
    for c in codes:
        if c in names and names[c] not in keyword_terms:
            keyword_terms.append(names[c])
        for surface in surface_by_code.get(c, ()):
            if surface not in keyword_terms:
                keyword_terms.append(surface)
    mechanism = " and ".join(phrases)
    if labels:
        sentence = "Recent news, filings and research about " + ", ".join(labels)
        if mechanism:
            sentence += f" and {mechanism} strategies"
    else:
        sentence = f"Research and evidence on {mechanism} strategies"
    if typed:
        sentence += f": {typed}"
    out["query"] = sentence[:MAX_QUESTION_CHARS]
    out["keyword_terms"] = keyword_terms[:_MAX_KEYWORD_TERMS]
    return out


def _entry_underlyings(entry: Mapping[str, Any]) -> list:
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
    art = meta.get("strategy_artifact") if isinstance(meta.get("strategy_artifact"), Mapping) else {}
    params = art.get("parameters") if isinstance(art.get("parameters"), Mapping) else (
        entry.get("parameters") if isinstance(entry.get("parameters"), Mapping) else {})
    raw = list(meta.get("underlyings") or []) + list(params.get("symbols") or [])
    return [c for c in (normalize_underlying(v) for v in raw) if c]


def _entry_mechanism(entry: Mapping[str, Any]) -> str:
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
    art = meta.get("strategy_artifact") if isinstance(meta.get("strategy_artifact"), Mapping) else (
        entry.get("strategy_artifact") if isinstance(entry.get("strategy_artifact"), Mapping) else {})
    logic = art.get("strategy_logic") if isinstance(art.get("strategy_logic"), Mapping) else (
        entry.get("strategy_logic") if isinstance(entry.get("strategy_logic"), Mapping) else {})
    return str(logic.get("kind") or "").strip()


def subject_anchors(subject: Subject) -> list:
    """Subject anchors from ``lesson_query`` for association-first memory recall (H8).

    Built only from fields the subject carries.  The decision type is a
    category, not a subject, so it is never an anchor; ``regime`` is added only
    when the subject carries ``regime_tag`` (nothing invents a regime).
    """
    _query, tags = lesson_query(subject)
    out: list = []
    for tag in tags:
        kind, sep, value = str(tag).partition(":")
        text = value.strip().lower()
        anchor = f"{kind.strip().lower()}:{text}"
        if sep and text and kind.strip().lower() != "decision" and anchor not in out:
            out.append(anchor)
    return out


# ---- facts (owner APIs only) -------------------------------------------------

_PLACEHOLDER_FAMILIES = frozenset({"consult", "MT-1", "MT-2", "MT-3", "MT-4", "MT-5", "MT-6"})


def _summarize_registry_entry(raw: Any, budgets: Budgets) -> tuple[str, dict, dict]:
    e = raw.get("entry", raw) if isinstance(raw, Mapping) else {}
    if isinstance(e, Mapping) and isinstance(e.get("data"), Mapping):
        e = e["data"]
    if not isinstance(e, Mapping) or not (
        e.get("strategy_id")
        or e.get("artifact_type")
        or e.get("registry_id")
        or isinstance((e.get("metadata") or {}).get("strategy_artifact"), Mapping)
    ):
        raise OwnerUnavailable("registry_entry_empty_or_invalid")
    meta = e.get("metadata") if isinstance(e.get("metadata"), Mapping) else {}
    art = (
        meta.get("strategy_artifact")
        if isinstance(meta.get("strategy_artifact"), Mapping)
        else (e.get("strategy_artifact") if isinstance(e.get("strategy_artifact"), Mapping) else {})
    )
    logic = (
        art.get("strategy_logic")
        if isinstance(art.get("strategy_logic"), Mapping)
        else (e.get("strategy_logic") if isinstance(e.get("strategy_logic"), Mapping) else {})
    )
    params = (
        art.get("parameters")
        if isinstance(art.get("parameters"), Mapping)
        else (e.get("parameters") if isinstance(e.get("parameters"), Mapping) else {})
    )
    strategy_id = e.get("strategy_id") or art.get("strategy_id")
    strategy_family = (
        e.get("strategy_family")
        or meta.get("strategy_family")
        or logic.get("kind")
        or strategy_id
    )
    dep_summary = e.get("deployment_summary") if isinstance(e.get("deployment_summary"), Mapping) else {}
    approved_scope = (
        e.get("approved_scope")
        or meta.get("approved_scope")
        or meta.get("execution_context")
        or (raw.get("deployment_stage") if isinstance(raw, Mapping) else None)
        or dep_summary.get("current_stage")
    )
    clean_params = {k: v for k, v in sorted(params.items()) if k != "pool_digest"}
    summary: dict[str, Any] = {
        "strategy_id": strategy_id,
        "strategy_family": strategy_family,
        "approved_scope": approved_scope,
        "artifact_state": e.get("artifact_state"),
        "artifact_type": e.get("artifact_type"),
        "version": e.get("version") or art.get("version"),
    }
    if logic:
        logic_summary = {
            k: v
            for k, v in sorted(logic.items())
            if k in ("kind", "positive_action", "non_positive_action")
        }
        if logic_summary and set(logic_summary) - {"kind"}:
            summary["strategy_logic"] = logic_summary
    if clean_params:
        summary["parameters"] = dict(clean_params)
    if e.get("evaluation_summary") is not None:
        summary["evaluation_summary"] = e.get("evaluation_summary")
    if e.get("replication_success") is not None:
        summary["replication_success"] = e.get("replication_success")
    summary = {k: v for k, v in summary.items() if v is not None}
    s = json.dumps(summary, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(s) > budgets.max_excerpt_chars and isinstance(summary.get("parameters"), dict):
        for drop_p in ("data_source", "quantity_type"):
            summary["parameters"].pop(drop_p, None)
            s = json.dumps(summary, separators=(",", ":"), ensure_ascii=False, default=str)
            if len(s) <= budgets.max_excerpt_chars:
                break
    if len(s) > budgets.max_excerpt_chars:
        for drop_k in ("strategy_logic", "artifact_type", "version"):
            summary.pop(drop_k, None)
            s = json.dumps(summary, separators=(",", ":"), ensure_ascii=False, default=str)
            if len(s) <= budgets.max_excerpt_chars:
                break
    subject_fields: dict[str, Any] = {"strategy_id": strategy_id}
    if strategy_family:
        subject_fields["strategy_family"] = strategy_family
    if approved_scope:
        subject_fields["approved_scope"] = approved_scope
    if isinstance(summary.get("parameters"), Mapping) and summary["parameters"]:
        subject_fields["parameters"] = dict(summary["parameters"])
    return s, _bound_subject_fields(subject_fields, budgets), dict(e)


def _summarize_strategy_pool(pool: Any, budgets: Budgets) -> tuple[str, dict]:
    if not isinstance(pool, Mapping):
        return _clip(pool, budgets.max_excerpt_chars), {}
    members = []
    for m in pool.get("members") or []:
        if isinstance(m, Mapping):
            item: dict[str, Any] = {
                "artifact_ref": m.get("artifact_ref") or m.get("member_id") or m.get("artifact_id"),
                "stage": m.get("stage"),
                "risk_weight": m.get("risk_weight"),
            }
            if m.get("removal_reason"):
                item["removal_reason"] = m.get("removal_reason")
            members.append({k: v for k, v in item.items() if v is not None})
        else:
            members.append(m)
    dec = pool.get("decision") if isinstance(pool.get("decision"), Mapping) else {}
    raw_health = (
        pool.get("pool_health")
        if isinstance(pool.get("pool_health"), Mapping)
        else (
            pool.get("health")
            if isinstance(pool.get("health"), Mapping)
            else (dec.get("health") if isinstance(dec.get("health"), Mapping) else None)
        )
    )
    health_summary: Optional[dict[str, Any]] = None
    if isinstance(raw_health, Mapping):
        metric_keys = ("effective_bets", "idle_day_share", "gross_utilisation", "drawdown_utilisation")
        reasons = list(
            dict.fromkeys(
                str(r)
                for r in [
                    *(raw_health.get("demand_reasons") or []),
                    *(dec.get("reasons") or []),
                    *(
                        raw_health[k].get("reason")
                        for k in metric_keys
                        if isinstance(raw_health.get(k), Mapping) and raw_health[k].get("reason")
                    ),
                    raw_health.get("unavailable_reason"),
                    raw_health.get("reason"),
                ]
                if r
            )
        )
        known = {
            k: raw_health[k].get("value")
            for k in metric_keys
            if isinstance(raw_health.get(k), Mapping) and raw_health[k].get("status") == "known"
        }
        if known:
            health_summary = {"status": "known", "metrics": known}
            if reasons:
                health_summary["reasons"] = reasons
        else:
            health_summary = {
                "status": str(raw_health.get("status") or "unavailable"),
                "unavailable_reason": "; ".join(reasons) or "pool_health_unknown",
            }
    elif dec.get("reasons") or pool.get("unavailable_reason"):
        reasons = [str(r) for r in (dec.get("reasons") or []) if r]
        if pool.get("unavailable_reason"):
            reasons.append(str(pool["unavailable_reason"]))
        health_summary = {
            "status": str(dec.get("status") or "unavailable"),
            "unavailable_reason": "; ".join(dict.fromkeys(reasons)) or "pool_health_unavailable",
        }
    out: dict[str, Any] = {
        "pool_version": pool.get("pool_version"),
        "members": members,
    }
    if health_summary is not None:
        out["pool_health"] = health_summary
    if pool.get("change_reason"):
        out["change_reason"] = pool.get("change_reason")
    subj_fields: dict[str, Any] = {}
    if pool.get("pool_version") is not None:
        subj_fields["pool_version"] = pool.get("pool_version")
    if members:
        subj_fields["members"] = members
    if isinstance(health_summary, Mapping) and health_summary.get("unavailable_reason"):
        subj_fields["unavailable_reason"] = health_summary["unavailable_reason"]
    s = json.dumps(out, separators=(",", ":"), ensure_ascii=False, default=str)
    if len(s) > budgets.max_excerpt_chars and "change_reason" in out:
        out.pop("change_reason", None)
        s = json.dumps(out, separators=(",", ":"), ensure_ascii=False, default=str)
    return s, _bound_subject_fields(subj_fields, budgets)


def _summarize_virtual_book(b: Any, mid: Any, budgets: Budgets) -> tuple[str, Optional[str], dict]:
    if not isinstance(b, Mapping):
        return _clip(b, budgets.max_excerpt_chars), None, {}
    net = b.get("net_of_costs") if isinstance(b.get("net_of_costs"), Mapping) else {}
    obs_count = b.get("observation_count")
    if obs_count is None and "observation_count" in net:
        obs_count = net.get("observation_count")
    if obs_count is None and isinstance(b.get("observations"), list):
        obs_count = len(b["observations"])
    if obs_count == 0 or b.get("status") == "unavailable" or b.get("unavailable_reason"):
        raw_reason = (
            b.get("unavailable_reason")
            or b.get("reason")
            or net.get("unavailable_reason")
            or b.get("sharpe_undefined_reason")
            or net.get("sharpe_undefined_reason")
            or "zero_observations"
        )
        reason = str(raw_reason)
        if obs_count == 0 and "zero_observations" not in reason:
            reason = f"zero_observations:{reason}" if reason else "zero_observations"
        out: dict[str, Any] = {
            "member_id": str(mid),
            "observation_count": 0 if obs_count is None else int(obs_count),
            "status": "unavailable",
            "unavailable_reason": reason,
        }
        for k in ("total_return", "sharpe_ratio", "max_drawdown", "marks_complete", "as_of"):
            val = net.get(k) if k in net else b.get(k)
            if k in b or k in net:
                out[k] = val
        subj = {
            "member_id": str(mid),
            "observation_count": 0 if obs_count is None else int(obs_count),
            "status": "unavailable",
            "unavailable_reason": reason,
        }
        return (
            json.dumps(out, separators=(",", ":"), ensure_ascii=False, default=str),
            reason,
            _bound_subject_fields(subj, budgets),
        )
    subj_ok: dict[str, Any] = {"member_id": str(mid)}
    if obs_count is not None:
        subj_ok["observation_count"] = int(obs_count)
    bulky = {"return_series", "returns", "fills", "fill_gaps", "dates", "underlyings", "envelope_checksum", "checksum"}
    if any(k in b for k in bulky):
        compact = {k: v for k, v in b.items() if k not in bulky}
        if isinstance(compact.get("net_of_costs"), Mapping):
            compact["net_of_costs"] = {k: v for k, v in compact["net_of_costs"].items() if k not in bulky}
        return (
            json.dumps(compact, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str),
            None,
            _bound_subject_fields(subj_ok, budgets),
        )
    return _clip(b, budgets.max_excerpt_chars), None, _bound_subject_fields(subj_ok, budgets)


def _facts(subject: Subject, owners: Owners, budgets: Budgets, g: _Group) -> Subject:
    tenant = subject.tenant_id
    q = urllib.parse.quote
    resolved_entries: list[dict] = []
    all_member_refs = tuple(dict.fromkeys(subject.member_artifact_refs))
    if len(all_member_refs) > budgets.max_items_per_group:
        g.truncated = True
    member_refs = all_member_refs[: budgets.max_items_per_group]
    for ref in member_refs:
        try:
            raw = http_json(owners.registry, f"/api/registry/entries/{q(ref, safe='')}", tenant_id=tenant)
            excerpt, subj_fields, e = _summarize_registry_entry(raw, budgets)
            resolved_entries.append(e)
            g.items.append(_item("facts", "registry_entry", "registry", ref, excerpt,
                score=None, mode="owner_read", budgets=budgets,
                subject_fields=subj_fields))
        except OwnerUnavailable as exc:
            g.missing(f"registry:{ref}", exc.reason)
    all_backtest_refs = tuple(dict.fromkeys(subject.backtest_run_refs))
    if len(all_backtest_refs) > budgets.max_items_per_group:
        g.truncated = True
    backtest_refs = all_backtest_refs[: budgets.max_items_per_group]
    for run in backtest_refs:
        try:
            r = http_json(owners.research, f"/api/research-orchestrator/backtest-runs/{q(run, safe='')}/owner-binding",
                          tenant_id=tenant)
            g.items.append(_item("facts", "backtest_gate_verdict", "research", run, {
                "status": r.get("status"), "gate_verdict": r.get("gate_verdict"),
                "evaluation_digest": r.get("evaluation_digest"), "dataset_id": r.get("dataset_id")},
                score=None, mode="owner_read", budgets=budgets))
        except OwnerUnavailable as exc:
            g.missing(f"research:{run}", exc.reason)
    pool: Any = None
    try:
        pool = http_json(owners.pool, f"/api/personas/{q(subject.persona_id, safe='')}/strategy-pool", tenant_id=tenant)
        pool_excerpt, pool_subj = _summarize_strategy_pool(pool, budgets)
        g.items.append(_item("facts", "strategy_pool", "persona",
                             f"{subject.persona_id}@{(pool or {}).get('pool_version', 'current')}",
                             pool_excerpt, score=None, mode="owner_read", budgets=budgets,
                             subject_fields=pool_subj))
    except OwnerUnavailable as exc:
        g.missing("persona_pool", exc.reason)
    if subject.decision_type == "consult" and not all_member_refs and isinstance(pool, Mapping):
        pool_refs: list[str] = []
        for m in pool.get("members") or []:
            if not isinstance(m, Mapping):
                continue
            if str(m.get("stage") or "active").strip().lower() == "removed":
                continue
            ref = str(m.get("artifact_ref") or m.get("member_id") or m.get("artifact_id") or "").strip()
            if ref and ref not in pool_refs:
                pool_refs.append(ref)
        if pool_refs:
            all_member_refs = tuple(pool_refs)
            if len(all_member_refs) > budgets.max_items_per_group:
                g.truncated = True
            member_refs = all_member_refs[: budgets.max_items_per_group]
            subject = replace(subject, member_artifact_refs=member_refs)
            for ref in member_refs:
                try:
                    raw = http_json(owners.registry, f"/api/registry/entries/{q(ref, safe='')}", tenant_id=tenant)
                    excerpt, subj_fields, e = _summarize_registry_entry(raw, budgets)
                    resolved_entries.append(e)
                    g.items.append(_item("facts", "registry_entry", "registry", ref, excerpt,
                        score=None, mode="owner_read", budgets=budgets,
                        subject_fields=subj_fields))
                except OwnerUnavailable as exc:
                    g.missing(f"registry:{ref}", exc.reason)
    binding_id = subject.persona_capital_binding_id
    if not binding_id and resolved_entries:
        bindings = {
            str((e.get("metadata") or {}).get("persona_capital_binding_id") or "").strip()
            for e in resolved_entries
            if isinstance(e.get("metadata"), Mapping)
            and str((e.get("metadata") or {}).get("persona_capital_binding_id") or "").strip()
            and (e.get("metadata") or {}).get("persona_id") in (None, "", subject.persona_id)
            and e.get("owner_tenant", e.get("tenant_id")) in (None, "", tenant, "__builtin__")
        }
        if len(bindings) == 1:
            binding_id = next(iter(bindings))
            subject = replace(subject, persona_capital_binding_id=binding_id)
    if not binding_id and isinstance(pool, Mapping):
        pool_binding = str(pool.get("persona_capital_binding_id") or "").strip()
        if pool_binding:
            binding_id = pool_binding
            subject = replace(subject, persona_capital_binding_id=binding_id)
    if resolved_entries and subject.decision_type == "consult" and subject.strategy_family in _PLACEHOLDER_FAMILIES:
        families = []
        underlyings = list(subject.underlyings)
        instrument_class = subject.instrument_class
        for e in resolved_entries:
            meta = e.get("metadata") if isinstance(e.get("metadata"), Mapping) else {}
            art = meta.get("strategy_artifact") if isinstance(meta.get("strategy_artifact"), Mapping) else {}
            fam = str(e.get("strategy_id") or art.get("strategy_id") or "").strip()
            if fam and fam not in families:
                families.append(fam)
            params = art.get("parameters") if isinstance(art.get("parameters"), Mapping) else {}
            for u in list(meta.get("underlyings") or []) + [str(s).split(".")[0] for s in (params.get("symbols") or []) if s]:
                u_str = str(u).strip()
                if u_str and u_str not in underlyings:
                    underlyings.append(u_str)
            if not instrument_class and meta.get("instrument_class"):
                instrument_class = str(meta["instrument_class"])
        if families:
            subject = replace(
                subject,
                strategy_family=families[0],
                strategy_families=tuple(families[1:]) if len(families) > 1 else subject.strategy_families,
                underlyings=tuple(underlyings),
                instrument_class=instrument_class,
            )
    if binding_id:
        try:
            payload = http_json(owners.telemetry, "/api/telemetry/runtime-summaries", tenant_id=tenant)
            rows = [r for r in (payload or {}).get("summaries", [])
                    if r.get("persona_capital_binding_id") == binding_id
                    and r.get("tenant_id") == tenant]
            if len(rows) != 1:
                g.missing("telemetry", "own_paper_telemetry_missing_or_ambiguous")
            else:
                wanted = set(member_refs)
                seen_books: set[str] = set()
                for b in rows[0].get("member_virtual_books") or []:
                    mid = b.get("member_id") or b.get("artifact_id")
                    if wanted and mid not in wanted and b.get("artifact_id") not in wanted:
                        continue
                    seen_books.add(str(mid))
                    if b.get("artifact_id"):
                        seen_books.add(str(b["artifact_id"]))
                    book_excerpt, unavail_reason, book_subj = _summarize_virtual_book(b, mid, budgets)
                    g.items.append(_item("facts", "member_virtual_book", "telemetry", mid, book_excerpt,
                                         score=None, mode="owner_read", budgets=budgets,
                                         subject_fields=book_subj))
                    if unavail_reason:
                        g.missing(f"telemetry:virtual_book:{mid}", unavail_reason)
                for ref in member_refs:
                    if ref not in seen_books:
                        g.missing(f"telemetry:virtual_book:{ref}", "virtual_book_source_missing")
        except OwnerUnavailable as exc:
            g.missing("telemetry", exc.reason)
    else:
        g.missing("telemetry", "persona_capital_binding_id_not_supplied")
    for e in resolved_entries:
        g.known_underlyings.extend(c for c in _entry_underlyings(e) if c not in g.known_underlyings)
        kind = _entry_mechanism(e)
        if kind and kind not in g.known_mechanisms:
            g.known_mechanisms.append(kind)
    return subject


# ---- memory ------------------------------------------------------------------

def _memory_hits(owners: Owners, subject: Subject, caller: Caller, *, scope: str, query: str,
                 tags: Sequence[str], limit: int, roles: Optional[Sequence[str]] = None,
                 memory_type: str = "") -> dict:
    params = [("actor_id", caller.actor_id), ("session_id", caller.session_id), ("scope", scope),
              ("query", query), ("limit", str(limit))]
    params += [("actor_roles", r) for r in (roles or caller.actor_roles)]
    if scope != "institutional":
        params.append(("persona_id", subject.persona_id))
        params.append(("session_persona_id", subject.persona_id))
    params += [("tags", t) for t in tags]
    params += [("subject_anchors", a) for a in subject_anchors(subject)]
    if memory_type:
        params.append(("memory_type", memory_type))
    return http_json(owners.memory, "/api/memory/retrieve", tenant_id=subject.tenant_id, params=params) or {}


def _memory_item(group: str, hit: dict, budgets: Budgets, layer: str, response: dict) -> dict:
    entry = hit.get("entry") or {}
    sid = entry.get("memory_id") or entry.get("entry_id") or ""
    content = entry.get("content") or {}
    text = (content.get("summary") or content.get("headline") or content.get("body") or content)
    # The route does not yet report retrieval mode on every deployment; say so
    # instead of guessing (MEMORY-INDEX-PROJECTION adds it).
    mode = str(hit.get("retrieval_mode") or response.get("retrieval_mode") or "unreported")
    llm_layers = str(hit.get("llm_layers") or response.get("llm_layers") or "unreported")
    return _item(group, f"memory_{layer}", "memory", sid, text,
                 score=hit.get("relevance_score"), mode=mode, budgets=budgets,
                 subject_fields={"tags": list(content.get("tags") or []),
                                 "memory_type": entry.get("memory_type") or entry.get("knowledge_type")},
                 memory_layer=layer, relevance_scope=entry.get("relevance_scope"),
                 source_event_id=entry.get("source_event_id"), llm_layers=llm_layers)


def _decision_matches(subject: Subject, entry: Mapping[str, Any]) -> bool:
    etags = {str(t).strip().lower() for t in ((entry.get("content") or {}).get("tags") or []) if str(t).strip()}
    decisions = {t for t in etags if t.startswith("decision:")}
    return not decisions or f"decision:{subject.decision_type.strip().lower()}" in decisions


def _lessons(subject: Subject, caller: Caller, owners: Owners, budgets: Budgets, g: _Group) -> None:
    query, tags = lesson_query(subject)
    limit = budgets.max_items_per_group
    own = bool(caller.persona_id) and caller.persona_id == subject.persona_id
    seen: set = set()

    def add(hits: Iterable[dict], layer: str, response: dict, *, allow_private: bool) -> None:
        for hit in hits:
            entry = hit.get("entry") or {}
            if not _decision_matches(subject, entry):
                continue
            if hit.get("type") == "persona":
                if entry.get("persona_id") != subject.persona_id:
                    continue  # never another persona's memory
                if entry.get("relevance_scope") != _COMMITTEE_SCOPE and not allow_private:
                    continue  # private items only for the persona itself
            it = _memory_item("lessons", hit, budgets, layer, response)
            if it["item_id"] not in seen:
                seen.add(it["item_id"])
                g.items.append(it)

    # Always send the caller's own verified roles (never invent one: the route
    # rejects roles beyond the verified token).  Committee visibility is
    # enforced here: non-persona callers only keep persona_and_committee items.
    plans = [("institutional", caller.actor_roles), ("persona", caller.actor_roles)]
    for scope, roles in plans:
        try:
            resp = _memory_hits(owners, subject, caller, scope=scope, query=query, tags=tags,
                                limit=limit, roles=roles)
            if scope == "institutional":
                add(resp.get("hits", []), "institutional", resp, allow_private=False)
            else:
                for hit in resp.get("hits", []):
                    shared = (hit.get("entry") or {}).get("relevance_scope") == _COMMITTEE_SCOPE
                    add([hit], "committee_shared" if shared else "persona_private", resp,
                        allow_private=own)
        except OwnerUnavailable as exc:
            g.missing(f"memory:{'persona' if scope == 'persona' else scope}", exc.reason)
    if not own:
        g.unavailable.append({"owner": "memory:persona_private", "reason": "caller_is_not_the_persona",
                              "expected": True})
    g.items.sort(key=lambda i: -(i["retrieval_score"] or 0.0))


# ---- similar history ---------------------------------------------------------

def _history(subject: Subject, caller: Caller, owners: Owners, budgets: Budgets, g: _Group) -> None:
    tenant, q = subject.tenant_id, urllib.parse.quote
    all_families = tuple(dict.fromkeys(f for f in (subject.strategy_family, *subject.strategy_families) if f))
    if len(all_families) > budgets.max_items_per_group:
        g.truncated = True
    for family in all_families[: budgets.max_items_per_group]:
        try:
            entries = http_json(owners.registry, f"/api/registry/strategies/{q(family, safe='')}/entries",
                                tenant_id=tenant) or []
            for e in entries:
                e = e.get("entry", e)
                if str(e.get("artifact_state")) != "retired" or e.get("registry_id") in subject.member_artifact_refs:
                    continue
                g.items.append(_item("similar_history", "retired_strategy", "registry", e.get("registry_id"), {
                    "strategy_id": e.get("strategy_id"), "version": e.get("version"),
                    "evaluation_summary": e.get("evaluation_summary")},
                    score=None, mode="owner_read", budgets=budgets,
                    subject_fields={"strategy_id": e.get("strategy_id")}))
        except OwnerUnavailable as exc:
            g.missing("registry:strategy_family", exc.reason)
    try:
        versions = http_json(owners.pool, f"/api/personas/{q(subject.persona_id, safe='')}/strategy-pool/versions",
                             tenant_id=tenant) or {}
        for i, ref in enumerate(versions.get("refusals") or []):
            g.items.append(_item("similar_history", "pool_refusal", "persona",
                                 (ref or {}).get("refusal_id") or f"{subject.persona_id}#refusal{i}", ref,
                                 score=None, mode="owner_read", budgets=budgets))
        removed = 0
        for ver in versions.get("versions") or []:
            for m in (ver or {}).get("members") or []:
                if str((m or {}).get("stage")) != "removed" or removed >= budgets.max_items_per_group:
                    continue
                removed += 1
                ref = m.get("artifact_ref") or m.get("artifact_id") or m.get("member_id") or f"removed{removed}"
                g.items.append(_item("similar_history", "removed_member", "persona",
                                     f"{subject.persona_id}@v{(ver or {}).get('pool_version', '?')}:{ref}", {
                                         "artifact_ref": ref, "removal_reason": m.get("removal_reason"),
                                         "pool_version": (ver or {}).get("pool_version"),
                                         "risk_weight": m.get("risk_weight")},
                                     score=None, mode="owner_read", budgets=budgets))
    except OwnerUnavailable as exc:
        g.missing("persona_pool_versions", exc.reason)
    query, tags = lesson_query(subject)
    try:  # negative memory: institutional entries tagged negative_memory
        resp = _memory_hits(owners, subject, caller, scope="institutional", query=query,
                            tags=[*tags, "negative_memory"], limit=budgets.max_items_per_group)
        subject_tags = {t.lower() for t in tags if t.startswith(("family:", "underlying:", "dataset:"))}
        for hit in resp.get("hits", []):
            if hit.get("type") == "persona":
                continue  # negative history only consumes the institutional read
            etags = {str(t).strip().lower() for t in ((hit.get("entry") or {}).get("content") or {}).get("tags") or []}
            # require an actual negative marker AND subject relevance (not just the OR-matched marker)
            if "negative_memory" not in etags or not (etags & subject_tags) or not _decision_matches(subject, hit.get("entry") or {}):
                continue
            g.items.append(_memory_item("similar_history", hit, budgets, "negative_memory", resp))
    except OwnerUnavailable as exc:
        g.missing("memory:negative_memory", exc.reason)


# ---- evidence ----------------------------------------------------------------

def _claim_strings(raw: Any) -> list[str]:
    if isinstance(raw, str):
        values = [s.strip() for s in raw.split(",") if s.strip()]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(s).strip() for s in raw if str(s).strip()]
    else:
        values = []
    return list(dict.fromkeys(values))


def _search_token_claims(endpoint: Optional[OwnerEndpoint]) -> dict[str, Any]:
    token = str(getattr(endpoint, "token", "") or "").strip()
    if token.startswith(("Bearer ", "bearer ")):
        token = token.split(None, 1)[1].strip()
    parts = token.split(".")
    if len(parts) == 3 and all(parts):
        try:
            padded = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
            if isinstance(claims, Mapping):
                return dict(claims)
        except Exception:
            pass
    return {}


def _search_caller_identity(endpoint: Optional[OwnerEndpoint], caller: Caller) -> tuple[str, list[str]]:
    claims = _search_token_claims(endpoint)
    if claims:
        actor = str(claims.get("actor_id") or claims.get("sub") or claims.get("service") or "").strip()
        raw_roles = claims.get("roles") if claims.get("roles") is not None else claims.get("role")
        roles = _claim_strings(raw_roles)
        if actor and roles:
            return actor, roles
        if actor:
            return actor, list(caller.actor_roles)
    return caller.actor_id, list(caller.actor_roles)


def _search_caller_grants(endpoint: Optional[OwnerEndpoint]) -> tuple[list[str], list[str], list[str]]:
    """Return (access_scopes, license_scopes, entitlements) for CaseFile Search calls.

    Keeps the standard CaseFile access_scopes request so Search cryptographically
    rejects under-scoped tokens with HTTP 403. Presents the token's own
    license_scopes/entitlements when explicitly claimed, staying on the baseline
    internal/open + [] ceiling when omitted; Search enforces the verified token
    as an upper bound on every request.
    """
    claims = _search_token_claims(endpoint)
    access_scopes = list(CASE_FILE_SEARCH_ACCESS_SCOPES)

    if claims.get("license_scopes") is not None:
        license_scopes = _claim_strings(claims.get("license_scopes"))
    else:
        license_scopes = list(CASE_FILE_SEARCH_LICENSE_SCOPES)

    if claims.get("entitlements") is not None:
        entitlements = _claim_strings(claims.get("entitlements"))
    else:
        entitlements = []

    return access_scopes, license_scopes, entitlements


_ALLOWED_SEARCH_INCOMPLETE_REASONS = frozenset({
    "refill_time_budget_exceeded",
    "refill_round_limit_reached",
    "refill_excluded_id_cap_reached",
})


_MAX_SOURCE_EVENT_CHARS = 256
CASE_FILE_SEARCH_PURPOSE = "decision_case_file"
CASE_FILE_SEARCH_SOURCE_TYPES = ("news", "social", "paper", "filing", "macro", "internal_note")
CASE_FILE_SEARCH_ENVIRONMENT = "paper"
CASE_FILE_SEARCH_ACCESS_SCOPES = ("operator", "research", "public")
CASE_FILE_SEARCH_LICENSE_SCOPES = ("internal", "open")
CASE_FILE_SEARCH_SENSITIVITY_SCOPES = ("public", "internal")
CITATION_RESOLVE_PATH = "/api/search/v2/citations/resolve"
CITATION_RESOLVE_MAX_REPLY_BYTES = 65536
_CITATION_REASON_MAP = {
    "test_origin": "test_source_forbidden",
    "bundle_mismatch": "search_source_bundle_mismatch",
    "citation_not_accessible": "search_source_not_accessible",
    "source_type": "search_source_type_ineligible",
    "missing_citation": "search_source_missing_citation",
}


def search_owner_from_env(
    env: Optional[Mapping[str, str]] = None,
    *,
    persona_reader: bool = False,
) -> Optional[OwnerEndpoint]:
    """Resolve the existing CaseFile Search endpoint using configured credentials only."""
    token_keys = {"search": "PERSONA_SEARCH_SERVICE_TOKEN"} if persona_reader else None
    return Owners.from_env(env, token_keys=token_keys).search


def resolve_search_citation(
    endpoint: Optional[OwnerEndpoint],
    *,
    knowledge_object_id: str,
    evidence_bundle_id: str,
    tenant_id: str,
    persona_id: str = "committee",
    timeout: Optional[float] = None,
    max_reply_bytes: int = CITATION_RESOLVE_MAX_REPLY_BYTES,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Bounded exact-identity citation eligibility check via authenticated Search.

    Reuses the CaseFile Search endpoint, principal identity, purpose, source
    types and shared visibility rules. Never returns raw source text, URLs or
    upstream exception bodies.
    """
    ko_id = str(knowledge_object_id or "").strip()
    bundle_id = str(evidence_bundle_id or "").strip()
    tenant = str(tenant_id or "").strip()
    effective_persona = str(persona_id or "").strip() or "committee"
    if not ko_id or len(ko_id) > 256 or not bundle_id or len(bundle_id) > 256 or not tenant:
        raise ValueError("search_source_identity_unavailable")
    if endpoint is None or not endpoint.base_url or not endpoint.token:
        raise ValueError("search_source_owner_unconfigured")

    effective_timeout = search_timeout_seconds(env) if timeout is None else float(timeout)
    if effective_timeout <= 0 or effective_timeout != effective_timeout:
        raise ValueError("search_source_read_budget_exceeded")
    effective_timeout = min(effective_timeout, SEARCH_TIMEOUT_BOUNDS[1])

    request_id = f"cite-{hashlib.sha256(f'{tenant}:{ko_id}:{bundle_id}'.encode('utf-8')).hexdigest()[:16]}"
    actor_ref, role_refs = _search_caller_identity(
        endpoint,
        Caller(actor_id="case-file-citation-reader", actor_roles=("researcher",), session_id=request_id),
    )
    access_scopes, license_scopes, entitlements = _search_caller_grants(endpoint)
    body = {
        "schema_version": "governed_search_citation_request.v1",
        "request_id": request_id,
        "trace_id": request_id,
        "knowledge_object_id": ko_id,
        "evidence_bundle_id": bundle_id,
        "actor_ref": actor_ref,
        "role_refs": role_refs,
        "purpose": CASE_FILE_SEARCH_PURPOSE,
        "persona_id": effective_persona,
        "workspace_id": tenant,
        "source_types": list(CASE_FILE_SEARCH_SOURCE_TYPES),
        "environment": CASE_FILE_SEARCH_ENVIRONMENT,
        "require_citations": True,
        "shared_visibility_only": True,
        "access_context": {
            "actor_ref": actor_ref,
            "persona_id": effective_persona,
            "workspace_id": tenant,
            "role_refs": role_refs,
            "environment": CASE_FILE_SEARCH_ENVIRONMENT,
            "access_scopes": access_scopes,
            "license_scopes": license_scopes,
            "sensitivity_scopes": list(CASE_FILE_SEARCH_SENSITIVITY_SCOPES),
            "entitlements": entitlements,
            "tenant_id": tenant,
        },
    }
    raw_token = endpoint.token.strip()
    auth_header = raw_token if raw_token.lower().startswith("bearer ") else f"Bearer {raw_token}"
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    headers = {
        "Authorization": auth_header,
        "X-Tenant-Id": tenant,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    request = urllib.request.Request(
        endpoint.base_url.rstrip("/") + CITATION_RESOLVE_PATH,
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=effective_timeout) as response:
            raw = response.read(max_reply_bytes + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 504:
            raise ValueError("search_source_read_budget_exceeded") from None
        raise ValueError(f"search_source_owner_http_{exc.code}") from None
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if _is_timeout(exc):
            raise ValueError("search_source_read_budget_exceeded") from None
        raise ValueError("search_source_owner_unavailable") from None

    if len(raw) > max_reply_bytes:
        raise ValueError("search_source_response_budget_exceeded")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise ValueError("search_source_owner_invalid_response") from None
    if not isinstance(payload, Mapping):
        raise ValueError("search_source_owner_invalid_response")
    if (
        payload.get("knowledge_object_id") != ko_id
        or payload.get("evidence_bundle_id") != bundle_id
        or payload.get("shared_visibility") is not True
        or not isinstance(payload.get("eligible"), bool)
    ):
        raise ValueError("search_source_owner_invalid_response")

    if payload["eligible"] is True:
        if payload.get("reason") is not None:
            raise ValueError("search_source_owner_invalid_response")
        source_type = payload.get("source_type")
        if source_type not in CASE_FILE_SEARCH_SOURCE_TYPES:
            raise ValueError("search_source_owner_invalid_response")
        return {
            "eligible": True,
            "knowledge_object_id": ko_id,
            "evidence_bundle_id": bundle_id,
            "source_type": source_type,
        }

    mapped_reason = _CITATION_REASON_MAP.get(str(payload.get("reason") or "").strip())
    if not mapped_reason:
        raise ValueError("search_source_owner_invalid_response")
    return {
        "eligible": False,
        "knowledge_object_id": ko_id,
        "evidence_bundle_id": bundle_id,
        "reason": mapped_reason,
    }


def source_event_ref(value: Any) -> Optional[str]:
    """A caller-owned durable event id, or None when absent or not a usable reference.

    None leaves the existing Search attribution reason (``missing:source_event_id``)
    in place instead of inventing or defaulting an id.
    """
    if not isinstance(value, str):
        return None
    ref = value.strip()
    if not ref or len(ref) > _MAX_SOURCE_EVENT_CHARS or not ref.isprintable() or any(c.isspace() for c in ref):
        return None
    return ref


def _persona_instruments_reader(owners: Owners, subject: Subject) -> Callable[[], list]:
    """One narrow owner read of the persona's watched instruments; a failure means "none known"."""
    def read() -> list:
        try:
            body = http_json(owners.pool, f"/api/personas/{urllib.parse.quote(subject.persona_id, safe='')}/instruments",
                             tenant_id=subject.tenant_id)
        except OwnerUnavailable:
            return []
        items = body.get("instruments") if isinstance(body, Mapping) else None
        return list(items) if isinstance(items, list) else []
    return read


_EVIDENCE_TEST_MARKERS = ("e2e", "l12-e2e", "synthetic", "test-origin", "fixture")
_EXPLICIT_TEST_MARKER_RE = re.compile(r"(?<![a-z0-9])(?:l12-e2e|e2e|synthetic|test-origin|fixture)(?![a-z0-9])", re.I)
_EXPLICIT_STRONG_REF_MARKER_RE = re.compile(r"(?<![a-z0-9])(?:l12-e2e|test-origin)(?![a-z0-9])", re.I)
_EXPLICIT_TEST_REF_PREFIXES = (
    "fixture://",
    "synthetic://",
    "test-origin://",
    "e2e://",
    "test://",
    "urn:pantheon:l12-e2e:",
    "urn:pantheon:e2e:",
    "urn:pantheon:fixture:",
    "urn:pantheon:synthetic:",
    "urn:pantheon:test-origin:",
)
_EXPLICIT_TEST_CONNECTOR_PREFIXES = ("conn-l12-e2e-", "hosted-all12-")
_EXPLICIT_TEST_DATA_ORIGINS = frozenset({"test", "fixture", "synthetic", "test-origin", "e2e"})
_EXPLICIT_TEST_METADATA_KEYS = ("e2e_task_id", "e2e_run_token")
_EXPLICIT_TEST_PROVIDER_MARKER = "l12 deployed e2e"
_DEDUPE_REF_PREFIXES = ("url:", "content:", "doi:", "repo:")
_TRACKING_QUERY_PARAMS = frozenset({"fbclid", "gclid"})


def _is_test_excerpt(item: Mapping[str, Any]) -> bool:
    blob = " ".join(
        str(item.get(k) or "") for k in ("item_id", "id", "source_id", "text", "summary", "excerpt")
    ).lower()
    return any(marker in blob for marker in _EVIDENCE_TEST_MARKERS)


def _has_visible_test_id(item: Mapping[str, Any]) -> bool:
    """True when both case-file and cited-evidence probes detect the test marker on the item's id."""
    blob = " ".join(str(item.get(k) or "") for k in ("item_id", "source_id")).lower()
    return any(marker in blob for marker in _EVIDENCE_TEST_MARKERS)


def _is_explicit_test_ref(value: Any) -> bool:
    low = str(value or "").strip().lower()
    if not low:
        return False
    unwrapped = low
    for prefix in _DEDUPE_REF_PREFIXES:
        if unwrapped.startswith(prefix):
            unwrapped = unwrapped[len(prefix):]
            break
    if low.startswith(_EXPLICIT_TEST_REF_PREFIXES) or unwrapped.startswith(_EXPLICIT_TEST_REF_PREFIXES):
        return True
    if _EXPLICIT_STRONG_REF_MARKER_RE.search(unwrapped):
        return True
    if not unwrapped.startswith(("http://", "https://")) and _EXPLICIT_TEST_MARKER_RE.search(unwrapped):
        return True
    return False


def _has_explicit_test_provenance(mapping: Any) -> bool:
    if not isinstance(mapping, Mapping):
        return False
    if mapping.get("is_test") is True or mapping.get("test_only") is True or mapping.get("_index_test_origin") is True:
        return True
    if str(mapping.get("data_origin") or "").strip().lower() in _EXPLICIT_TEST_DATA_ORIGINS:
        return True
    connector_id = str(mapping.get("connector_id") or "").strip()
    if connector_id and (
        connector_id.lower().startswith(_EXPLICIT_TEST_CONNECTOR_PREFIXES)
        or _EXPLICIT_TEST_MARKER_RE.search(connector_id)
    ):
        return True
    if any(mapping.get(k) for k in _EXPLICIT_TEST_METADATA_KEYS):
        return True
    if _EXPLICIT_TEST_PROVIDER_MARKER in str(mapping.get("provider") or "").lower():
        return True
    return False


def _is_raw_test_source(
    sid: Any,
    matched: Mapping[str, Any],
    result: Mapping[str, Any],
    raw_excerpt: Any,
) -> bool:
    # Check 1: probe parity + pre-clip raw text.
    probe_blob = " ".join(
        str(v)
        for v in (
            sid,
            matched.get("excerpt"),
            matched.get("text"),
            matched.get("summary"),
            result.get("answer_context"),
            raw_excerpt,
        )
        if v is not None
    ).lower()
    if any(marker in probe_blob for marker in _EVIDENCE_TEST_MARKERS):
        return True

    # Check 2: explicit provenance flags and source/content references.
    for mapping in (matched, result, matched.get("metadata"), result.get("metadata")):
        if _has_explicit_test_provenance(mapping):
            return True
    for ref_key in ("source_dedupe_key", "canonical_url", "source_url", "url", "content_ref", "page_ref"):
        if _is_explicit_test_ref(matched.get(ref_key)) or _is_explicit_test_ref(result.get(ref_key)):
            return True

    # Check 3: token-bounded check on extra raw identifiers (avoid matching hex hash substrings like e2e).
    for raw_id in (
        matched.get("item_id"),
        matched.get("id"),
        matched.get("object_id"),
        matched.get("knowledge_object_id"),
        matched.get("evidence_id"),
        matched.get("evidence_item_id"),
        matched.get("source_id"),
        result.get("result_id"),
        result.get("evidence_bundle_id"),
    ):
        if raw_id is not None and _EXPLICIT_TEST_MARKER_RE.search(str(raw_id)):
            return True
    return False


def _normalize_page_ref(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith(("url:http://", "url:https://")):
        raw = raw[4:]
    if raw.lower().startswith(("http://", "https://")):
        try:
            parts = urllib.parse.urlsplit(raw)
            scheme = parts.scheme.lower()
            host = (parts.hostname or "").lower()
            if host:
                port = parts.port
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
                    netloc = f"{host}:{port}"
                else:
                    netloc = host
                if parts.username is not None:
                    auth = urllib.parse.quote(parts.username, safe="")
                    if parts.password is not None:
                        auth += ":" + urllib.parse.quote(parts.password, safe="")
                    netloc = f"{auth}@{netloc}"
                path = parts.path or "/"
                if path != "/":
                    path = path.rstrip("/") or "/"
                query_pairs = [
                    (k, v)
                    for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                    if k.lower() not in _TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
                ]
                query_pairs.sort()
                query = urllib.parse.urlencode(query_pairs)
                # Preserve URL fragments so distinct forum/board post fragments stay separate pages.
                return urllib.parse.urlunsplit((scheme, netloc, path, query, parts.fragment))
        except ValueError:
            return raw
    return raw


def _evidence_page_key(item: Mapping[str, Any]) -> str:
    citations = item.get("citations")
    first_citation = citations[0] if isinstance(citations, list) and citations else None
    for value in (item.get("page_ref"), first_citation, item.get("source_id")):
        norm = _normalize_page_ref(value)
        if norm:
            return "ref:" + norm
    return "item:" + str(item.get("item_id") or "")


def _raw_evidence_page_key(item: Mapping[str, Any]) -> str:
    """Exact probe-parity page key (without URL normalization) for inflation safety checks."""
    citations = item.get("citations")
    first_citation = citations[0] if isinstance(citations, list) and citations else None
    for value in (item.get("page_ref"), first_citation, item.get("source_id")):
        if value:
            return "ref:" + str(value)
    return "item:" + str(item.get("item_id") or "")


def _evidence_text_key(item: Mapping[str, Any]) -> str:
    return " ".join(str(item.get("excerpt") or "").lower().split())


def _matched_evidence_term(excerpt: str, terms: Sequence[str]) -> Optional[str]:
    body = str(excerpt or "").lower()
    return next((t for t in terms if t and t.lower() in body), None)


def _first_non_empty_text(*values: Any) -> Any:
    first_present: Any = None
    for val in values:
        if val is None:
            continue
        if first_present is None:
            first_present = val
        if not isinstance(val, str) or val.strip():
            return val
    return "" if first_present is None else first_present


def _select_evidence_excerpt(raw: Any, limit: int, terms: Sequence[str]) -> str:
    s = raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True, default=str, ensure_ascii=False)
    s = " ".join(s.split())
    if len(s) <= limit:
        return s
    prefix = _clip(s, limit)
    if not terms or _matched_evidence_term(prefix, terms) is not None:
        return prefix
    lowered = s.lower()
    found: Optional[tuple[int, int]] = None
    for term in terms:
        t_low = term.lower()
        if not t_low:
            continue
        pos = lowered.find(t_low)
        if pos >= 0 and (found is None or pos < found[0]):
            found = (pos, len(term))
    if found is None:
        return prefix
    hit_pos, hit_len = found
    if limit < hit_len + 2:
        return prefix
    inner = limit - 2
    start = max(0, hit_pos - max(0, (inner - hit_len) // 3))
    if start + inner >= len(s):
        end = len(s)
        start = max(0, end - (limit - 1))
    else:
        end = start + inner
    window = ("…" if start > 0 else "") + s[start:end] + ("…" if end < len(s) else "")
    if len(window) <= limit and _matched_evidence_term(window, terms) is not None:
        return window
    return prefix


def _candidate_score(item: Mapping[str, Any]) -> float:
    score = item.get("retrieval_score")
    return (
        float(score)
        if isinstance(score, (int, float)) and not isinstance(score, bool) and score == score
        else float("-inf")
    )


def _select_evidence_items(candidates: Sequence[dict], terms: Sequence[str]) -> list[dict]:
    best_edge: dict[tuple[str, str], tuple[float, int, dict]] = {}
    for idx, item in enumerate(candidates):
        if _is_test_excerpt(item):
            continue
        text_key = _evidence_text_key(item)
        if not text_key:
            continue
        page_key = _evidence_page_key(item)
        score = _candidate_score(item)
        edge_key = (page_key, text_key)
        prev = best_edge.get(edge_key)
        if prev is None or (-score, idx) < (-prev[0], prev[1]):
            best_edge[edge_key] = (score, idx, item)

    adj: dict[str, list[tuple[str, float, int, dict]]] = {}
    text_matched: dict[str, bool] = {}
    for (page_key, text_key), (score, idx, item) in best_edge.items():
        adj.setdefault(text_key, []).append((page_key, score, idx, item))
        if text_key not in text_matched:
            text_matched[text_key] = _matched_evidence_term(str(item.get("excerpt") or ""), terms) is not None

    text_meta: dict[str, tuple[int, float, int]] = {}
    for text_key, edges in adj.items():
        edges.sort(key=lambda e: (-e[1], e[2]))
        text_meta[text_key] = (0 if text_matched[text_key] else 1, -edges[0][1], edges[0][2])

    # Transversal matroid order: matching texts first maximizes both match count and cardinality.
    ordered_texts = sorted(adj, key=lambda tk: text_meta[tk])
    page_to_text: dict[str, str] = {}
    text_to_edge: dict[str, tuple[str, float, int, dict]] = {}

    def augment(text_key: str, visited_pages: set[str]) -> bool:
        for edge in adj[text_key]:
            page_key = edge[0]
            if page_key in visited_pages or page_key in page_to_text:
                continue
            page_to_text[page_key] = text_key
            text_to_edge[text_key] = edge
            return True
        for edge in adj[text_key]:
            page_key = edge[0]
            if page_key in visited_pages:
                continue
            visited_pages.add(page_key)
            other_text = page_to_text[page_key]
            if augment(other_text, visited_pages):
                page_to_text[page_key] = text_key
                text_to_edge[text_key] = edge
                return True
        return False

    for text_key in ordered_texts:
        augment(text_key, set())

    selected_edges = sorted(
        text_to_edge.values(),
        key=lambda e: (0 if text_matched[_evidence_text_key(e[3])] else 1, -e[1], e[2]),
    )
    selected = [edge[3] for edge in selected_edges]
    selected_item_ids = {str(item.get("item_id") or "") for item in selected}
    selected_texts = {_evidence_text_key(item) for item in selected}
    selected_raw_pages = {_raw_evidence_page_key(item) for item in selected}

    fallback_tail: list[tuple[int, float, int, dict]] = []
    for idx, item in enumerate(candidates):
        if _is_test_excerpt(item):
            continue
        if str(item.get("page_ref") or "").strip():
            continue
        item_id = str(item.get("item_id") or "")
        if item_id in selected_item_ids:
            continue
        text_key = _evidence_text_key(item)
        if not text_key or text_key in selected_texts:
            continue
        if _raw_evidence_page_key(item) not in selected_raw_pages:
            continue
        is_match = _matched_evidence_term(str(item.get("excerpt") or ""), terms) is not None
        fallback_tail.append((0 if is_match else 1, -_candidate_score(item), idx, item))

    fallback_tail.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    for _match_rank, _neg_score, _idx, item in fallback_tail:
        item_id = str(item.get("item_id") or "")
        text_key = _evidence_text_key(item)
        if item_id in selected_item_ids or text_key in selected_texts:
            continue
        selected.append(item)
        selected_item_ids.add(item_id)
        selected_texts.add(text_key)
    return selected


def _evidence(subject: Subject, caller: Caller, owners: Owners, budgets: Budgets, g: _Group,
              facts: Optional[_Group] = None, *, sleep: Callable[[float], None] = time.sleep,
              deadline: Optional[float] = None, clock: Callable[[], float] = time.monotonic) -> None:
    question = build_evidence_question(
        subject,
        registry_underlyings=facts.known_underlyings if facts else (),
        registry_mechanisms=facts.known_mechanisms if facts else (),
        persona_instruments=_persona_instruments_reader(owners, subject))
    query = question["query"]
    g.question = {k: v for k, v in question.items() if k != "query"} | {"search_query": query}
    if not query:
        g.reason = NO_QUESTION_REASON
        g.question = {k: v for k, v in g.question.items() if k != "search_query"}
        return
    actor_ref, role_refs = _search_caller_identity(owners.search, caller)
    access_scopes, license_scopes, entitlements = _search_caller_grants(owners.search)
    body = {"query": query, "keyword_terms": list(question["keyword_terms"]),
            "retrieval_mode": "hybrid", "actor_ref": actor_ref,
            "role_refs": role_refs, "purpose": CASE_FILE_SEARCH_PURPOSE,
            "persona_id": subject.persona_id, "workspace_id": subject.tenant_id,
            "request_id": f"case-file-{caller.session_id}", "trace_id": f"case-file-{caller.session_id}",
            "top_k": budgets.max_items_per_group, "require_citations": True,
            "source_types": list(CASE_FILE_SEARCH_SOURCE_TYPES),
            "access_context": {
                "actor_ref": actor_ref,
                "persona_id": subject.persona_id,
                "workspace_id": subject.tenant_id,
                "role_refs": role_refs,
                "environment": CASE_FILE_SEARCH_ENVIRONMENT,
                "access_scopes": access_scopes,
                "license_scopes": license_scopes,
                "sensitivity_scopes": list(CASE_FILE_SEARCH_SENSITIVITY_SCOPES),
                "entitlements": entitlements,
                "tenant_id": subject.tenant_id,
            },
            # Existing nullable Search query-log attribution fields.
            "caller_decision_type": subject.decision_type,
            "source_event_id": source_event_ref(caller.source_event_id)}
    # Keep the request that was actually sent even when Search returns nothing or is unavailable.
    g.search = {"search_query": query, "search_request_id": body["request_id"]}
    try:
        resp = _search_query(owners.search, tenant_id=subject.tenant_id, body=body, sleep=sleep,
                             deadline=deadline, clock=clock) or {}
    except OwnerUnavailable as exc:
        # Keep only exact refusal codes and the timeout signal the probe already rejects.
        # Other HTTP detail can contain arbitrary owner text.
        reason = exc.reason
        code, _, detail = reason.partition(":")
        if reason == "http_504:search_timeout":
            # The demand snapshot reader classifies by the first reason component.
            reason = "owner_timeout:http_504"
        elif re.fullmatch(r"http_[0-9]{3}", code) and reason not in (
            "http_401:credential_missing", "http_403:authz_denied",
        ):
            timed_out = "timeout" in detail.lower() or "timed out" in detail.lower()
            reason = f"{code}:timeout" if timed_out else code
        g.missing("search_gateway", reason)
        return
    mode = str(resp.get("retrieval_mode") or "unreported")
    terms = [str(t) for t in [*question["keyword_terms"], *question["mechanism_terms"]] if t]
    candidates: list[dict] = []
    visible_test_candidates: list[dict] = []
    for res in resp.get("results") or []:
        matched_list = list(res.get("matched_items") or [])
        if (
            not matched_list
            and isinstance(res.get("answer_context"), str)
            and res["answer_context"].strip()
            and res.get("result_id")
        ):
            matched_list = [{}]
        for m in matched_list:
            sid = (
                m.get("object_id")
                or m.get("knowledge_object_id")
                or m.get("evidence_id")
                or m.get("evidence_item_id")
                or m.get("id")
                or res.get("result_id")
            )
            raw_excerpt = _first_non_empty_text(
                m.get("excerpt"), m.get("text"), m.get("summary"), res.get("answer_context")
            )
            is_raw_test = _is_raw_test_source(sid, m, res, raw_excerpt)
            excerpt = _select_evidence_excerpt(raw_excerpt, budgets.max_excerpt_chars, terms)
            if not excerpt.strip():
                continue
            raw_citations = res.get("citations")
            citations = (
                list(raw_citations)
                if isinstance(raw_citations, (list, tuple)) and raw_citations
                else ([m["citation_label"]] if m.get("citation_label") else [])
            )
            built = _item("evidence", "search_excerpt", "search", sid, excerpt,
                          score=res.get("relevance_score"), mode=mode, budgets=budgets,
                          citations=citations,
                          evidence_bundle_id=res.get("evidence_bundle_id"),
                          subject_fields={"search_query": query},
                          page_ref=_page_ref(m, res))
            if is_raw_test:
                if _has_visible_test_id(built):
                    visible_test_candidates.append(built)
                continue
            candidates.append(built)
    selected = _select_evidence_items(candidates, terms)
    if selected:
        g.items.extend(selected)
    elif visible_test_candidates:
        seen_test_ids: set[str] = set()
        for item in visible_test_candidates:
            item_id = str(item.get("item_id") or "")
            if item_id in seen_test_ids:
                continue
            seen_test_ids.add(item_id)
            g.items.append(item)
    if resp.get("results_incomplete") is True:
        raw_reason = str(resp.get("incomplete_reason") or "").strip()
        reason_code = (
            raw_reason
            if raw_reason in _ALLOWED_SEARCH_INCOMPLETE_REASONS
            else "search_refill_incomplete"
        )
        g.truncated = True
        g.missing("search_gateway", f"search_incomplete:{reason_code}")
    elif not g.items and resp.get("results_incomplete") is False and isinstance(resp.get("results"), list):
        # Record only what the completed Search response proves, before any case budget trimming.
        # A rejection need not be an access denial (e.g. test origins or missing citations).
        rejected = resp.get("rejected_items_count")
        if resp["results"]:
            g.reason = "search_no_usable_excerpt"
        elif type(rejected) is int and rejected >= 0:
            g.reason = "search_candidates_rejected" if rejected else "search_no_results"


def _page_ref(matched: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """Best identity of the page an excerpt came from, so repeated copies of one page can be told apart."""
    for key in ("source_dedupe_key", "canonical_url", "source_url", "url", "content_ref", "source_id"):
        v = str(matched.get(key) or result.get(key) or "").strip()
        if v:
            return v[:256]
    return ""


# ---- composer ----------------------------------------------------------------

def _digest(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def compose_case_file(subject: Subject, caller: Caller, owners: Owners, *,
                      budgets: Budgets = Budgets(),
                      now: Optional[Callable[[], datetime]] = None,
                      record_search_request: bool = False,
                      sleep: Callable[[float], None] = time.sleep,
                      clock: Callable[[], float] = time.monotonic) -> dict:
    """Compose a schema-valid case file; raises CaseFileError when the subject is unusable.

    ``record_search_request`` (meeting composer only) adds the bounded Search request actually sent to the
    evidence group even when it returned nothing; the default output stays exactly schema-conformant.
    ``sleep`` waits out the backoff before the single Search timeout retry; ``clock`` times the
    research-demand budget that bounds that retry."""
    _validate(subject, caller)
    deadline = (clock() + RESEARCH_DEMAND_SEARCH_BUDGET_SECONDS
                if subject.decision_type == "research_demand" else None)
    groups = {n: _Group(n) for n in GROUPS}
    subject = _facts(subject, owners, budgets, groups["facts"]) or subject
    _history(subject, caller, owners, budgets, groups["similar_history"])
    _lessons(subject, caller, owners, budgets, groups["lessons"])
    _evidence(subject, caller, owners, budgets, groups["evidence"], groups["facts"], sleep=sleep,
              deadline=deadline, clock=clock)
    rendered = {n: g.render(budgets, record_search_request) for n, g in groups.items()}
    # total character budget: trim tail items from the largest group until it fits
    def size() -> int:
        return sum(_item_char_size(i) for g in rendered.values() for i in g["items"])
    while size() > budgets.max_total_chars:
        non_empty = [g for g in rendered.values() if g["items"]]
        if not non_empty:
            break
        biggest = max(non_empty, key=lambda g: len(g["items"]))
        biggest["items"].pop()
        biggest["truncated"] = True
    for g in rendered.values():  # re-derive status after trimming
        if not g["items"] and g["status"] in {"ok", "partial"}:
            g["status"] = "unavailable" if g["unavailable"] else "empty"
            if g["status"] == "unavailable" and "reason" not in g:
                g["reason"] = "; ".join(f"{u['owner']}:{u['reason']}" for u in g["unavailable"])
    query, tags = lesson_query(subject)
    body = {
        "schema_version": SCHEMA_VERSION,
        "composed_at": (now or (lambda: datetime.now(timezone.utc)))().replace(microsecond=0).isoformat(),
        "subject": {"decision_type": subject.decision_type, "persona_id": subject.persona_id,
                    "tenant_id": subject.tenant_id, "strategy_family": subject.strategy_family,
                    "underlyings": list(subject.underlyings), "instrument_class": subject.instrument_class,
                    "member_artifact_refs": list(subject.member_artifact_refs),
                    "backtest_run_refs": list(subject.backtest_run_refs),
                    "regime_tag": subject.regime_tag},
        "caller": {"actor_id": caller.actor_id, "is_subject_persona": caller.persona_id == subject.persona_id},
        "lesson_query": {"query": query, "tags": tags},
        "budgets": {"max_items_per_group": budgets.max_items_per_group,
                    "max_excerpt_chars": budgets.max_excerpt_chars,
                    "max_total_chars": budgets.max_total_chars},
        "groups": rendered,
        "execution_may_read": False,
    }
    if subject.strategy_families:
        body["subject"]["strategy_families"] = list(subject.strategy_families)
    if subject.missing_datasets:
        body["subject"]["missing_datasets"] = list(subject.missing_datasets)
    digest = _digest(body)
    return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}
