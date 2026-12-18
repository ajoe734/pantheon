#!/usr/bin/env python3
"""Score retrieval from the recorded query log; never generate or load query sets.

Reads only retrieval_query_log (rows written by the live search request path)
and canonical owner read-only receipts (case-file decisions and Memory
usefulness outcomes) to recover evaluation labels for genuine live queries.
Persona-private rows are read only through an explicit, repeatable --persona
scope: each scope runs in its own read-only RLS context (pantheon.current_persona
set to that persona), so the owner's rows are visible and every other persona's
are not. No RLS bypass exists. Without --persona only non-private rows are read.
Run: python -m services.search.evaluation.run_retrieval_eval --persona <id> ...
(ranx is pinned in services/search/requirements.lock and ships in the search image).
Reports status=unavailable with a reason while fewer than MIN_QUERIES real
labelled queries exist or when the set looks templated.
Per (model, logged mode) scores are diagnostics only. The comparison section
scores a read-only replay of the same labelled batch (replay_rankings.py) and is
complete only when all five modes ranked every batch query; otherwise it lists
what is missing. A query is replayed only with the signed access context receipt
persisted in retrieval_query_log.replay_context or explicitly supplied via
--replay-contexts. Exit code 0 = complete comparison, 2 = unavailable or
comparison_incomplete. With --inventory-only, exit 0 means the bounded read
finished (even for zero queries), 2 means a partial or unavailable inventory.
Scoring is evidence only, never authority to switch a model.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

from services.knowledge import case_file as case_files
from services.service_token_file import configured_service_token

MIN_QUERIES = 150
MAX_TEMPLATE_SHARE = 0.5  # refuse if >50% of queries collapse into few shapes

# Bounded evidence selection and owner-read limits (reported on every run).
DEFAULT_MAX_QUERIES = 1000
MAX_QUERIES_CEILING = 5000
DEFAULT_MAX_OWNER_READS = 500
MAX_OWNER_READS_CEILING = 2000
OWNER_READ_TIMEOUT_SECONDS = 8.0
MAX_OWNER_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_LOCAL_STORE_RECORDS = 5000
MAX_RUN_PAGES = 20
RUN_PAGE_SIZE = 50
MAX_DECISION_INDEX_CHECK = 64

COMPARISON_MODES = ("keyword_fallback", "lexical", "dense", "hybrid", "hybrid_rerank")
# Ranking implementation (ranker_version) -> the only comparison mode it counts for.
RANKER_MODES = {
    "keyword-v1": "keyword_fallback",  # SearchGateway KeywordRetriever
    "postgres-fts-v1": "lexical",
    "postgres-pgvector-v1": "dense",
    "postgres-hybrid-rrf-v1": "hybrid",
    "hybrid-bm25-rerank-v1": "hybrid_rerank",  # BM25 second stage over hybrid candidates
}
# What each logged retrieval_mode executed. Only the Postgres backend writes the
# query log, and it runs "keyword" and "full_text" through the same SQL.
LOGGED_MODE_RANKERS = {
    "keyword": "postgres-fts-v1",
    "full_text": "postgres-fts-v1",
    "semantic": "postgres-pgvector-v1",
    "hybrid": "postgres-hybrid-rrf-v1",
}
EMBEDDING_MODES = ("dense", "hybrid", "hybrid_rerank")
MAX_LISTED_QUERY_IDS = 20

CALLER_PATHS = (
    "persona_cycle",
    "panel",
    "meeting",
    "research_demand",
    "evolution_child",
    "unattributed",
    "unknown",
)

_PERSONA_CYCLE_DECISION_TYPES = frozenset({
    "weight_change",
    "research_demand",
    "trial_admission",
    "member_removal",
    "evolution_proposal",
})
_PANEL_DECISION_TYPES = frozenset({"trial_admission", "consult"})

_SYNTHETIC_TOKEN_RE = re.compile(
    r"(?:^|[:_./-])(synthetic|synth|smoke|probe|fixture|mock|backfill|seed|dry[-_]?run)(?:$|[:_./-])",
    re.IGNORECASE,
)


def validate_local_dsn(dsn: str) -> None:
    """Retained admission helper for isolated loopback regression probes."""
    parsed = urlsplit(dsn)
    if (parsed.scheme not in {"postgres", "postgresql"}
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.port != 25432 or parsed.path != "/pantheon_search"
        or parsed.query or parsed.fragment):
        raise ValueError("Evaluation requires the isolated loopback test database without DSN options")


def _shape(query: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"[A-Za-z]+", "a", query.strip().lower()))


class _EvaluationRefusal(ValueError):
    """Only evaluator-authored diagnostics, never messages from dependencies."""

    def __init__(self, message: str):
        super().__init__(message)
        self.public_message = message


class _CohortRefusal(_EvaluationRefusal):
    """Keep the formal diagnostic and a stable, aggregate-only inventory reason."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def refuse_templated(queries: list[str]) -> None:
    shapes = {_shape(q) for q in queries}
    texts = set(queries)
    if len(texts) < len(queries) * MAX_TEMPLATE_SHARE or len(shapes) < len(queries) * 0.2:
        raise _CohortRefusal(
            "templated_queries", "Recorded queries look templated or synthetic (too few distinct queries/shapes)"
        )


def _clamp_bound(value: int, *, default: int, ceiling: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < 1:
        return 1
    return min(parsed, ceiling)


def _case_file_digest(case_file: Mapping[str, Any]) -> str:
    body = {k: v for k, v in case_file.items() if k not in {"case_file_id", "digest"}}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _case_decision_id(tenant_id: str, persona_id: str, packet_id: str, index: int) -> str:
    raw = json.dumps([tenant_id, persona_id, packet_id, index], sort_keys=True, allow_nan=False).encode("utf-8")
    return "case-decision-" + hashlib.sha256(raw).hexdigest()


def _decision_id_matches_event(decision_id: str, tenant_id: str, persona_id: str, packet_id: str) -> bool:
    if not isinstance(decision_id, str) or not (tenant_id and persona_id and packet_id):
        return False
    if not decision_id.startswith("case-decision-"):
        return False
    return any(
        _case_decision_id(tenant_id, persona_id, packet_id, idx) == decision_id
        for idx in range(MAX_DECISION_INDEX_CHECK)
    )


def _is_synthetic_identifier(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text and _SYNTHETIC_TOKEN_RE.search(text))


def classify_caller_path(row: Mapping[str, Any]) -> str:
    """Map an existing query-log row to one of the canonical case-file caller paths."""
    decision_type = str(row.get("caller_decision_type") or "").strip()
    source_event_id = str(row.get("source_event_id") or "").strip()
    if not decision_type or not source_event_id or row.get("attribution_missing_reason"):
        return "unattributed"
    if source_event_id.startswith("ooda-persona-") and decision_type in _PERSONA_CYCLE_DECISION_TYPES:
        return "persona_cycle"
    if source_event_id.startswith("cr-") and decision_type in _PANEL_DECISION_TYPES:
        return "panel"
    if source_event_id.startswith("mtg-") and decision_type == "consult":
        return "meeting"
    if source_event_id.startswith("rd-") and decision_type == "research_demand":
        return "research_demand"
    if source_event_id.startswith("evd-") and decision_type == "evolution_proposal":
        return "evolution_child"
    return "unknown"


def expected_request_id(caller_path: str, source_event_id: str) -> str | None:
    """Exact deterministic request_id sent by services/knowledge/case_file.py per caller path."""
    if caller_path in {"persona_cycle", "research_demand", "evolution_child"}:
        return f"case-file-{source_event_id}"
    if caller_path == "panel":
        return f"case-file-consult-{source_event_id}"
    if caller_path == "meeting":
        return f"case-file-meeting-{source_event_id}"
    return None


@dataclass
class OwnerEvidenceConfig:
    """Existing owner endpoints and optional read-only stores for label recovery."""

    persona: case_files.OwnerEndpoint | None = None
    research: case_files.OwnerEndpoint | None = None
    memory: case_files.OwnerEndpoint | None = None
    consultation: case_files.OwnerEndpoint | None = None
    bff: case_files.OwnerEndpoint | None = None
    ooda_packet_store: Path | None = None
    persona_memory_store: Path | None = None

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        ooda_packet_store: Path | None = None,
        persona_memory_store: Path | None = None,
    ) -> "OwnerEvidenceConfig":
        source_env = os.environ if env is None else env
        base = case_files.Owners.from_env(source_env)

        def _ep(url_keys: Sequence[str], token_keys: Sequence[str]) -> case_files.OwnerEndpoint | None:
            url = ""
            for key in url_keys:
                url = (source_env.get(key) or "").strip()
                if url:
                    break
            if not url:
                return None
            token = ""
            for token_key in token_keys:
                if (source_env.get(token_key) or "").strip() or (source_env.get(token_key + "_FILE") or "").strip():
                    try:
                        token = configured_service_token(token_key, source_env)
                    except RuntimeError:
                        token = ""
                    break
            return case_files.OwnerEndpoint(url.rstrip("/"), token)

        ooda_path = ooda_packet_store
        if ooda_path is None:
            raw_ooda = (source_env.get("PANTHEON_BFF_OODA_PACKET_STORE") or "").strip()
            if raw_ooda:
                ooda_path = Path(raw_ooda)

        persona_mem_path = persona_memory_store
        if persona_mem_path is None:
            raw_pm = (source_env.get("PANTHEON_PERSONA_MEMORY_STORE_PATH") or "").strip()
            if raw_pm:
                persona_mem_path = Path(raw_pm)

        return cls(
            persona=base.pool,
            research=base.research,
            memory=base.memory,
            consultation=_ep(
                ("PANTHEON_CONSULTATION_API_URL", "PANTHEON_CONSULTATION_SERVICE_URL"),
                ("PANTHEON_CONSULTATION_SERVICE_TOKEN", "CONSULTATION_SERVICE_TOKEN"),
            ),
            bff=_ep(
                ("PANTHEON_BFF_URL",),
                ("PANTHEON_BFF_SERVICE_TOKEN", "PANTHEON_BFF_TOKEN"),
            ),
            ooda_packet_store=ooda_path,
            persona_memory_store=persona_mem_path,
        )


@dataclass
class ReadBudget:
    """Tracks hard read bounds and observed cost for one read-only evaluation run."""

    max_queries: int = DEFAULT_MAX_QUERIES
    max_owner_reads: int = DEFAULT_MAX_OWNER_READS
    timeout_seconds: float = OWNER_READ_TIMEOUT_SECONDS
    max_response_bytes: int = MAX_OWNER_RESPONSE_BYTES
    queries_scanned: int = 0
    queries_truncated: bool = False
    owner_reads_attempted: int = 0
    owner_reads_succeeded: int = 0
    owner_reads_failed: int = 0
    owner_reads_skipped_budget: int = 0
    owner_reads_truncated: bool = False
    owner_bytes_read: int = 0
    writes_performed: int = 0
    started_monotonic: float = field(default_factory=time.perf_counter)

    def to_report(self) -> dict[str, Any]:
        return {
            "max_queries": self.max_queries,
            "queries_scanned": self.queries_scanned,
            "queries_truncated": self.queries_truncated,
            "max_owner_reads": self.max_owner_reads,
            "owner_reads_attempted": self.owner_reads_attempted,
            "owner_reads_succeeded": self.owner_reads_succeeded,
            "owner_reads_failed": self.owner_reads_failed,
            "owner_reads_skipped_budget": self.owner_reads_skipped_budget,
            "owner_reads_truncated": self.owner_reads_truncated,
            "owner_bytes_read": self.owner_bytes_read,
            "owner_timeout_seconds": self.timeout_seconds,
            "max_owner_response_bytes": self.max_response_bytes,
            "elapsed_ms": round((time.perf_counter() - self.started_monotonic) * 1000.0, 2),
        }


class _OwnerReadError(Exception):
    def __init__(self, owner: str, reason: str):
        super().__init__(f"{owner}:{reason}")
        self.owner = owner
        self.reason = reason


def _bounded_owner_get_json(
    endpoint: case_files.OwnerEndpoint | None,
    owner: str,
    path: str,
    *,
    tenant_id: str,
    budget: ReadBudget,
    params: Sequence[tuple[str, str]] | None = None,
) -> Any:
    """One strictly read-only HTTP GET against an existing owner API within budget."""
    if endpoint is None or not endpoint.base_url:
        raise _OwnerReadError(owner, "owner_unconfigured")
    if budget.owner_reads_attempted >= budget.max_owner_reads:
        budget.owner_reads_skipped_budget += 1
        raise _OwnerReadError(owner, "owner_read_budget_exceeded")

    budget.owner_reads_attempted += 1
    url = endpoint.base_url.rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(list(params))
    headers = {"X-Tenant-Id": tenant_id, "Accept": "application/json"}
    if endpoint.token:
        raw_token = endpoint.token.strip()
        headers["Authorization"] = (
            raw_token if raw_token.lower().startswith("bearer ") else f"Bearer {raw_token}"
        )
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=budget.timeout_seconds) as response:
            raw = response.read(budget.max_response_bytes + 1)
    except urllib.error.HTTPError as exc:
        budget.owner_reads_failed += 1
        code = exc.code
        reason = f"http_{code}" if type(code) is int and 100 <= code <= 599 else "owner_unreachable"
        raise _OwnerReadError(owner, reason) from None
    except Exception as exc:  # noqa: BLE001
        budget.owner_reads_failed += 1
        if isinstance(exc, TimeoutError) or (
            isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError)
        ):
            raise _OwnerReadError(owner, f"owner_timeout:{budget.timeout_seconds:g}s") from None
        raise _OwnerReadError(owner, "owner_unreachable") from None

    if len(raw) > budget.max_response_bytes:
        budget.owner_reads_failed += 1
        raise _OwnerReadError(owner, "owner_response_budget_exceeded")
    budget.owner_bytes_read += len(raw)
    try:
        payload = json.loads(raw.decode("utf-8") or "null")
    except Exception:  # noqa: BLE001
        budget.owner_reads_failed += 1
        raise _OwnerReadError(owner, "owner_invalid_json") from None
    budget.owner_reads_succeeded += 1
    return payload


class OwnerReceiptReader:
    """Cached, bounded, strictly read-only reader over existing owner APIs and stores."""

    def __init__(
        self,
        config: OwnerEvidenceConfig,
        *,
        tenant_id: str,
        budget: ReadBudget,
        http_get: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.tenant_id = tenant_id
        self.budget = budget
        self._http_get = http_get or _bounded_owner_get_json
        self._cache: dict[tuple[Any, ...], tuple[bool, Any]] = {}
        self._research_runs_cache: dict[str, tuple[list[Mapping[str, Any]] | None, str | None]] = {}
        self.unavailable_by_owner_reason: dict[tuple[str, str], int] = Counter()

    def _note_unavailable(self, owner: str, reason: str) -> None:
        self.unavailable_by_owner_reason[(owner, reason)] += 1

    def _get(
        self,
        endpoint: case_files.OwnerEndpoint | None,
        owner: str,
        path: str,
        *,
        params: Sequence[tuple[str, str]] | None = None,
    ) -> tuple[Any | None, str | None]:
        key = ("http", owner, path, tuple(params or ()))
        if key in self._cache:
            ok, val = self._cache[key]
            return (val, None) if ok else (None, str(val))
        try:
            payload = self._http_get(
                endpoint,
                owner,
                path,
                tenant_id=self.tenant_id,
                budget=self.budget,
                params=params,
            )
        except _OwnerReadError as exc:
            self._note_unavailable(exc.owner, exc.reason)
            self._cache[key] = (False, exc.reason)
            return None, exc.reason
        self._cache[key] = (True, payload)
        return payload, None

    def get_persona(self, persona_id: str) -> tuple[Mapping[str, Any] | None, str | None]:
        quoted = urllib.parse.quote(persona_id, safe="")
        data, err = self._get(self.config.persona, "persona", f"/api/personas/{quoted}")
        if err:
            return None, err
        if not isinstance(data, Mapping):
            self._note_unavailable("persona", "owner_invalid_payload")
            return None, "owner_invalid_payload"
        return data, None

    def get_ooda_packet(self, packet_id: str) -> tuple[Mapping[str, Any] | None, str | None]:
        # Prefer read-only local OODA packet store when explicitly configured; otherwise BFF HTTP GET.
        if self.config.ooda_packet_store is not None:
            packets, err = self._load_local_ooda_packets()
            if packets is not None:
                return packets.get(packet_id), None
            if self.config.bff is None:
                return None, err
        if self.config.bff is not None:
            quoted = urllib.parse.quote(packet_id, safe="")
            data, err = self._get(self.config.bff, "bff_ooda", f"/bff/ooda/packets/{quoted}")
            if err:
                return None, err
            if isinstance(data, Mapping) and isinstance(data.get("data"), Mapping):
                return data["data"], None
            if isinstance(data, Mapping):
                return data, None
            self._note_unavailable("bff_ooda", "owner_invalid_payload")
            return None, "owner_invalid_payload"
        self._note_unavailable("ooda_packets", "owner_unconfigured")
        return None, "owner_unconfigured"

    def _load_local_ooda_packets(self) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
        key = ("local_ooda", str(self.config.ooda_packet_store))
        if key in self._cache:
            ok, val = self._cache[key]
            return (val, None) if ok else (None, str(val))
        path = self.config.ooda_packet_store
        if path is None or not path.exists():
            self._note_unavailable("ooda_packets", "store_unavailable")
            self._cache[key] = (False, "store_unavailable")
            return None, "store_unavailable"
        if self.budget.owner_reads_attempted >= self.budget.max_owner_reads:
            self.budget.owner_reads_skipped_budget += 1
            self._note_unavailable("ooda_packets", "owner_read_budget_exceeded")
            self._cache[key] = (False, "owner_read_budget_exceeded")
            return None, "owner_read_budget_exceeded"
        self.budget.owner_reads_attempted += 1
        try:
            raw_bytes = path.read_bytes()
            if len(raw_bytes) > self.budget.max_response_bytes:
                raise _OwnerReadError("ooda_packets", "owner_response_budget_exceeded")
            self.budget.owner_bytes_read += len(raw_bytes)
            text = raw_bytes.decode("utf-8").strip()
            packets: dict[str, dict[str, Any]] = {}
            if not text:
                pass
            elif path.suffix == ".jsonl":
                count = 0
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    if count >= MAX_LOCAL_STORE_RECORDS:
                        self.budget.owner_reads_truncated = True
                        self._note_unavailable("ooda_packets", "owner_store_truncated")
                        break
                    row = json.loads(line)
                    if not isinstance(row, Mapping):
                        continue
                    pkt = row.get("payload") if row.get("record_type") == "packet_snapshot" else row
                    if isinstance(pkt, Mapping) and pkt.get("packet_id"):
                        packets[str(pkt["packet_id"])] = dict(pkt)
                        count += 1
            else:
                parsed = json.loads(text)
                rows = parsed if isinstance(parsed, list) else [parsed]
                if len(rows) > MAX_LOCAL_STORE_RECORDS:
                    self.budget.owner_reads_truncated = True
                    self._note_unavailable("ooda_packets", "owner_store_truncated")
                for row in rows[:MAX_LOCAL_STORE_RECORDS]:
                    if not isinstance(row, Mapping):
                        continue
                    pkt = row.get("payload") if row.get("record_type") == "packet_snapshot" else row
                    if isinstance(pkt, Mapping) and pkt.get("packet_id"):
                        packets[str(pkt["packet_id"])] = dict(pkt)
            self.budget.owner_reads_succeeded += 1
            self._cache[key] = (True, packets)
            return packets, None
        except Exception as exc:  # noqa: BLE001
            self.budget.owner_reads_failed += 1
            reason = exc.reason if isinstance(exc, _OwnerReadError) else "store_read_error"
            self._note_unavailable("ooda_packets", reason)
            self._cache[key] = (False, reason)
            return None, reason

    def get_meeting(self, meeting_id: str) -> tuple[Mapping[str, Any] | None, str | None]:
        quoted = urllib.parse.quote(meeting_id, safe="")
        data, err = self._get(self.config.consultation, "consultation", f"/api/consult/meetings/{quoted}")
        if err:
            return None, err
        if not isinstance(data, Mapping):
            self._note_unavailable("consultation", "owner_invalid_payload")
            return None, "owner_invalid_payload"
        return data, None

    def get_panel(self, request_id: str) -> tuple[tuple[Mapping[str, Any], Mapping[str, Any]] | None, str | None]:
        quoted = urllib.parse.quote(request_id, safe="")
        req, err = self._get(self.config.consultation, "consultation", f"/api/consult/requests/{quoted}")
        if err:
            return None, err
        transcript, t_err = self._get(
            self.config.consultation, "consultation", f"/api/consult/requests/{quoted}/transcript"
        )
        if t_err:
            return None, t_err
        if not isinstance(req, Mapping) or not isinstance(transcript, Mapping):
            self._note_unavailable("consultation", "owner_invalid_payload")
            return None, "owner_invalid_payload"
        return (req, transcript), None

    def list_research_demands(self, persona_id: str | None = None) -> tuple[list[Mapping[str, Any]] | None, str | None]:
        params = [("persona_id", persona_id)] if persona_id else []
        data, err = self._get(self.config.research, "research", "/api/research/persona-demands", params=params)
        if err:
            return None, err
        if isinstance(data, Mapping) and isinstance(data.get("demands"), list):
            return [d for d in data["demands"] if isinstance(d, Mapping)], None
        self._note_unavailable("research", "owner_invalid_payload")
        return None, "owner_invalid_payload"

    def list_research_runs(self) -> tuple[list[Mapping[str, Any]] | None, str | None]:
        if self.tenant_id in self._research_runs_cache:
            return self._research_runs_cache[self.tenant_id]
        collected: list[Mapping[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        completed = False
        for _ in range(MAX_RUN_PAGES):
            params: list[tuple[str, str]] = [("limit", str(RUN_PAGE_SIZE))]
            if cursor:
                params.append(("cursor", cursor))
            data, err = self._get(
                self.config.research, "research", "/api/research-orchestrator/runs", params=params
            )
            if err:
                if collected:
                    self.budget.owner_reads_truncated = True
                    self._research_runs_cache[self.tenant_id] = (collected, err)
                    return collected, err
                self._research_runs_cache[self.tenant_id] = (None, err)
                return None, err
            if isinstance(data, list):
                collected.extend(r for r in data if isinstance(r, Mapping))
                completed = True
                break
            if isinstance(data, Mapping) and isinstance(data.get("items"), list):
                collected.extend(r for r in data["items"] if isinstance(r, Mapping))
                next_cursor = data.get("next_cursor")
                if not next_cursor:
                    completed = True
                    break
                next_cursor_str = str(next_cursor)
                if next_cursor_str in seen_cursors:
                    self.budget.owner_reads_truncated = True
                    self._note_unavailable("research", "owner_pagination_loop")
                    self._research_runs_cache[self.tenant_id] = (collected, "owner_pagination_loop")
                    return collected, "owner_pagination_loop"
                seen_cursors.add(next_cursor_str)
                cursor = next_cursor_str
            else:
                if collected:
                    self.budget.owner_reads_truncated = True
                self._note_unavailable("research", "owner_invalid_payload")
                result_runs = collected if collected else None
                self._research_runs_cache[self.tenant_id] = (result_runs, "owner_invalid_payload")
                return result_runs, "owner_invalid_payload"
        if not completed:
            self.budget.owner_reads_truncated = True
            self._note_unavailable("research", "owner_pagination_truncated")
            self._research_runs_cache[self.tenant_id] = (collected, "owner_pagination_truncated")
            return collected, "owner_pagination_truncated"
        self._research_runs_cache[self.tenant_id] = (collected, None)
        return collected, None

    def list_memory_entries(self) -> tuple[list[Mapping[str, Any]] | None, str | None]:
        """Strictly read-only institutional memory entries list (never calls /api/memory/retrieve)."""
        data, err = self._get(
            self.config.memory,
            "memory",
            "/api/memory/entries",
            params=[("active_only", "false")],
        )
        if err:
            return None, err
        if isinstance(data, Mapping) and isinstance(data.get("entries"), list):
            return [e for e in data["entries"] if isinstance(e, Mapping)], None
        self._note_unavailable("memory", "owner_invalid_payload")
        return None, "owner_invalid_payload"

    def list_persona_memory_entries(self) -> tuple[list[Mapping[str, Any]] | None, str | None]:
        """Optional strictly read-only persona memory JSON snapshot (never triggers mark_reused)."""
        if self.config.persona_memory_store is None:
            return None, None
        key = ("local_persona_memory", str(self.config.persona_memory_store))
        if key in self._cache:
            ok, val = self._cache[key]
            return (val, None) if ok else (None, str(val))
        path = self.config.persona_memory_store
        if not path.exists():
            self._note_unavailable("memory_persona_store", "store_unavailable")
            self._cache[key] = (False, "store_unavailable")
            return None, "store_unavailable"
        if self.budget.owner_reads_attempted >= self.budget.max_owner_reads:
            self.budget.owner_reads_skipped_budget += 1
            self._note_unavailable("memory_persona_store", "owner_read_budget_exceeded")
            self._cache[key] = (False, "owner_read_budget_exceeded")
            return None, "owner_read_budget_exceeded"
        self.budget.owner_reads_attempted += 1
        try:
            raw_bytes = path.read_bytes()
            if len(raw_bytes) > self.budget.max_response_bytes:
                raise _OwnerReadError("memory_persona_store", "owner_response_budget_exceeded")
            self.budget.owner_bytes_read += len(raw_bytes)
            parsed = json.loads(raw_bytes.decode("utf-8") or "[]")
            if isinstance(parsed, Mapping) and isinstance(parsed.get("entries"), list):
                rows = [e for e in parsed["entries"] if isinstance(e, Mapping)]
            elif isinstance(parsed, list):
                rows = [e for e in parsed if isinstance(e, Mapping)]
            else:
                raise _OwnerReadError("memory_persona_store", "owner_invalid_payload")
            self.budget.owner_reads_succeeded += 1
            if len(rows) > MAX_LOCAL_STORE_RECORDS:
                self.budget.owner_reads_truncated = True
                self._note_unavailable("memory_persona_store", "owner_store_truncated")
            self._cache[key] = (True, rows[:MAX_LOCAL_STORE_RECORDS])
            return rows[:MAX_LOCAL_STORE_RECORDS], None
        except Exception as exc:  # noqa: BLE001
            self.budget.owner_reads_failed += 1
            reason = exc.reason if isinstance(exc, _OwnerReadError) else "store_read_error"
            self._note_unavailable("memory_persona_store", reason)
            self._cache[key] = (False, reason)
            return None, reason


def load_recorded_cohort(
    dsn: str,
    tenant_id: str,
    personas: list[str] | None = None,
    *,
    max_queries: int = DEFAULT_MAX_QUERIES,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load a bounded read-only RLS-scoped cohort from retrieval-postgres."""
    import psycopg
    from psycopg.rows import dict_row

    bound = _clamp_bound(max_queries, default=DEFAULT_MAX_QUERIES, ceiling=MAX_QUERIES_CEILING)
    rows: dict[str, dict[str, Any]] = {}
    duplicate_events: set[str] = set()
    truncated = False

    # "" = no persona context (non-private rows only); each named persona is its own RLS scope.
    scopes = [""] + [p for p in dict.fromkeys(personas or []) if p]
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5) as conn:
        for persona in scopes:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute("SET LOCAL ROLE pantheon_retrieval")
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant_id,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (persona,))
                cur.execute(
                    "SELECT * FROM retrieval_query_log "
                    "WHERE origin = 'live_request' "
                    "ORDER BY recorded_at DESC, query_log_id DESC "
                    "LIMIT %s",
                    (bound + 1,),
                )
                fetched = cur.fetchall()
                if len(fetched) > bound:
                    truncated = True
                    fetched = fetched[:bound]
                scope_events: set[str] = set()
                for r in fetched:
                    qid = str(r["query_log_id"])
                    rows[qid] = dict(r)
                    ev = str(r.get("source_event_id") or "").strip()
                    if ev:
                        scope_events.add(ev)
                if scope_events:
                    # Detect retries / duplicate live requests for the same event even beyond LIMIT.
                    cur.execute(
                        "SELECT source_event_id FROM retrieval_query_log "
                        "WHERE origin = 'live_request' AND source_event_id = ANY(%s) "
                        "GROUP BY source_event_id HAVING count(*) > 1",
                        (sorted(scope_events),),
                    )
                    for dup in cur.fetchall():
                        duplicate_events.add(str(dup["source_event_id"]))

    ordered = sorted(
        rows.values(),
        key=lambda r: (str(r.get("recorded_at") or ""), str(r.get("query_log_id") or "")),
        reverse=True,
    )
    if len(ordered) > bound:
        truncated = True
        ordered = ordered[:bound]
    meta = {
        "max_queries": bound,
        "queries_scanned": len(ordered),
        "queries_truncated": truncated,
        "duplicate_source_event_ids": sorted(duplicate_events),
        "scopes_queried": scopes,
        "read_only": True,
        "role": "pantheon_retrieval",
    }
    return ordered, meta


def load_recorded(
    dsn: str,
    tenant_id: str,
    personas: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, set[str]]]:
    """Return RLS-scoped log rows and only labels verified against owner receipts."""
    rows, meta = load_recorded_cohort(dsn, tenant_id, personas)
    labels, _ = recover_owner_labels(
        rows, tenant_id=tenant_id, personas=personas,
        duplicate_source_event_ids=meta["duplicate_source_event_ids"],
    )
    return rows, labels


def _build_returned_resolver(row: Mapping[str, Any]) -> dict[str, set[str]]:
    """Resolve source IDs and hit IDs together so conflicting aliases stay ambiguous."""
    sources = row.get("returned_source_event_ids") or []
    hits = row.get("returned_ids") or []
    aligned = len(hits) == len(sources)
    by_ref: dict[str, set[str]] = defaultdict(set)
    for index, raw_source in enumerate(sources):
        source = str(raw_source or "").strip()
        if not source:
            continue
        by_ref[source].add(source)
        # The logger writes both arrays in hit order. Never compact them separately.
        if aligned:
            hit = str(hits[index] or "").strip()
            if hit:
                by_ref[hit].add(source)
    return by_ref


def _resolve_candidate_refs_to_returned(
    candidate_refs: Sequence[str],
    id_to_source_events: Mapping[str, set[str]],
) -> tuple[set[str], bool]:
    """Match owner-cited/helped refs strictly against actual returned items of this request.

    Returns ``(matched_source_event_ids, ambiguous_mapping)``. Never promotes an
    unreturned candidate or an ambiguous returned_id -> returned_source_event_id map.
    """
    matched: set[str] = set()
    ambiguous = False
    for raw in candidate_refs:
        ref = str(raw or "").strip()
        if not ref:
            continue
        mapped = id_to_source_events.get(ref)
        if mapped:
            if len(mapped) == 1:
                matched.update(mapped)
            else:
                ambiguous = True
    return matched, ambiguous


def _extract_source_id_from_item_id(item_id: str) -> str | None:
    """Extract source_id from canonical case-file item_id ('<group>:<kind>:<source_id>')."""
    parts = str(item_id or "").strip().split(":", 2)
    if len(parts) == 3 and parts[0] in {"evidence", "lessons", "similar_history"} and parts[2]:
        return parts[2]
    return None


def _case_file_item_index(
    case_file: Mapping[str, Any],
    *,
    allow_projected: bool = False,
) -> dict[str, Mapping[str, Any]]:
    items: dict[str, Mapping[str, Any]] = {}
    groups = case_file.get("groups")
    if not isinstance(groups, Mapping):
        return items
    for group_name, grp in groups.items():
        if not isinstance(grp, Mapping):
            continue
        for item in grp.get("items") or []:
            if not isinstance(item, Mapping) or not item.get("item_id"):
                continue
            item_group = str(item.get("group") or "").strip()
            if item_group:
                if item_group != str(group_name):
                    continue
                items[str(item["item_id"])] = item
            elif allow_projected:
                items[str(item["item_id"])] = {**item, "group": str(group_name)}
    return items


def _refs_from_case_file_items(
    cited_refs: Sequence[str],
    case_items: Mapping[str, Mapping[str, Any]],
    *,
    allow_source_id_alias: bool = False,
) -> list[str]:
    """Resolve cited refs strictly against items present in the verified case file."""
    by_alias: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    if allow_source_id_alias:
        for item in case_items.values():
            sid = str(item.get("source_id") or "").strip()
            if sid:
                by_alias[sid].append(item)
            for cref in item.get("cited_refs") or []:
                cstr = str(cref or "").strip()
                if cstr:
                    by_alias[cstr].append(item)

    resolved: list[str] = []
    for raw_ref in cited_refs:
        ref = str(raw_ref or "").strip()
        if not ref:
            continue
        item = case_items.get(ref)
        matched_items: list[Mapping[str, Any]] = []
        if item is not None:
            matched_items = [item]
        elif allow_source_id_alias and len(by_alias.get(ref) or []) == 1:
            matched_items = by_alias[ref]
        for found in matched_items:
            if found.get("group") not in {"evidence", "lessons", "similar_history"}:
                continue
            sid = str(found.get("source_id") or "").strip()
            if sid:
                resolved.append(sid)
            seid = str(found.get("source_event_id") or "").strip()
            if seid:
                resolved.append(seid)
    return list(dict.fromkeys(resolved))


def _case_file_request_matches(case_file: Mapping[str, Any], request_id: str) -> bool:
    """Some owner projections omit the search request. Reject a conflicting recorded one."""
    groups = case_file.get("groups")
    evidence = groups.get("evidence") if isinstance(groups, Mapping) else None
    if not isinstance(evidence, Mapping) or "search_request_id" not in evidence:
        return True
    return str(evidence["search_request_id"] or "").strip() == request_id.strip()


def _verify_raw_case_file(
    case_file: Any,
    *,
    expected_tenant: str,
    request_id: str,
    expected_persona: str | None,
    expected_decision_type: str | None = None,
    expected_case_file_id: str | None = None,
    expected_digest: str | None = None,
    require_exact_digest: bool = True,
) -> tuple[Mapping[str, Any] | None, str | None]:
    if not isinstance(case_file, Mapping):
        return None, "case_file_missing"
    if not _case_file_request_matches(case_file, request_id):
        return None, "unverified_request_binding"
    subject = case_file.get("subject")
    if not isinstance(subject, Mapping):
        return None, "unverified_scope"
    if str(subject.get("tenant_id") or "").strip() != expected_tenant:
        return None, "unverified_scope"
    if expected_persona is not None:
        if str(subject.get("persona_id") or "").strip() != expected_persona:
            return None, "unverified_scope"
    if expected_decision_type and str(subject.get("decision_type") or "").strip() != expected_decision_type:
        return None, "decision_type_mismatch"
    cf_id = str(case_file.get("case_file_id") or "").strip()
    cf_digest = str(case_file.get("digest") or "").strip()
    if expected_case_file_id and cf_id != expected_case_file_id:
        return None, "case_file_binding_invalid"
    if expected_digest and cf_digest != expected_digest:
        return None, "case_file_binding_invalid"
    if require_exact_digest and cf_digest:
        if _case_file_digest(case_file) != cf_digest or cf_id != f"casefile-{cf_digest[:24]}":
            return None, "case_file_binding_invalid"
    return case_file, None


def _verify_projected_case_file(
    case_file: Any,
    *,
    packet_tenant: str,
    expected_tenant: str,
    request_id: str,
    expected_persona: str | None,
    expected_decision_type: str | None = None,
    expected_case_file_id: str | None = None,
    expected_digest: str | None = None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Validate a BFF project_packet/project_case_file projected case file.

    BFF GET /bff/ooda/packets/{packet_id} strips raw persona_cycle.case_files and
    attaches case_file_view = project_packet(data), where each projected case file
    omits subject and per-item group while exposing top-level persona_id,
    decision_type, case_file_id, digest, and groups under the packet's tenant_id.
    """
    if not isinstance(case_file, Mapping):
        return None, "case_file_missing"
    if not _case_file_request_matches(case_file, request_id):
        return None, "unverified_request_binding"
    if not isinstance(case_file.get("groups"), Mapping):
        return None, "case_file_binding_invalid"
    if not packet_tenant or packet_tenant != expected_tenant:
        return None, "unverified_scope"
    nested_subject = case_file.get("subject")
    if isinstance(nested_subject, Mapping):
        if str(nested_subject.get("tenant_id") or "").strip() != expected_tenant:
            return None, "unverified_scope"
    cf_persona = str(
        case_file.get("persona_id")
        or (nested_subject.get("persona_id") if isinstance(nested_subject, Mapping) else "")
        or ""
    ).strip()
    if expected_persona is not None and cf_persona != expected_persona:
        return None, "unverified_scope"
    cf_decision_type = str(
        case_file.get("decision_type")
        or (nested_subject.get("decision_type") if isinstance(nested_subject, Mapping) else "")
        or ""
    ).strip()
    if expected_decision_type and cf_decision_type != expected_decision_type:
        return None, "decision_type_mismatch"
    cf_id = str(case_file.get("case_file_id") or "").strip()
    cf_digest = str(case_file.get("digest") or "").strip()
    if not cf_id or (expected_case_file_id and cf_id != expected_case_file_id):
        return None, "case_file_binding_invalid"
    if expected_digest and cf_digest != expected_digest:
        return None, "case_file_binding_invalid"
    if cf_digest and cf_id != f"casefile-{cf_digest[:24]}":
        return None, "case_file_binding_invalid"
    return case_file, None


def _recover_for_persona_cycle(
    row: Mapping[str, Any],
    *,
    tenant_id: str,
    authorized_personas: set[str],
    reader: OwnerReceiptReader,
) -> tuple[list[str], list[str], str | None]:
    """Return (citation_refs, helped_refs, failure_reason) for a persona_cycle query."""
    packet_id = str(row["source_event_id"]).strip()
    persona_id = str(row.get("persona_id") or "").strip()
    decision_type = str(row.get("caller_decision_type") or "").strip()
    citation_refs: list[str] = []
    helped_refs: list[str] = []
    unavailable_reasons: list[str] = []
    saw_owner_record = False
    saw_scope_error = False
    saw_binding_error = False

    # 1. Read Persona OODA packet (direct local store or BFF read route) for exact case-file citations.
    packet, pkt_err = reader.get_ooda_packet(packet_id)
    if pkt_err:
        unavailable_reasons.append(f"owner_unavailable:ooda_packets:{pkt_err}")
    elif packet is not None:
        saw_owner_record = True
        pkt_tenant = str(packet.get("tenant_id") or "").strip()
        pkt_personas = [str(p).strip() for p in (packet.get("persona_ids") or []) if str(p or "").strip()]
        if pkt_tenant != tenant_id or (persona_id and pkt_personas != [persona_id]):
            saw_scope_error = True
        elif str(packet.get("packet_id") or "").strip() != packet_id:
            saw_binding_error = True
        else:
            cycle = packet.get("persona_cycle") if isinstance(packet.get("persona_cycle"), Mapping) else {}
            phase = str(cycle.get("phase") or "").strip()
            status = str(packet.get("status") or "").strip()
            if cycle.get("failure_reason") or (phase and phase != "terminal") or (not phase and status != "closed"):
                saw_binding_error = True
            else:
                raw_cases = cycle.get("case_files") if isinstance(cycle.get("case_files"), Mapping) else {}
                projected_view = packet.get("case_file_view") if isinstance(packet.get("case_file_view"), Mapping) else {}
                projected_cases: dict[str, Mapping[str, Any]] = {}
                duplicate_projected_ids: set[str] = set()
                for c in projected_view.get("case_files") or []:
                    if not isinstance(c, Mapping) or not c.get("case_file_id"):
                        continue
                    cid_str = str(c["case_file_id"]).strip()
                    if not cid_str:
                        continue
                    if cid_str in projected_cases:
                        duplicate_projected_ids.add(cid_str)
                    else:
                        projected_cases[cid_str] = c
                for dup_cid in duplicate_projected_ids:
                    projected_cases.pop(dup_cid, None)
                decisions = [d for d in (cycle.get("decisions") or []) if isinstance(d, Mapping)]
                for dec in decisions:
                    cited = [str(x).strip() for x in (dec.get("cited_case_file_item_ids") or []) if str(x or "").strip()]
                    if not cited:
                        continue
                    cf_id = str(dec.get("case_file_id") or "").strip()
                    cf_digest = str(dec.get("case_file_digest") or "").strip()
                    if cf_id and cf_id in raw_cases:
                        verified_cf, cf_err = _verify_raw_case_file(
                            raw_cases[cf_id],
                            expected_tenant=tenant_id,
                            request_id=row["request_id"],
                            expected_persona=persona_id or None,
                            expected_decision_type=decision_type,
                            expected_case_file_id=cf_id,
                            expected_digest=cf_digest or None,
                            require_exact_digest=True,
                        )
                        if cf_err:
                            if cf_err == "unverified_scope":
                                saw_scope_error = True
                            else:
                                saw_binding_error = True
                            continue
                        assert verified_cf is not None
                        citation_refs.extend(_refs_from_case_file_items(cited, _case_file_item_index(verified_cf)))
                    elif cf_id and cf_id in projected_cases and projected_view.get("status") == "ok":
                        verified_cf, cf_err = _verify_projected_case_file(
                            projected_cases[cf_id],
                            packet_tenant=pkt_tenant,
                            expected_tenant=tenant_id,
                            request_id=row["request_id"],
                            expected_persona=persona_id or None,
                            expected_decision_type=decision_type,
                            expected_case_file_id=cf_id,
                            expected_digest=cf_digest or None,
                        )
                        if cf_err:
                            if cf_err == "unverified_scope":
                                saw_scope_error = True
                            else:
                                saw_binding_error = True
                            continue
                        assert verified_cf is not None
                        citation_refs.extend(
                            _refs_from_case_file_items(
                                cited,
                                _case_file_item_index(verified_cf, allow_projected=True),
                            )
                        )
                    else:
                        saw_binding_error = True

    # 2. Read Persona owner metadata.case_file_outcomes (existing GET /api/personas/{persona_id}).
    if persona_id:
        persona_doc, p_err = reader.get_persona(persona_id)
        if p_err:
            unavailable_reasons.append(f"owner_unavailable:persona:{p_err}")
        elif persona_doc is not None:
            p_tenant = str(persona_doc.get("tenant_id") or "").strip()
            p_pid = str(persona_doc.get("persona_id") or "").strip()
            if p_tenant != tenant_id or p_pid != persona_id:
                saw_scope_error = True
            else:
                meta = persona_doc.get("metadata") if isinstance(persona_doc.get("metadata"), Mapping) else {}
                outcomes = meta.get("case_file_outcomes") if isinstance(meta.get("case_file_outcomes"), Mapping) else {}
                decisions_map = outcomes.get("decisions") if isinstance(outcomes.get("decisions"), Mapping) else {}
                outbox_map = outcomes.get("outbox") if isinstance(outcomes.get("outbox"), Mapping) else {}
                for dec_id, dec_row in decisions_map.items():
                    if not isinstance(dec_row, Mapping):
                        continue
                    if str(dec_row.get("packet_id") or "").strip() != packet_id:
                        continue
                    saw_owner_record = True
                    if (
                        str(dec_row.get("tenant_id") or "").strip() != tenant_id
                        or str(dec_row.get("persona_id") or "").strip() != persona_id
                    ):
                        saw_scope_error = True
                        continue
                    checks = list(dec_row.get("checks") or [])
                    if (
                        dec_row.get("decision_id") != dec_id
                        or not _decision_id_matches_event(dec_id, tenant_id, persona_id, packet_id)
                        or "case_file_binding_invalid" in checks
                    ):
                        saw_binding_error = True
                        continue
                    for item_id in dec_row.get("cited_item_ids") or []:
                        sid = _extract_source_id_from_item_id(str(item_id))
                        if sid:
                            citation_refs.append(sid)
                    # Check delivered Memory usefulness receipt on Persona outbox for helped outcomes.
                    if dec_row.get("status") == "observed" and dec_row.get("outcome") == "helped":
                        outbox_entry = outbox_map.get(dec_id)
                        if isinstance(outbox_entry, Mapping) and outbox_entry.get("status") == "delivered":
                            receipt = outbox_entry.get("receipt")
                            if (
                                isinstance(receipt, Mapping)
                                and receipt.get("source_event_type") == "case_file_usefulness"
                                and str(receipt.get("source_event_id") or "").strip() == str(dec_id)
                                and str(receipt.get("sponsor_persona_id") or "").strip() == persona_id
                            ):
                                lesson_items_by_entry = {
                                    (str(l.get("layer") or ""), str(l.get("entry_id") or "")): list(l.get("item_ids") or [])
                                    for l in (dec_row.get("lessons") or [])
                                    if isinstance(l, Mapping)
                                }
                                for rmark in receipt.get("marks") or []:
                                    if not isinstance(rmark, Mapping):
                                        continue
                                    if (
                                        rmark.get("outcome") == "helped"
                                        and str(rmark.get("decision_id") or "").strip() == str(dec_id)
                                    ):
                                        eid = str(rmark.get("entry_id") or "").strip()
                                        if eid:
                                            helped_refs.append(eid)
                                        for item_id in lesson_items_by_entry.get(
                                            (str(rmark.get("layer") or ""), eid), []
                                        ):
                                            sid = _extract_source_id_from_item_id(str(item_id))
                                            if sid:
                                                helped_refs.append(sid)

    # 3. Read Memory owner entries directly (GET /api/memory/entries + optional read-only persona memory store).
    memory_entries: list[tuple[str, Mapping[str, Any]]] = []
    inst_entries, mem_err = reader.list_memory_entries()
    if mem_err:
        unavailable_reasons.append(f"owner_unavailable:memory:{mem_err}")
    elif inst_entries is not None:
        memory_entries.extend(("institutional", e) for e in inst_entries)

    pm_entries, pm_err = reader.list_persona_memory_entries()
    if pm_err:
        unavailable_reasons.append(f"owner_unavailable:memory_persona_store:{pm_err}")
    elif pm_entries is not None:
        memory_entries.extend(("persona", e) for e in pm_entries)

    for layer, entry in memory_entries:
        e_tenant = str(entry.get("tenant_id") or "").strip()
        if e_tenant != tenant_id:
            continue
        if layer == "persona":
            e_persona = str(entry.get("persona_id") or "").strip()
            if not persona_id or e_persona != persona_id or e_persona not in authorized_personas:
                continue
        marks = entry.get("usefulness_marks")
        if not isinstance(marks, Mapping) or not marks:
            continue
        for dec_id, mark in marks.items():
            if not isinstance(mark, Mapping):
                continue
            # Only slot zero identifies the decision. Never shift a snapshot into a blank slot.
            ev_refs = mark.get("evidence_refs")
            if not isinstance(ev_refs, list) or not ev_refs or ev_refs[0] != packet_id:
                continue
            saw_owner_record = True
            mark_dec_id = mark.get("decision_id")
            if not isinstance(mark_dec_id, str) or not mark_dec_id.strip() or mark_dec_id != dec_id:
                saw_binding_error = True
                continue
            # Prove exact tenant + persona + packet binding for the decision_id.
            if not _decision_id_matches_event(mark_dec_id, tenant_id, persona_id, packet_id):
                saw_scope_error = True
                continue
            if mark.get("outcome") != "helped":
                continue
            for field_name in ("source_event_id", "entry_id", "memory_id"):
                val = str(entry.get(field_name) or "").strip()
                if val:
                    helped_refs.append(val)
            for item_id in mark.get("cited_item_ids") or []:
                sid = _extract_source_id_from_item_id(str(item_id))
                if sid:
                    helped_refs.append(sid)

    citation_refs = list(dict.fromkeys(citation_refs))
    helped_refs = list(dict.fromkeys(helped_refs))
    if citation_refs or helped_refs:
        return citation_refs, helped_refs, None
    if saw_scope_error:
        return [], [], "unverified_scope"
    if saw_binding_error:
        return [], [], "case_file_binding_invalid"
    if not saw_owner_record:
        if unavailable_reasons:
            return [], [], unavailable_reasons[0]
        return [], [], "owner_record_missing"
    return [], [], "no_owner_citation_or_helped_mark"


def _recover_for_meeting(
    row: Mapping[str, Any],
    *,
    tenant_id: str,
    reader: OwnerReceiptReader,
) -> tuple[list[str], str | None]:
    meeting_id = str(row["source_event_id"]).strip()
    persona_id = str(row.get("persona_id") or "").strip()
    detail, err = reader.get_meeting(meeting_id)
    if err:
        if err == "http_404":
            return [], "owner_record_missing"
        return [], f"owner_unavailable:consultation:{err}"
    assert detail is not None
    if str(detail.get("meeting_id") or "").strip() != meeting_id:
        return [], "unverified_request_binding"
    if str(detail.get("tenant_id") or "").strip() != tenant_id:
        return [], "unverified_scope"
    if str(detail.get("status") or "").strip().lower() in {"refused", "failed", "cancelled"}:
        return [], "owner_decision_not_accepted"
    case_file = detail.get("case_file")
    if not isinstance(case_file, Mapping):
        return [], "owner_record_missing"
    subject = case_file.get("subject") if isinstance(case_file.get("subject"), Mapping) else {}
    if str(subject.get("tenant_id") or "").strip() != tenant_id:
        return [], "unverified_scope"
    if persona_id:
        meeting_persona = str(
            subject.get("persona_id") or detail.get("subject_persona_id") or detail.get("persona_id") or ""
        ).strip()
        if meeting_persona != persona_id:
            return [], "unverified_scope"
    if str(subject.get("decision_type") or "").strip() != "consult":
        return [], "decision_type_mismatch"
    if not _case_file_request_matches(case_file, row["request_id"]):
        return [], "unverified_request_binding"

    case_items = _case_file_item_index(case_file)
    if not case_items:
        return [], "no_owner_citation"

    # Extract citations ONLY from accepted synthesis proposals and accepted round positions.
    # Never promote case_file_items, top-level evidence_refs (candidates), rejected proposals, or prompt text.
    raw_citations: list[str] = []
    synthesis = detail.get("synthesis") if isinstance(detail.get("synthesis"), Mapping) else {}
    for prop in synthesis.get("proposals") or []:
        if isinstance(prop, Mapping):
            for cit in prop.get("citations") or []:
                cstr = str(cit or "").strip()
                if cstr:
                    raw_citations.append(cstr)
    for rnd in detail.get("rounds") or []:
        if not isinstance(rnd, Mapping):
            continue
        for pos in rnd.get("positions") or []:
            if isinstance(pos, Mapping):
                for cit in pos.get("citations") or []:
                    if isinstance(cit, Mapping):
                        cstr = str(cit.get("item_id") or cit.get("id") or cit.get("source_id") or "").strip()
                    else:
                        cstr = str(cit or "").strip()
                    if cstr:
                        raw_citations.append(cstr)

    if not raw_citations:
        return [], "no_owner_citation"
    refs = _refs_from_case_file_items(raw_citations, case_items, allow_source_id_alias=True)
    if not refs:
        return [], "no_owner_citation"
    return refs, None


def _recover_for_panel(
    row: Mapping[str, Any],
    *,
    tenant_id: str,
    reader: OwnerReceiptReader,
) -> tuple[list[str], str | None]:
    request_id = str(row["source_event_id"]).strip()
    persona_id = str(row.get("persona_id") or "").strip()
    decision_type = str(row.get("caller_decision_type") or "").strip()
    pair, err = reader.get_panel(request_id)
    if err:
        if err == "http_404":
            return [], "owner_record_missing"
        return [], f"owner_unavailable:consultation:{err}"
    assert pair is not None
    req, transcript = pair
    if str(req.get("request_id") or "").strip() != request_id:
        return [], "unverified_request_binding"
    if str(req.get("tenant_id") or "").strip() != tenant_id:
        return [], "unverified_scope"
    if str(req.get("status") or "").strip().lower() in {"cancelled", "failed"}:
        return [], "owner_decision_not_accepted"
    if str(transcript.get("request_id") or "").strip() != request_id:
        return [], "unverified_request_binding"
    events = [e for e in (transcript.get("events") or []) if isinstance(e, Mapping)]
    attached = [e for e in events if e.get("event_type") == "panel_case_file_attached"]
    if not attached:
        return [], "owner_record_missing"
    distinct_cf_ids = {
        str((e.get("content") or {}).get("case_file_id") or "").strip()
        for e in attached
        if isinstance(e.get("content"), Mapping)
    }
    if len(distinct_cf_ids) != 1:
        return [], "unverified_request_binding"
    content = attached[-1].get("content")
    if not isinstance(content, Mapping):
        return [], "case_file_binding_invalid"
    if str(content.get("request_id") or "").strip() != request_id:
        return [], "unverified_request_binding"
    initiator = str(content.get("initiator_persona_id") or "").strip()
    if persona_id and initiator and initiator != persona_id:
        return [], "unverified_scope"
    verified_cf, cf_err = _verify_raw_case_file(
        content.get("case_file"),
        expected_tenant=tenant_id,
        request_id=row["request_id"],
        expected_persona=persona_id or None,
        expected_decision_type=decision_type,
        expected_case_file_id=str(content.get("case_file_id") or "").strip() or None,
        expected_digest=str(content.get("digest") or "").strip() or None,
        require_exact_digest=True,
    )
    if cf_err or verified_cf is None:
        return [], cf_err or "case_file_binding_invalid"
    cf_id = str(verified_cf["case_file_id"])
    cf_digest = str(verified_cf["digest"])
    case_items = _case_file_item_index(verified_cf)

    raw_citations: list[str] = []
    for ev in events:
        etype = str(ev.get("event_type") or "")
        if etype in {"panel_case_file_attached", "panel_case_file_unavailable", "panel_contribution_rejected"}:
            continue
        ec = ev.get("content")
        actor = ev.get("actor")
        if not isinstance(ec, Mapping) or not isinstance(actor, Mapping):
            continue
        if actor.get("actor_type") != "persona":
            continue
        if str(ec.get("case_file_id") or "") != cf_id or str(ec.get("digest") or "") != cf_digest:
            continue
        for claim in ec.get("claims") or []:
            if isinstance(claim, Mapping):
                for ref in claim.get("evidence_refs") or []:
                    if str(ref or "").strip():
                        raw_citations.append(str(ref).strip())
        for ref in ec.get("summary_evidence_refs") or []:
            if str(ref or "").strip():
                raw_citations.append(str(ref).strip())

    if not raw_citations:
        return [], "no_owner_citation"
    refs = _refs_from_case_file_items(raw_citations, case_items)
    if not refs:
        return [], "no_owner_citation"
    return refs, None


def _recover_for_research_demand(
    row: Mapping[str, Any],
    *,
    tenant_id: str,
    reader: OwnerReceiptReader,
) -> tuple[list[str], str | None]:
    demand_id = str(row["source_event_id"]).strip()
    persona_id = str(row.get("persona_id") or "").strip()
    demands, err = reader.list_research_demands(persona_id or None)
    if err:
        return [], f"owner_unavailable:research:{err}"
    assert demands is not None
    matches = [d for d in demands if str(d.get("demand_id") or "").strip() == demand_id]
    if not matches:
        return [], "owner_record_missing"
    if len(matches) > 1:
        return [], "unverified_request_binding"
    demand = matches[0]
    if str(demand.get("tenant_id") or "").strip() != tenant_id:
        return [], "unverified_scope"
    if persona_id and str(demand.get("persona_id") or "").strip() != persona_id:
        return [], "unverified_scope"
    verified_cf, cf_err = _verify_raw_case_file(
        demand.get("case_file"),
        expected_tenant=tenant_id,
        request_id=row["request_id"],
        expected_persona=persona_id or None,
        expected_decision_type="research_demand",
        expected_case_file_id=str(demand.get("case_file_id") or "").strip() or None,
        expected_digest=str(demand.get("case_file_digest") or "").strip() or None,
        require_exact_digest=True,
    )
    if cf_err or verified_cf is None:
        return [], cf_err or "case_file_binding_invalid"
    influence = demand.get("retrieval_influence")
    if not isinstance(influence, Mapping):
        return [], "no_owner_citation"
    # Automatic demand opening attaches all candidate items with influence_state='influence_unknown'.
    # Never promote unconfirmed candidate attachments into relevance labels.
    if str(influence.get("influence_state") or "").strip() != "confirmed_influence":
        return [], "unconfirmed_candidate_attachment"
    meta = influence.get("metadata") if isinstance(influence.get("metadata"), Mapping) else {}
    if (
        str(meta.get("tenant_id") or "").strip() != tenant_id
        or str(meta.get("demand_id") or "").strip() != demand_id
        or str(meta.get("case_file_id") or "").strip() != str(verified_cf["case_file_id"])
        or str(meta.get("case_file_digest") or "").strip() != str(verified_cf["digest"])
    ):
        return [], "case_file_binding_invalid"
    cited = [str(x).strip() for x in (meta.get("cited_item_ids") or []) if str(x or "").strip()]
    if not cited:
        return [], "no_owner_citation"
    refs = _refs_from_case_file_items(cited, _case_file_item_index(verified_cf))
    if not refs:
        return [], "no_owner_citation"
    return refs, None


def _recover_for_evolution_child(
    row: Mapping[str, Any],
    *,
    tenant_id: str,
    reader: OwnerReceiptReader,
) -> tuple[list[str], str | None]:
    decision_id = str(row["source_event_id"]).strip()
    persona_id = str(row.get("persona_id") or "").strip()
    runs, err = reader.list_research_runs()
    if runs is None:
        return [], f"owner_unavailable:research:{err or 'unavailable'}"
    matches = []
    for run in runs:
        parameters = run.get("parameters") if isinstance(run.get("parameters"), Mapping) else {}
        run_dec = str(parameters.get("decision_id") or run.get("decision_id") or "").strip()
        if run_dec == decision_id:
            matches.append(run)
    if len(matches) > 1:
        return [], "unverified_request_binding"
    if err:
        # Uniqueness of the matching run (or confirmed absence) requires a complete paginated read.
        return [], f"owner_unavailable:research:{err}"
    if not matches:
        return [], "owner_record_missing"
    run = matches[0]
    if str(run.get("tenant_id") or "").strip() != tenant_id:
        return [], "unverified_scope"
    parameters = run.get("parameters") if isinstance(run.get("parameters"), Mapping) else {}
    pool_member = parameters.get("pool_member") if isinstance(parameters.get("pool_member"), Mapping) else {}
    member_persona = str(pool_member.get("persona_id") or "").strip()
    if persona_id and member_persona and member_persona != persona_id:
        return [], "unverified_scope"
    if str(run.get("status") or "").strip().lower() in {"failed", "rejected", "canceled", "cancelled"}:
        return [], "owner_decision_not_accepted"
    if run.get("evolution_case_file_refusal"):
        return [], "owner_decision_not_accepted"
    child_ctx = run.get("evolution_child_context")
    if not isinstance(child_ctx, Mapping):
        return [], "no_owner_citation"
    verified_cf, cf_err = _verify_raw_case_file(
        run.get("evolution_case_file"),
        expected_tenant=tenant_id,
        request_id=row["request_id"],
        expected_persona=persona_id or None,
        expected_decision_type="evolution_proposal",
        expected_case_file_id=str(child_ctx.get("case_file_id") or "").strip() or None,
        expected_digest=str(child_ctx.get("case_file_digest") or "").strip() or None,
        require_exact_digest=True,
    )
    if cf_err or verified_cf is None:
        return [], cf_err or "case_file_binding_invalid"
    addresses = child_ctx.get("addresses_lessons")
    if not isinstance(addresses, Mapping) or addresses.get("none_applicable") is True:
        return [], "no_owner_citation"
    cited = [str(x).strip() for x in (addresses.get("lesson_ids") or []) if str(x or "").strip()]
    if not cited:
        return [], "no_owner_citation"
    refs = _refs_from_case_file_items(cited, _case_file_item_index(verified_cf))
    if not refs:
        return [], "no_owner_citation"
    return refs, None


def _ineligible_reason(row: Mapping[str, Any], tenant_id: str, authorized_personas: set[str]) -> str | None:
    """Why a logged request is not an eligible query at all, labelled or not."""
    # 1. Live request origin check.
    if str(row.get("origin") or "") != "live_request":
        return "non_live_origin"

    # 2. Strict tenant + authorized persona scope check.
    row_persona = str(row.get("persona_id") or "").strip()
    if not tenant_id or str(row.get("tenant_id") or "").strip() != tenant_id:
        return "unverified_scope"
    if bool(row.get("persona_private")) and not row_persona:
        return "unverified_scope"
    if row_persona and row_persona not in authorized_personas:
        return "unverified_scope"

    # 3. Synthetic request check (never promote synthetic/probe/smoke requests into labels).
    req_id = str(row.get("request_id") or "").strip()
    if (
        not req_id
        or _is_synthetic_identifier(req_id)
        or _is_synthetic_identifier(row.get("source_event_id"))
        or _is_synthetic_identifier(row.get("caller_decision_type"))
    ):
        return "synthetic_request"
    return None


def recover_owner_labels(
    rows: Sequence[Mapping[str, Any]],
    *,
    tenant_id: str,
    personas: Sequence[str] | None = None,
    owner_config: OwnerEvidenceConfig | None = None,
    budget: ReadBudget | None = None,
    http_get: Callable[..., Any] | None = None,
    duplicate_source_event_ids: Sequence[str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, Any]]:
    """Recover read-only evaluation labels by joining served queries to canonical owner receipts."""
    eff_tenant = str(tenant_id or "").strip()
    authorized_personas = {str(p).strip() for p in (personas or []) if str(p or "").strip()}
    eff_budget = budget or ReadBudget()
    eff_budget.queries_scanned = len(rows)
    eff_config = owner_config if owner_config is not None else OwnerEvidenceConfig.from_env()
    reader = OwnerReceiptReader(eff_config, tenant_id=eff_tenant, budget=eff_budget, http_get=http_get)

    # Pre-count live requests per (tenant, source_event_id) to fail closed on duplicate/retried events.
    event_counts: Counter[tuple[str, str]] = Counter()
    for r in rows:
        if str(r.get("origin") or "") != "live_request":
            continue
        ev = str(r.get("source_event_id") or "").strip()
        rt = str(r.get("tenant_id") or "").strip()
        if ev and rt:
            event_counts[(rt, ev)] += 1
    external_dups = {str(e).strip() for e in (duplicate_source_event_ids or []) if str(e or "").strip()}

    by_path: dict[str, dict[str, Any]] = {
        path: {
            "scanned": 0,
            "eligible": 0,
            "labelled": 0,
            "excluded": 0,
            "support_kinds": Counter(),
            "excluded_by_reason": Counter(),
        }
        for path in CALLER_PATHS
    }

    combined_labels: dict[str, set[str]] = defaultdict(set)
    labelled_from_citation = 0
    labelled_from_helped = 0

    for row in rows:
        qid = str(row.get("query_log_id") or "").strip()
        path = classify_caller_path(row)
        bucket = by_path[path]
        bucket["scanned"] += 1

        def _exclude(reason: str) -> None:
            bucket["excluded"] += 1
            bucket["excluded_by_reason"][reason] += 1

        # 1-3. Only a live, in-scope, non-synthetic request is an eligible query.
        ineligible = _ineligible_reason(row, eff_tenant, authorized_personas)
        if ineligible:
            _exclude(ineligible)
            continue
        row_tenant = str(row.get("tenant_id") or "").strip()
        req_id = str(row.get("request_id") or "").strip()
        source_event_id = str(row.get("source_event_id") or "").strip()

        # 4. Attribution & caller-path admission.
        if path == "unattributed":
            _exclude("missing_attribution")
            continue
        if path == "unknown":
            _exclude("unknown_caller_path")
            continue

        # Each case-file request carries the subject persona. A public log
        # row without that identity cannot prove an owner receipt belongs to it.
        if not str(row.get("persona_id") or "").strip():
            _exclude("unverified_scope")
            continue

        # 5. Duplicate requests for the same durable event fail closed (ambiguous retry refusal).
        if event_counts[(row_tenant, source_event_id)] > 1 or source_event_id in external_dups:
            _exclude("duplicate_requests_for_event")
            continue

        # 6. Exact served request binding.
        exp_req_id = expected_request_id(path, source_event_id)
        if not exp_req_id or req_id != exp_req_id:
            _exclude("unverified_request_binding")
            continue

        # 7. Actual returned results must exist on this served request.
        returned = _build_returned_resolver(row)
        if not returned:
            _exclude("no_returned_results")
            continue

        # 8. Join to canonical owner receipt for this caller path.
        citation_refs: list[str] = []
        helped_refs: list[str] = []
        fail_reason: str | None = None
        if path == "persona_cycle":
            citation_refs, helped_refs, fail_reason = _recover_for_persona_cycle(
                row,
                tenant_id=eff_tenant,
                authorized_personas=authorized_personas,
                reader=reader,
            )
        elif path == "meeting":
            citation_refs, fail_reason = _recover_for_meeting(row, tenant_id=eff_tenant, reader=reader)
        elif path == "panel":
            citation_refs, fail_reason = _recover_for_panel(row, tenant_id=eff_tenant, reader=reader)
        elif path == "research_demand":
            citation_refs, fail_reason = _recover_for_research_demand(row, tenant_id=eff_tenant, reader=reader)
        elif path == "evolution_child":
            citation_refs, fail_reason = _recover_for_evolution_child(row, tenant_id=eff_tenant, reader=reader)

        if fail_reason:
            _exclude(fail_reason)
            continue

        # 9. Intersect verified owner citation/helped refs strictly against THIS request's returned sources.
        matched_citation, ambig_cit = _resolve_candidate_refs_to_returned(citation_refs, returned)
        matched_helped, ambig_help = _resolve_candidate_refs_to_returned(helped_refs, returned)
        if ambig_cit or ambig_help:
            _exclude("ambiguous_returned_source_mapping")
            continue
        matched_all = matched_citation | matched_helped
        if not matched_all:
            _exclude("cited_item_not_in_returned_results")
            continue

        combined_labels[qid].update(matched_all)
        bucket["eligible"] += 1
        bucket["labelled"] += 1
        if matched_citation:
            bucket["support_kinds"]["owner_citation"] += 1
            labelled_from_citation += 1
        if matched_helped:
            bucket["support_kinds"]["memory_helped_mark"] += 1
            labelled_from_helped += 1

    rendered_by_path: dict[str, Any] = {}
    for path in CALLER_PATHS:
        b = by_path[path]
        rendered_by_path[path] = {
            "scanned": b["scanned"],
            "eligible": b["eligible"],
            "labelled": b["labelled"],
            "excluded": b["excluded"],
            "support_kinds": dict(sorted(b["support_kinds"].items())),
            "excluded_by_reason": dict(sorted(b["excluded_by_reason"].items())),
        }

    unavailable_sources = [
        {"owner": owner, "reason": reason, "occurrences": count}
        for (owner, reason), count in sorted(reader.unavailable_by_owner_reason.items())
    ]

    summary = {
        "tenant_id": eff_tenant,
        "authorized_personas": sorted(authorized_personas),
        "read_only": True,
        "writes_performed": eff_budget.writes_performed,
        "bounds_and_cost": eff_budget.to_report(),
        "totals": {
            "scanned": sum(b["scanned"] for b in by_path.values()),
            "eligible": sum(b["eligible"] for b in by_path.values()),
            "labelled": len(combined_labels),
            "labelled_from_owner_citation": labelled_from_citation,
            "labelled_from_memory_helped": labelled_from_helped,
            "excluded": sum(b["excluded"] for b in by_path.values()),
        },
        "by_caller_path": rendered_by_path,
        "unavailable_sources": unavailable_sources,
    }
    return dict(combined_labels), summary


def _ranker_version(row: Mapping[str, Any]) -> str:
    # Query-log rows carry no ranker_version; a candidate record may state it.
    return str(row.get("ranker_version") or LOGGED_MODE_RANKERS.get(str(row.get("retrieval_mode"))) or "")


def _query_identity(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """The same question asked under the same scope; query_log_id differs per served request."""
    return tuple(str(row.get(k) or "") for k in ("tenant_id", "persona_id", "workspace_id", "query_text"))


def _latency_ms(row: Mapping[str, Any]) -> float | None:
    try:
        value = float(row.get("latency_ms"))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _evaluate(samples: Mapping[str, tuple[Mapping[str, Any], set[str]]]) -> dict[str, Any]:
    """recall@10, nDCG@10 and p95 latency for {query key: (served row, relevant source ids)}."""
    from ranx import Qrels, Run, evaluate

    qrels = Qrels({key: {s: 1 for s in relevant} for key, (_, relevant) in samples.items()})
    run = Run({
        key: {sid: float(len(r["returned_source_event_ids"]) - i)
              for i, sid in enumerate(r["returned_source_event_ids"])} or {"": 0.0}
        for key, (r, _) in samples.items()
    })
    result = evaluate(qrels, run, ["recall@10", "ndcg@10"])
    times = [_latency_ms(r) for r, _ in samples.values()]
    return {
        "queries": len(samples),
        **{k: float(v) for k, v in result.items()},
        "p95_latency_ms": None if None in times else sorted(times)[math.ceil(len(times) * 0.95) - 1],
    }


def query_batch(
    rows: Sequence[Mapping[str, Any]],
    labels: Mapping[str, set[str]],
) -> tuple[dict[tuple[str, str, str, str], list[Mapping[str, Any]]], list[list[Mapping[str, Any]]]]:
    """(labelled queries by identity, identities whose logged rows disagree on labels)."""
    grouped: dict[tuple[str, str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[_query_identity(row)].append(row)
    batch: dict[tuple[str, str, str, str], list[Mapping[str, Any]]] = {}
    mismatched: list[list[Mapping[str, Any]]] = []
    for identity, group in sorted(grouped.items()):
        label_sets = {frozenset(labels.get(str(r["query_log_id"])) or ()) for r in group}
        if not any(label_sets):
            continue
        batch[identity] = group
        if len(label_sets) > 1:
            mismatched.append(group)
    return batch, mismatched


def assess_comparison(
    rows: Sequence[Mapping[str, Any]],
    labels: Mapping[str, set[str]],
    ranked: Sequence[Mapping[str, Any]] = (),
    *,
    refusals: Sequence[Mapping[str, Any]] = (),
    cohort_truncated: bool = False,
) -> tuple[dict[str, Any], dict[str, dict[tuple[str, str, str, str], list[Mapping[str, Any]]]]]:
    """Check that the replayed rankings cover the logged batch; return (assessment, rankings by mode and query).

    ``rows`` are the logged requests and only define the batch and its labels. ``ranked`` are
    the replayed rankings; a logged ranking is never a comparison candidate.
    """
    batch, mismatched = query_batch(rows, labels)
    by_mode: dict[str, dict[tuple[str, str, str, str], list[Mapping[str, Any]]]] = {
        mode: defaultdict(list) for mode in COMPARISON_MODES
    }
    unrecognized = 0
    for row in ranked:
        mode = RANKER_MODES.get(str(row.get("ranker_version") or ""))
        if mode is None:
            unrecognized += 1
            continue
        by_mode[mode][_query_identity(row)].append(row)

    missing: list[dict[str, Any]] = []

    def _miss(reason: str, mode: str | None = None, affected: Sequence[Mapping[str, Any]] = (), **extra: Any) -> None:
        item: dict[str, Any] = {"reason": reason, **({"mode": mode} if mode else {}), **extra}
        if affected:
            item["query_log_ids"] = sorted({str(r["query_log_id"]) for r in affected})[:MAX_LISTED_QUERY_IDS]
        missing.append(item)

    refused: dict[tuple[str, str], tuple[set[str], set[str]]] = {}
    if refusals:
        from services.search.evaluation.replay_rankings import PUBLIC_REPLAY_DETAILS

        for refusal in refusals:
            ids, details = refused.setdefault(
                (str(refusal["reason"]), str(refusal.get("mode") or "")), (set(), set()))
            ids.update(refusal["query_log_ids"])
            # Callers can supply refusals directly, including arbitrary error text.
            detail = refusal.get("detail")
            if isinstance(detail, str) and detail in PUBLIC_REPLAY_DETAILS:
                details.add(detail)
    for (reason, mode), (ids, details) in sorted(refused.items()):
        _miss(reason, mode or None, [{"query_log_id": i} for i in ids],
              rows=len(ids), **({"detail": sorted(details)[:3]} if details else {}))

    modes: dict[str, Any] = {}
    for mode in COMPARISON_MODES:
        samples = {q: by_mode[mode][q] for q in batch if q in by_mode[mode]}
        served = [r for group in samples.values() for r in group]
        modes[mode] = {
            "queries": len(samples),
            "ranker_versions": sorted({str(r["ranker_version"]) for r in served}),
            "model_names": sorted({str(r.get("model_name") or "") for r in served}) if mode in EMBEDDING_MODES else [],
        }
        if not samples:
            _miss("no_replayed_sample", mode)
            continue
        absent = [q for q in batch if q not in samples]
        if absent:
            _miss("missing_queries", mode, [r for q in absent for r in batch[q]], queries=len(absent))
        duplicated = [group for group in samples.values() if len(group) > 1]
        if duplicated:
            _miss("duplicate_samples", mode, [r for g in duplicated for r in g], queries=len(duplicated))
        untimed = [r for r in served if _latency_ms(r) is None]
        if untimed:
            _miss("missing_latency", mode, untimed, queries=len({_query_identity(r) for r in untimed}))

    if mismatched:
        _miss("label_mismatch", affected=[r for g in mismatched for r in g], queries=len(mismatched))

    models = {name for mode in EMBEDDING_MODES for name in modes[mode]["model_names"]}
    if "" in models:
        _miss("missing_model_identity")
    if len(models - {""}) > 1:
        _miss("mixed_model_identity", model_names=sorted(models - {""}))
    if len(batch) < MIN_QUERIES:
        _miss("batch_below_threshold", queries=len(batch), required=MIN_QUERIES)
    if cohort_truncated:
        _miss("cohort_truncated")

    assessment = {
        "status": "incomplete" if missing else "complete",
        "label_bias": (
            "Only sources returned for the original request and either cited by the owner "
            "or marked 'helped' in a verified Memory receipt can receive labels. "
            "Relevance of unexposed sources remains unjudged. This exposure bias can favor "
            "modes that reproduce the served ranking over modes that surface new relevant sources."
        ),
        "required_modes": list(COMPARISON_MODES),
        "batch_queries": len(batch),
        "modes": modes,
        "unrecognized_ranker_rows": unrecognized,
        "missing": missing,
        "metrics": [],
    }
    return assessment, by_mode


def validate_qualified_cohort(
    rows: Sequence[Mapping[str, Any]],
    labels: Mapping[str, set[str]],
) -> tuple[list[Mapping[str, Any]], int]:
    """Verify minimum qualified query count and non-templated diversity before replay or scoring."""
    labelled = [r for r in rows if labels.get(str(r["query_log_id"]))]
    # The same query logged under several modes is one query: count each identity once
    # per repetition within its busiest mode.
    per_mode = Counter((RANKER_MODES.get(_ranker_version(r)), _query_identity(r)) for r in labelled)
    repeats: Counter[tuple[str, str, str, str]] = Counter()
    for (_, identity), count in per_mode.items():
        repeats[identity] = max(repeats[identity], count)
    texts = [identity[3] for identity in repeats.elements()]
    qualified_queries = len(repeats)
    if qualified_queries < MIN_QUERIES:
        raise _CohortRefusal(
            "batch_below_threshold", f"Only {qualified_queries} real labelled queries recorded; need at least {MIN_QUERIES}"
        )
    refuse_templated(texts)
    return labelled, qualified_queries


def _cohort_inventory(
    rows: Sequence[Mapping[str, Any]],
    labels: Mapping[str, set[str]],
    budget: ReadBudget,
    recovery: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Only project aggregate counts from the same groups and gate used by replay."""
    batch, mismatched = query_batch(rows, labels)
    reasons = []
    if budget.queries_truncated:
        reasons.append("cohort_truncated")
    if budget.owner_reads_truncated or budget.owner_reads_skipped_budget:
        reasons.append("owner_reads_truncated")
    if budget.owner_reads_failed or any(
        source["reason"] not in {"owner_read_budget_exceeded", "owner_store_truncated", "owner_pagination_truncated"}
        for source in recovery["unavailable_sources"]
    ):
        reasons.append("owner_read_unavailable")
    partial = bool(reasons)
    try:
        validate_qualified_cohort(rows, labels)
    except _CohortRefusal as exc:
        reasons.append(exc.reason)
    if mismatched:
        reasons.append("label_mismatch")

    # Replay needs a receipt on every logged request of an identity. Count
    # presence only, without reading a key or trusting any receipt field.
    recorded = sum(
        all(isinstance(r.get("replay_context"), Mapping) and r["replay_context"] for r in group)
        for group in batch.values()
    )
    return {
        "status": "inventory_partial" if partial else "inventory",
        "queries_scanned": budget.queries_scanned,
        "qualified_queries": len(batch),
        "required_queries": MIN_QUERIES,
        "recorded_context_queries": recorded,
        "missing_context_queries": len(batch) - recorded,
        "reasons": reasons,
    }, 2 if partial else 0


def score(
    rows: list[dict[str, Any]],
    labels: dict[str, set[str]],
    ranked: Sequence[Mapping[str, Any]] = (),
    *,
    refusals: Sequence[Mapping[str, Any]] = (),
    cohort_truncated: bool = False,
) -> dict[str, Any]:
    labelled, qualified_queries = validate_qualified_cohort(rows, labels)

    by_group: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for r in labelled:
        by_group[(r["model_name"], r["retrieval_mode"])].append(r)
    diagnostics = [
        {"model_name": model, "mode": mode,
         **_evaluate({str(r["query_log_id"]): (r, labels[str(r["query_log_id"])]) for r in group})}
        for (model, mode), group in sorted(by_group.items())
    ]

    comparison, by_mode = assess_comparison(
        rows, labels, ranked, refusals=refusals, cohort_truncated=cohort_truncated)
    if comparison["status"] == "complete":
        for mode in COMPARISON_MODES:
            samples = {
                str(i): (group[0], labels[str(group[0]["query_log_id"])])
                for i, (_, group) in enumerate(sorted(by_mode[mode].items()))
            }
            comparison["metrics"].append({"mode": mode, **_evaluate(samples)})
    return {"labelled_queries": qualified_queries, "group_diagnostics": diagnostics, "comparison": comparison}


def replay_batch(
    rows: Sequence[Mapping[str, Any]],
    labels: Mapping[str, set[str]],
    *,
    dsn: str,
    contexts_path: Path | None = None,
    evidence_store: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Replay the labelled batch read-only; return (rankings, refusals)."""
    from services.search.evaluation import replay_context, replay_rankings

    batch, mismatched = query_batch(rows, labels)
    for group in mismatched:  # no single label set to score against
        del batch[_query_identity(group[0])]
    contexts: Mapping[str, Any] | None = None
    if contexts_path is not None:
        try:
            contexts = replay_context.parse_replay_contexts(contexts_path.read_text(encoding="utf-8"))
        except replay_context.ReplayContextError as exc:
            refused_ids = list(exc.query_log_ids) or sorted(
                {str(r.get("query_log_id") or "") for group in batch.values() for r in group}
            )
            return [], [{"reason": exc.reason, "detail": exc.detail, "query_log_ids": refused_ids}]
        except (OSError, ValueError):
            raise _EvaluationRefusal("access_context_unavailable") from None
    key = replay_context.configured_signing_key()
    # Every recorded context is traced to its request before any document is opened.
    prepared, refusals = replay_rankings.prepare(batch, contexts, key)
    if refusals or not prepared:
        return [], refusals
    from services.search.pg_store import build_search_evidence_repository

    if os.getenv("SEARCH_EVIDENCE_BACKEND", "jsonl").strip().lower() != "postgres":
        if evidence_store is None or not evidence_store.is_file():
            raise _EvaluationRefusal("--evidence-store must name the existing evidence JSONL used by the index")
    ranked, refusals = replay_rankings._replay_prepared(
        batch, prepared, backend=replay_rankings.ReplayReadOnlyBackend(dsn),
        repository=build_search_evidence_repository(evidence_store or Path("unused")),
        modes=COMPARISON_MODES)
    return [r for group in ranked.values() for r in group], refusals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.getenv("PANTHEON_SEARCH_POSTGRES_DSN"))
    parser.add_argument("--tenant", default="default")
    parser.add_argument("--persona", action="append", default=[],
                        help="authorized persona scope whose private queries to include (repeatable)")
    parser.add_argument("--max-queries", type=int, default=DEFAULT_MAX_QUERIES,
                        help=f"maximum recorded live queries to inspect (1..{MAX_QUERIES_CEILING})")
    parser.add_argument("--max-owner-reads", type=int, default=DEFAULT_MAX_OWNER_READS,
                        help=f"maximum owner read calls allowed (1..{MAX_OWNER_READS_CEILING})")
    parser.add_argument("--ooda-packet-store", type=Path, default=None,
                        help="optional read-only OODA packet store path")
    parser.add_argument("--persona-memory-store", type=Path, default=None,
                        help="optional read-only persona memory JSON path")
    parser.add_argument("--replay-contexts", type=Path, default=None,
                        help="optional external JSON {query_log_id: recorded access context}; defaults to persisted retrieval_query_log.replay_context")
    parser.add_argument("--evidence-store", type=Path, default=None,
                        help="evidence JSONL behind the index (unused when SEARCH_EVIDENCE_BACKEND=postgres)")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--inventory-only", action="store_true",
                        help="count labelled queries and persisted context coverage without replay or scoring")
    args = parser.parse_args(argv)
    report, code = _run(args)
    raw = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        try:
            args.report.write_text(raw, encoding="utf-8")
        except (OSError, ValueError):
            if args.inventory_only:
                report = {"status": "unavailable", "reasons": ["report_write_failed"]}
            else:
                report = {"task_id": report["task_id"], "accepted": False,
                          "status": "unavailable", "reason": "report_write_failed"}
            raw = json.dumps(report) + "\n"
            code = 2
    print(raw, end="")
    return code


def _run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    report: dict[str, Any] = {"task_id": "RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113", "accepted": False}
    failure_reason = "cohort_read_unavailable"
    try:
        if not args.dsn:
            raise _EvaluationRefusal("No retrieval database DSN configured")
        max_queries = _clamp_bound(args.max_queries, default=DEFAULT_MAX_QUERIES, ceiling=MAX_QUERIES_CEILING)
        max_owner_reads = _clamp_bound(
            args.max_owner_reads, default=DEFAULT_MAX_OWNER_READS, ceiling=MAX_OWNER_READS_CEILING
        )
        budget = ReadBudget(max_queries=max_queries, max_owner_reads=max_owner_reads)
        rows, cohort_meta = load_recorded_cohort(
            args.dsn, args.tenant, args.persona, max_queries=max_queries
        )
        budget.queries_scanned = cohort_meta["queries_scanned"]
        budget.queries_truncated = cohort_meta["queries_truncated"]
        failure_reason = "label_recovery_unavailable"
        owner_config = OwnerEvidenceConfig.from_env(
            ooda_packet_store=args.ooda_packet_store,
            persona_memory_store=args.persona_memory_store,
        )
        labels, recovery = recover_owner_labels(
            rows,
            tenant_id=args.tenant,
            personas=args.persona,
            owner_config=owner_config,
            budget=budget,
            duplicate_source_event_ids=cohort_meta["duplicate_source_event_ids"],
        )
        report["label_recovery"] = recovery
        truncated = cohort_meta["queries_truncated"]
        # An excluded request is not coverage; an eligible unlabelled one still shows as a mismatch.
        personas = set(recovery["authorized_personas"])
        rows = [r for r in rows if not _ineligible_reason(r, recovery["tenant_id"], personas)]
        if args.inventory_only:
            return _cohort_inventory(rows, labels, budget, recovery)
        failure_reason = "cohort_validation_unavailable"
        # Listed even when the replay or the scoring is refused.
        report["comparison"] = assess_comparison(rows, labels, cohort_truncated=truncated)[0]
        report["replay"] = []
        validate_qualified_cohort(rows, labels)
        failure_reason = "replay_unavailable"
        ranked, refusals = replay_batch(
            rows, labels, dsn=args.dsn, contexts_path=args.replay_contexts,
            evidence_store=args.evidence_store)
        # Query text stays out of the report; the query log already holds it under RLS.
        report["replay"] = [
            {k: v for k, v in r.items()
             if k not in {"tenant_id", "persona_id", "workspace_id", "query_text", "filters"}}
            for r in ranked
        ]
        report["comparison"] = assess_comparison(
            rows, labels, ranked, refusals=refusals, cohort_truncated=truncated)[0]
        failure_reason = "scoring_unavailable"
        report.update(score(rows, labels, ranked, refusals=refusals, cohort_truncated=truncated))
        if report["comparison"]["status"] == "complete":
            report["status"] = "comparison_complete_pending_independent_review"
            code = 0
        else:
            report.update(status="comparison_incomplete",
                          reason="Five-mode comparison is incomplete; see comparison.missing")
            code = 2
    except Exception as exc:  # unavailable is a recorded reason, never a silent pass
        if args.inventory_only:
            # Database/owner exceptions may contain DSNs, paths or request data.
            return {"status": "unavailable", "reasons": ["inventory_unavailable"]}, 2
        reason = exc.public_message if isinstance(exc, _EvaluationRefusal) else failure_reason
        report.update(status="unavailable", reason=reason)
        if "comparison" in report:  # coverage alone is not a comparison without scores
            report["comparison"]["status"] = "incomplete"
            report["comparison"]["missing"].append({"reason": "scoring_unavailable", "detail": reason})
        code = 2
    return report, code


if __name__ == "__main__":
    raise SystemExit(main())
