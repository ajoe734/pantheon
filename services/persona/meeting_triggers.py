"""Deliberative-meeting triggers hosted by the persona daily cycle (MEETING-TRIGGERS-R2-20261116).

No scheduler is added. A meeting is opened through the consultation route
(``open_persona_meeting``); this module only decides *whether the cycle should ask*,
records why it did not, and never executes anything the meeting proposes.

Triggers (SD_PERSONA_MEETINGS_2026-11-15 sections 5, 6, 12; MT-2 revised 2026-12-03):
  MT-1  the persona's weekly evolution day
  MT-2  a recorded open harness patch candidate or a completed 20-trading-day counterfactual
        window; pending lesson candidates (including >=3) are Observe/CaseFile prompt inputs
        and never auto-convene MT-2 (discretionary lesson reviews come from consult_request)
  MT-3  first enrolled persona's cycle of the ISO week; also requests the weekly outlier
        run from the attribution owner (idempotent per ISO week)
  MT-4  each attribution record without a meeting (including records raised by a drawdown
        removal, a persona drawdown breach or a paper-loss incident)
  MT-5  a governed RegimeState transition on the macro axis or on the primary axis of any
        enrolled pool (never from a missing or proposed record)
  MT-6  quarter end, before the paper allocation run (``quarterly_review``)
  consult_request proposals for a deliberative type are opened within the budget, otherwise
  the refusal reason is recorded. Explicit continuations of cited prior Research work carry
  the exact original meeting_type and stable subject_ref via deterministic owner binding.

Every threshold comes from ``MeetingTriggerConfig`` (design values as defaults, env override).
No number here is computed by a language model; attribution numbers belong to the owner.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import os
import re
import urllib.error
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

log = logging.getLogger(__name__)

DELIBERATIVE_TYPES = ("MT-1", "MT-2", "MT-3", "MT-4", "MT-5", "MT-6")
_SLUGS = {"pool_evolution_review": "MT-1", "optimisation_review": "MT-2", "optimization_review": "MT-2",
          "strategy_ideation": "MT-3", "performance_attribution_review": "MT-4",
          "regime_interpretation": "MT-5", "quarterly_review": "MT-6"}
_OPEN_PATCH = {"draft", "previewed"}


@dataclass(frozen=True)
class MeetingTriggerConfig:
    enabled: bool = True
    counterfactual_window_days: int = 20         # MT-2: expression-layer window (trading days)
    max_meetings_per_persona_per_week: int = 3   # M9
    max_meetings_per_cycle: int = 3              # one cycle never floods the route
    max_meetings_per_day: int = 8                # M9 daily budget across this process's cycles
    mt4_max_records_per_cycle: int = 5
    attribution_lookback_days: int = 8
    quarter_end_days: int = 3                    # MT-6: last N days of the quarter and the new quarter's first days
    request_weekly_outlier_run: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "MeetingTriggerConfig":
        env = os.environ if env is None else env
        values: dict[str, Any] = {}
        for f in fields(cls):
            raw = env.get("PANTHEON_MEETING_" + f.name.upper())
            if raw is None or raw == "":
                continue
            try:
                values[f.name] = (raw.strip().lower() in {"1", "true", "yes"} if f.type in (bool, "bool")
                                  else int(raw))
            except ValueError:
                log.warning("ignoring invalid meeting trigger setting %s", f.name)
        return cls(**values)


def canonical_type(value: Any) -> str | None:
    text = str(value or "").strip()
    if text.upper() in DELIBERATIVE_TYPES:
        return text.upper()
    return _SLUGS.get(text.lower())


def iso_week(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year:04d}-W{week:02d}"


def quarter_of(day: date) -> str:
    return f"{day.year}-Q{(day.month - 1) // 3 + 1}"


def evolution_weekday(persona: Mapping[str, Any]) -> int:
    """Persona-configured weekday (metadata.meeting_evolution_weekday, 0=Mon) else a stable spread by id."""
    configured = (persona.get("metadata") or {}).get("meeting_evolution_weekday")
    if type(configured) is int and 0 <= configured <= 6:
        return configured
    return int(hashlib.sha256(str(persona["persona_id"]).encode()).hexdigest(), 16) % 5  # Mon-Fri


def _key(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:40]


# PERSONA-CYCLE-MEETING-OPEN-OUTCOME-UNKNOWN-20261201: opening a meeting composes its case file on the
# owner before it answers, which can outlast the consultation client's default read budget (10 s). The
# cycle's meeting writes therefore use their own named budget (same 30 s floor as the BFF owner writes);
# owner reads keep the client default. The env override exists for tests and operators.
MEETING_OPEN_WRITE_TIMEOUT_SECONDS = 30.0
MEETING_OPEN_WRITE_TIMEOUT_ENV = "PANTHEON_PERSONA_MEETING_OPEN_TIMEOUT_SECONDS"
OUTCOME_UNKNOWN_REASON = "owner_write_outcome_unknown"
READBACK_LIMIT = 500  # one owner list page (the owner's maximum), filtered to this persona and type


def meeting_open_timeout_seconds(env: Mapping[str, str] | None = None) -> float:
    raw = (os.environ if env is None else env).get(MEETING_OPEN_WRITE_TIMEOUT_ENV, "")
    try:
        value = float(raw) if str(raw).strip() else MEETING_OPEN_WRITE_TIMEOUT_SECONDS
    except ValueError:
        return MEETING_OPEN_WRITE_TIMEOUT_SECONDS
    return value if math.isfinite(value) and value > 0 else MEETING_OPEN_WRITE_TIMEOUT_SECONDS


def _causes(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and len(out) < 6 and cur not in out:
        out.append(cur)
        cur = cur.__cause__ or cur.__context__
    return out


def _classify(exc: Exception) -> tuple[str, bool]:
    """``(bounded reason, outcome_unknown)`` for an opener failure; never a body or a URL.

    ``outcome_unknown`` is true only when the request reached the owner and the answer was lost
    (a read timeout or a dropped connection after sending): the owner may hold the meeting.
    """
    payload = getattr(exc, "payload", None)
    if isinstance(payload, Mapping) and payload.get("reason"):
        return str(payload["reason"])[:120], False
    status = getattr(exc, "status_code", None)
    if type(status) is int and status > 0:
        return f"owner_http_{status}", False
    # the root too: a truncated body (http.client.IncompleteRead) escapes the client unwrapped
    for cause in _causes(exc):
        if isinstance(cause, urllib.error.URLError) and not isinstance(cause, urllib.error.HTTPError):
            return "owner_unreachable", False  # failed while connecting or sending: nothing was committed
        if isinstance(cause, TimeoutError):
            return "owner_write_timeout", True
        if isinstance(cause, (ConnectionError, http.client.HTTPException)):
            return "owner_unreachable", True  # sent, then the connection was lost before the answer
        if isinstance(cause, OSError):
            return "owner_unreachable", False
        if isinstance(cause, ValueError):
            return "owner_invalid_response", False
    if type(exc).__name__ == "ConsultationClientError":
        return ("owner_unconfigured" if "not configured" in str(exc) else "owner_error"), False
    return (type(exc).__name__ + ":" + str(status or ""))[:120], False


def _reason(exc: Exception) -> str:
    return _classify(exc)[0]


def owner_meeting_id(tenant_id: str, idempotency_key: str) -> str:
    """The id the consultation owner derives for a keyed meeting (services/consultation/meetings.py)."""
    return "mtg-" + hashlib.sha256(f"{tenant_id}\0{idempotency_key}".encode("utf-8")).hexdigest()[:16]


class AttributionPort:
    """Attribution owner reads and the weekly run request, over a (method, path, body) transport."""

    def __init__(self, transport: Callable[[str, str, "dict | None"], "tuple[int, Any]"]):
        self._transport = transport

    def request_weekly_run(self, window_end: str) -> dict[str, Any]:
        status, body = self._transport("POST", "/api/attribution/runs", {"kind": "weekly", "window_end": window_end})
        if status not in (200, 201, 202) or not isinstance(body, Mapping):
            raise RuntimeError(f"attribution_run_refused:{status}")
        return dict(body)

    def new_records(self, since: str, limit: int = 50) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor = None
        for _ in range(5):
            path = f"/api/attribution/records?since={since}&limit={limit}" + (f"&cursor={cursor}" if cursor else "")
            status, body = self._transport("GET", path, None)
            if status != 200 or not isinstance(body, Mapping):
                raise RuntimeError(f"attribution_records_unavailable:{status}")
            items.extend(body.get("items") or [])
            cursor = body.get("next_cursor")
            if not cursor:
                break
        return items


class HttpAttributionPort(AttributionPort):
    """HTTP AttributionPort to ``/api/attribution/runs`` and ``/api/attribution/records``
    authenticated with an env service token or a short-lived runtime service JWT.
    """

    URL_ENVS = (
        "PANTHEON_ATTRIBUTION_API_URL",
        "PANTHEON_EVALUATION_API_URL",
        "PANTHEON_EVALUATION_SERVICE_URL",
        "EVALUATION_URL",
    )
    TOKEN_ENVS = (
        "PANTHEON_ATTRIBUTION_SERVICE_TOKEN",
        "PANTHEON_ATTRIBUTION_SERVICE_JWT",
        "EVALUATION_SERVICE_TOKEN",
        "PANTHEON_EVALUATION_SERVICE_TOKEN",
        "EVALUATION_API_TOKEN",
    )
    SECRET_ENVS = (
        "PANTHEON_RUNTIME_JWT_SECRET",
        "PANTHEON_BFF_JWT_SECRET",
        "PERSONA_JWT_SECRET",
    )

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        jwt_secret: str | None = None,
        tenant: str = "default",
        env: Mapping[str, str] | None = None,
        timeout: float = 20.0,
    ) -> None:
        source_env = os.environ if env is None else env
        resolved_base = (
            base_url
            if base_url is not None
            else next((source_env.get(k, "").strip() for k in self.URL_ENVS if source_env.get(k, "").strip()), "")
        )
        resolved_token = (
            token
            if token is not None
            else next((source_env.get(k, "").strip() for k in self.TOKEN_ENVS if source_env.get(k, "").strip()), "")
        )
        resolved_secret = (
            jwt_secret
            if jwt_secret is not None
            else next((source_env.get(k, "").strip() for k in self.SECRET_ENVS if source_env.get(k, "").strip()), "")
        )
        self.base_url = resolved_base.rstrip("/")
        self._token = resolved_token.removeprefix("Bearer ").removeprefix("bearer ").strip()
        self._jwt_secret = resolved_secret
        self.tenant = str(tenant or "default").strip() or "default"
        self.timeout = float(timeout)
        self._env = source_env
        super().__init__(self._http_call)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and (self._token or self._jwt_secret))

    def _bearer(self) -> str:
        if self._token:
            return self._token
        if not self._jwt_secret:
            return ""
        import time as _time
        from services.runtime_auth_inbound import encode_jwt_hs256

        now = int(_time.time())
        claims: dict[str, Any] = {
            "sub": "agora-interaction-worker",
            "roles": ["system", "persona", "attribution_runner"],
            "tenant_id": self.tenant,
            "iat": now,
            "exp": now + 120,
        }
        for claim, names in (
            ("iss", ("PANTHEON_RUNTIME_JWT_ISSUER", "PANTHEON_BFF_JWT_ISSUER", "PERSONA_JWT_ISSUER")),
            ("aud", ("PANTHEON_RUNTIME_JWT_AUDIENCE", "PANTHEON_BFF_JWT_AUDIENCE", "PERSONA_JWT_AUDIENCE")),
        ):
            val = next((self._env.get(n, "").strip() for n in names if self._env.get(n, "").strip()), "")
            if val:
                claims[claim] = val
        return encode_jwt_hs256(claims, secret=self._jwt_secret)

    def _http_call(self, method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        if not self.configured:
            raise RuntimeError("attribution_owner_unconfigured")
        from services.persona.persona_cycle_controller import http_transport

        transport = http_transport(self.base_url, self._bearer(), self.tenant, timeout=self.timeout)
        return transport(method, path, body)


def attribution_port_from_env(env: Mapping[str, str] | None = None, tenant: str = "default") -> HttpAttributionPort | None:
    port = HttpAttributionPort(env=os.environ if env is None else env, tenant=tenant)
    return port if port.configured else None


def default_opener(persona: Mapping[str, Any], env: Mapping[str, str] | None = None) -> Callable[..., dict[str, Any]]:
    """open_persona_meeting bound to this persona's tenant and service identity, with the write budget."""
    timeout = meeting_open_timeout_seconds(env)

    def open_(**kwargs: Any) -> dict[str, Any]:
        from services.consultation.client import ConsultationServiceClient
        client = ConsultationServiceClient(tenant_id=persona["tenant_id"], timeout_seconds=timeout,
                                           service_actor=f"persona:{persona['persona_id']}")
        return client.open_persona_meeting(tenant_id=persona["tenant_id"], **kwargs)
    return open_


def default_readback(persona: Mapping[str, Any]) -> Callable[..., "dict | None"]:
    """One owner list read (tenant, type, persona; no status filter so failed meetings are included)
    matched to the idempotency key by the meeting id the owner derives from it. Default read timeout."""
    def read(*, meeting_type: str, idempotency_key: str) -> dict | None:
        from services.consultation.client import ConsultationServiceClient
        tenant = str(persona["tenant_id"])
        client = ConsultationServiceClient(tenant_id=tenant, service_actor=f"persona:{persona['persona_id']}")
        listing = client.list_meetings(meeting_type=meeting_type, persona_id=str(persona["persona_id"]),
                                       limit=READBACK_LIMIT, tenant_id=tenant)
        wanted = owner_meeting_id(tenant, idempotency_key)
        for item in (listing or {}).get("items") or []:
            if isinstance(item, Mapping) and (item.get("meeting_id") == wanted
                                              or item.get("idempotency_key") == idempotency_key):
                return dict(item)
        return None
    return read


# A meeting whose consultation work dead-lettered past its recovery budget was never held; its
# idempotency key is released for a bounded number of replacements (``<key>:retry-<n>``).
MAX_MEETING_REPLACEMENTS = 2


def default_meeting_reader(persona: Mapping[str, Any]) -> Callable[[str], "dict | None"]:
    """meeting_id -> execution state, from one tenant-scoped read of the dead-lettered work items."""
    cache: dict[str, dict] = {}

    def read(meeting_id: str):
        if not cache:
            from services.consultation.client import ConsultationServiceClient
            from services.consultation.workflow_state import recovery_exhausted
            client = ConsultationServiceClient(tenant_id=persona["tenant_id"], service_actor=f"persona:{persona['persona_id']}")
            listing = client._request_json("GET", "/api/consult/workflows?status=dead_letter", tenant_id=persona["tenant_id"])
            for row in (listing or {}).get("items") or []:
                cache[str(row.get("request_id"))] = {"status": row.get("status"), "recovery_exhausted": recovery_exhausted(row)}
            cache.setdefault("", {})
        return {"meeting_id": meeting_id, "execution_state": cache.get(meeting_id)}
    return read


class MeetingTriggers:
    def __init__(self, *, config: MeetingTriggerConfig | None = None,
                 opener: Callable[..., dict[str, Any]] | None = None,
                 reader: Callable[[str], "dict | None"] | None = None,
                 readback: Callable[..., "dict | None"] | None = None,
                 attribution: AttributionPort | None = None,
                 now: Callable[[], datetime] | None = None):
        self.config = config or MeetingTriggerConfig()
        self._opener = opener
        self._reader = reader
        self._readback = readback
        self.attribution = attribution
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._day_counts: dict[str, int] = {}
        self._convened_keys: set[tuple[str, str]] = set()
        self._covered_mt2_targets: dict[
            tuple[str, str, str],
            tuple[frozenset[str], frozenset[str], str, str | None, str],
        ] = {}
        self._weekly_runs_requested: dict[tuple[str, str], dict[str, Any]] = {}

    # ------------------------------------------------------------- helpers
    def _opened_this_week(self, snapshots: Mapping[str, Mapping[str, Any]], persona: Mapping[str, Any], week: str) -> int:
        n = 0
        for p in snapshots.values():
            if p.get("tenant_id") != persona["tenant_id"] or persona["persona_id"] not in p.get("persona_ids", []):
                continue
            meetings = (p.get("persona_cycle") or {}).get("meetings") or {}
            n += sum(1 for c in meetings.get("convened", []) if c.get("iso_week") == week)
        return n

    def _week_meeting_ids(self, snapshots: Mapping[str, Mapping[str, Any]], persona: Mapping[str, Any], week: str) -> set[str]:
        ids: set[str] = set()
        for p in snapshots.values():
            if p.get("tenant_id") != persona["tenant_id"] or persona["persona_id"] not in p.get("persona_ids", []):
                continue
            meetings = (p.get("persona_cycle") or {}).get("meetings") or {}
            for c in meetings.get("convened", []):
                if c.get("iso_week") == week and c.get("meeting_id"):
                    ids.add(str(c["meeting_id"]))
        return ids

    def _convened_entries(self, snapshots: Mapping[str, Mapping[str, Any]], persona: Mapping[str, Any], key: str) -> list[dict]:
        out: list[dict] = []
        for p in snapshots.values():
            if p.get("tenant_id") != persona["tenant_id"]:
                continue
            meetings = (p.get("persona_cycle") or {}).get("meetings") or {}
            out.extend(c for c in meetings.get("convened", []) if c.get("idempotency_key") == key)
        return out

    def _not_held(self, persona: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]) -> list[str]:
        """Meeting ids whose consultation work dead-lettered with its recovery budget spent.

        Anything else (unreadable, running, other dead-letter reasons) still counts as convened.
        """
        reader = self._reader or getattr(self, "_run_reader", None)
        if reader is None:  # one dead-letter listing per run, never stale across cycles
            try:
                reader = self._run_reader = default_meeting_reader(persona)
            except Exception:
                return []
        ids = [str(e["meeting_id"]) for e in entries if e.get("meeting_id")]
        if not ids:
            return []
        failed = []
        for meeting_id in dict.fromkeys(ids):
            try:
                state = (reader(meeting_id) or {}).get("execution_state") or {}
            except Exception:
                return []
            if state.get("status") == "dead_letter" and state.get("recovery_exhausted") is True:
                failed.append(meeting_id)
        return failed if len(failed) == len(set(ids)) else []

    def _already(self, snapshots: Mapping[str, Mapping[str, Any]], persona: Mapping[str, Any], key: str) -> bool:
        if (str(persona.get("tenant_id") or ""), key) in self._convened_keys:
            return True
        return bool(self._convened_entries(snapshots, persona, key))

    def _resolve_key(self, ctx: dict[str, Any], key: str) -> tuple[str | None, list[str], bool]:
        """The idempotency key to open under, or None when the meeting counts as held or exhausted.

        Returns ``(key, earlier_not_held_meeting_ids, already_held)``.
        """
        persona, snapshots = ctx["persona"], ctx["snapshots"]
        not_held: list[str] = []
        for attempt in range(MAX_MEETING_REPLACEMENTS + 1):
            candidate = key if attempt == 0 else f"{key}:retry-{attempt}"
            if (str(persona.get("tenant_id") or ""), candidate) in self._convened_keys:
                return None, not_held, True
            entries = self._convened_entries(snapshots, persona, candidate)
            for old in (ctx.get("key_aliases") or {}).get(key, ()):
                entries += self._convened_entries(snapshots, persona, old if attempt == 0 else f"{old}:retry-{attempt}")
            if not entries:
                return candidate, not_held, False
            failed = self._not_held(persona, entries)
            if not failed:
                return None, not_held, True
            not_held.extend(failed)
        return None, not_held, False

    def _convene(self, ctx: dict[str, Any], meeting_type: str, trigger: str, topic: str, key: str, **body: Any) -> dict | None:
        """Open one meeting inside the budgets; a refusal is recorded with its reason, never raised."""
        persona, record, cfg = ctx["persona"], ctx["record"], self.config
        label = {"meeting_type": meeting_type, "trigger": trigger, "idempotency_key": key}
        resolved, not_held, already_held = self._resolve_key(ctx, key)
        released = ctx.setdefault("released_meetings", set())
        week_ids = ctx.get("week_meeting_ids")
        # a meeting that never ran does not spend this week's budget
        released.update(mid for mid in not_held if week_ids is None or mid in week_ids)
        for meeting_id in not_held:
            record.setdefault("not_held", []).append(
                {**label, "meeting_id": meeting_id, "reason": "execution_failed_recovery_exhausted"})
        if resolved is None:
            record["not_fired"].append({**label, "reason": "already_convened" if already_held else "replacement_budget_spent"})
            return None
        key = label["idempotency_key"] = resolved
        today = ctx["today"].isoformat()
        for name, used, cap in (
                ("cycle_meeting_budget_spent", len(record["convened"]), cfg.max_meetings_per_cycle),
                ("weekly_meeting_budget_spent", ctx["week_used"] - len(released) + len(record["convened"]),
                 cfg.max_meetings_per_persona_per_week),
                ("daily_meeting_budget_spent", self._day_counts.get(today, 0), cfg.max_meetings_per_day)):
            if used >= cap:
                record["refused"].append({**label, "reason": name})
                return None
        try:
            opener = self._opener or default_opener(persona)
            result = opener(meeting_type=meeting_type, topic=topic, convened_by={"kind": "persona", "id": persona["persona_id"]},
                            idempotency_key=key, iso_week=ctx["week"], **body)
        except Exception as exc:
            reason, unknown = _classify(exc)
            if not unknown:
                record["refused"].append({**label, "reason": reason})
                return None
            result = self._read_back(persona, meeting_type, key)
            if result is None:
                # the owner may still hold it: the next cycle reuses this key and the owner's
                # idempotency returns the original meeting instead of a duplicate
                record["refused"].append({**label, "reason": OUTCOME_UNKNOWN_REASON, "owner_error": reason})
                return None
        self._day_counts[today] = self._day_counts.get(today, 0) + 1
        self._convened_keys.add((str(persona.get("tenant_id") or ""), key))
        entry = {**label, "meeting_id": result.get("meeting_id"), "status": result.get("status"), "iso_week": ctx["week"]}
        if result.get("outcome_recovered_by_readback"):
            entry["outcome_recovered_by_readback"] = True
        record["convened"].append(entry)
        return entry

    def _read_back(self, persona: Mapping[str, Any], meeting_type: str, key: str) -> dict | None:
        """At most one owner list read after a sent open lost its answer; None when not found or unreadable."""
        try:
            reader = self._readback or default_readback(persona)
            found = reader(meeting_type=meeting_type, idempotency_key=key)
        except Exception as exc:
            log.warning("meeting readback unavailable: %s", _reason(exc))
            return None
        if not isinstance(found, Mapping) or not found.get("meeting_id"):
            return None
        return {"meeting_id": found["meeting_id"], "status": found.get("status"), "outcome_recovered_by_readback": True}

    # --------------------------------------------------------------- entry
    def run(self, persona: Mapping[str, Any], observe: Mapping[str, Any], packet: dict[str, Any],
            snapshots: Mapping[str, Mapping[str, Any]], enrolled: Sequence[str]) -> dict[str, Any]:
        """Never raises. Returns the record stored at ``persona_cycle.meetings``."""
        self._run_reader = None
        record: dict[str, Any] = {"convened": [], "refused": [], "not_fired": [], "requests": [],
                                  "weekly_outlier_run": None}
        try:
            if not self.config.enabled:
                record["not_fired"].append({"reason": "meeting_triggers_disabled"})
                return record
            today = self.now().astimezone(timezone.utc).date()
            week = iso_week(today)
            ctx = {"persona": persona, "record": record, "snapshots": snapshots, "today": today, "week": week,
                   "week_used": self._opened_this_week(snapshots, persona, week),
                   "week_meeting_ids": self._week_meeting_ids(snapshots, persona, week),
                   "packet": packet}
            cycle = packet.get("persona_cycle") or {}
            pid = persona["persona_id"]
            # consult_request proposals first: the persona's own ask outranks the schedule inside the budget
            self._requests(ctx, cycle, observe)
            self._mt1(ctx, observe, pid)
            self._mt2(ctx, observe, cycle, persona)
            first = sorted(enrolled)[0] if enrolled else None
            self._mt3(ctx, pid, first, enrolled)
            self._mt4(ctx, pid, first, enrolled)
            self._mt5(ctx, observe, pid, enrolled)
        except Exception as exc:  # the cycle runs without meetings rather than failing
            record["error"] = "meeting_triggers_unavailable:" + type(exc).__name__
        return record

    # ------------------------------------------------------------- triggers
    def _mt1(self, ctx, observe, pid):
        day = ctx["today"]
        if day.weekday() != evolution_weekday(ctx["persona"]):
            ctx["record"]["not_fired"].append({"meeting_type": "MT-1", "reason": "not_weekly_evolution_day"})
            return
        refs = list((observe.get("cycle_subject") or {}).get("member_refs") or [])
        self._convene(ctx, "MT-1", "weekly_evolution_day", f"Pool evolution review for {pid} ({ctx['week']})",
                      _key("MT-1", ctx["persona"]["tenant_id"], pid, ctx["week"]), subject_ref=f"persona:{pid}",
                      evidence_refs=refs[:20])

    def _mt2(self, ctx, observe, cycle, persona):
        cfg, pid = self.config, persona["persona_id"]
        pending = observe.get("pending_lesson_candidates")
        patches = ((persona.get("metadata") or {}).get("persona_harness") or {}).get("patches") or {}
        open_patches = sorted(k for k, v in patches.items() if (v or {}).get("status") in _OPEN_PATCH)
        window = observe.get("counterfactual_window")
        window_id = None
        if isinstance(window, Mapping) and type(window.get("trading_days")) is int \
                and window["trading_days"] >= cfg.counterfactual_window_days and window.get("window_id"):
            window_id = str(window["window_id"])
        (
            retained_req_patches,
            retained_req_windows,
            retained_sched_patches,
            retained_sched_windows,
        ) = self._retained_covered_mt2_targets(ctx, persona, open_patches, window_id)
        request_covered_patches = set(ctx.get("request_covered_patches") or ()) | retained_req_patches
        request_covered_windows = set(ctx.get("request_covered_windows") or ()) | retained_req_windows
        covered_patches = request_covered_patches | retained_sched_patches
        remaining_patches = [p for p in open_patches if p not in covered_patches]
        covered_windows = request_covered_windows | retained_sched_windows
        remaining_window = window_id if window_id and window_id not in covered_windows else None
        reasons: list[str] = []
        if remaining_patches:
            reasons.append("harness_patch:" + ",".join(remaining_patches[:3]))
        if remaining_window:
            reasons.append("counterfactual_window:" + remaining_window)
        if not reasons:
            if (open_patches and not remaining_patches) or (window_id and not remaining_window):
                all_by_request = (
                    all(p in request_covered_patches for p in open_patches)
                    and (window_id is None or window_id in request_covered_windows)
                )
                reason = "covered_by_consult_request" if all_by_request else "already_convened"
                ctx["record"]["not_fired"].append({"meeting_type": "MT-2", "reason": reason})
            elif type(pending) is int and pending > 0:
                # Pending lesson candidates (including >=3) are Observe/CaseFile inputs to the
                # ordinary Persona prompt, never an automatic first-week or count-only MT-2 trigger.
                ctx["record"]["not_fired"].append({"meeting_type": "MT-2", "reason": "lesson_backlog_for_persona_prompt",
                                                   "pending_lesson_candidates": pending})
            elif type(pending) is int:
                ctx["record"]["not_fired"].append({"meeting_type": "MT-2", "reason": "no_optimisation_condition",
                                                   "pending_lesson_candidates": pending})
            else:  # name the missing input instead of carrying null
                ctx["record"]["not_fired"].append({"meeting_type": "MT-2", "reason": "pending_lesson_count_unavailable"})
            return
        # One meeting per distinct independent optimisation condition (patch and/or counterfactual window),
        # never duplicated by changing lesson counts or a week rollover on unchanged lessons.
        refs: list[Any] = [f"harness-patch:{p}" for p in remaining_patches[:5]]
        key = _key("MT-2", persona["tenant_id"], pid, sorted(reasons), remaining_window or ctx["week"])
        aliases = self._prior_mt2_key_aliases(ctx, persona, remaining_patches, remaining_window, key)
        if aliases:
            ctx.setdefault("key_aliases", {})[key] = aliases
        entry = self._convene(ctx, "MT-2", ";".join(reasons), f"Optimisation review for {pid}: {'; '.join(reasons)}",
                              key, subject_ref=f"persona:{pid}", evidence_refs=refs)
        if entry:
            covered_p = set(remaining_patches[:5])
            covered_w = {remaining_window} if remaining_window else set()
            if len(remaining_patches) > 3:
                entry["covered_targets"] = _format_covered_mt2_targets(covered_p, covered_w)
            self._covered_mt2_targets[(str(persona.get("tenant_id") or ""), pid, entry["idempotency_key"])] = (
                frozenset(covered_p),
                frozenset(covered_w),
                ctx["week"],
                str(entry["meeting_id"]) if entry.get("meeting_id") else None,
                "scheduled",
            )

    def _retained_covered_mt2_targets(
        self,
        ctx: Mapping[str, Any],
        persona: Mapping[str, Any],
        open_patches: Sequence[str],
        window_id: str | None,
    ) -> tuple[set[str], set[str], set[str], set[str]]:
        """Reconstruct MT-2 patch/window targets already covered by a held MT-2 meeting
        (persona_consult_request or scheduled/historical mixed MT-2) across cycles, restarts,
        and retries (same ISO week for patches; exact window_id across weeks).

        Returns ``(request_patches, request_windows, scheduled_patches, scheduled_windows)``.
        """
        if not open_patches and not window_id:
            return set(), set(), set(), set()
        open_set = set(open_patches)
        tenant_id = str(persona.get("tenant_id") or "")
        pid = str(persona.get("persona_id") or "")
        week = str(ctx.get("week") or "")
        req_patches: set[str] = set()
        req_windows: set[str] = set()
        sched_patches: set[str] = set()
        sched_windows: set[str] = set()

        for p in (ctx.get("snapshots") or {}).values():
            if not isinstance(p, Mapping):
                continue
            if p.get("tenant_id") != tenant_id or pid not in (p.get("persona_ids") or []):
                continue
            p_cycle = p.get("persona_cycle") or {}
            p_meetings = p_cycle.get("meetings") or {}
            proposals = (p_cycle.get("output") or {}).get("proposals") or []
            req_by_mid: dict[str, tuple[Mapping[str, Any] | None, Any]] = {}
            for req in p_meetings.get("requests") or ():
                if not isinstance(req, Mapping) or req.get("status") != "meeting_opened" or not req.get("meeting_id"):
                    continue
                idx = req.get("proposal_index")
                prop = proposals[idx] if type(idx) is int and 0 <= idx < len(proposals) and isinstance(proposals[idx], Mapping) else None
                bound = req.get("bound_series") if isinstance(req.get("bound_series"), Mapping) else {}
                req_by_mid[str(req["meeting_id"])] = (prop, bound.get("subject_ref"))
            for entry in p_meetings.get("convened") or ():
                if not isinstance(entry, Mapping) or entry.get("meeting_type") != "MT-2":
                    continue
                is_request = entry.get("trigger") == "persona_consult_request"
                if is_request:
                    mid = str(entry.get("meeting_id") or "")
                    linked_prop, bound_sref = req_by_mid.get(mid, (None, None))
                    linked_refs = (
                        _permitted_refs(linked_prop, p_cycle, tenant_id=tenant_id)
                        if isinstance(linked_prop, Mapping) else ()
                    )
                    c_patches, c_windows = _extract_mt2_covered_targets(
                        proposal=linked_prop,
                        subject_ref=entry.get("subject_ref") or bound_sref,
                        refs=[*(entry.get("evidence_refs") or ()), *linked_refs],
                        covered_targets=entry.get("covered_targets") or (),
                    )
                else:
                    c_patches, c_windows = _extract_scheduled_mt2_targets(entry)
                matched_patches = (c_patches & open_set) if entry.get("iso_week") == week else set()
                matched_windows = ({window_id} if window_id and window_id in c_windows else set())
                if not matched_patches and not matched_windows:
                    continue
                if self._not_held(persona, [entry]):
                    continue
                if is_request:
                    req_patches.update(matched_patches)
                    req_windows.update(matched_windows)
                else:
                    sched_patches.update(matched_patches)
                    sched_windows.update(matched_windows)

        for (t_id, p_id, _), (c_patches, c_windows, entry_week, mid, source) in self._covered_mt2_targets.items():
            if t_id != tenant_id or p_id != pid:
                continue
            matched_patches = (set(c_patches) & open_set) if entry_week == week else set()
            matched_windows = ({window_id} if window_id and window_id in c_windows else set())
            if not matched_patches and not matched_windows:
                continue
            if mid and self._not_held(persona, [{"meeting_id": mid}]):
                continue
            if source == "consult_request":
                req_patches.update(matched_patches)
                req_windows.update(matched_windows)
            else:
                sched_patches.update(matched_patches)
                sched_windows.update(matched_windows)

        return req_patches, req_windows, sched_patches, sched_windows

    def _prior_mt2_key_aliases(
        self,
        ctx: Mapping[str, Any],
        persona: Mapping[str, Any],
        remaining_patches: Sequence[str],
        remaining_window: str | None,
        current_key: str,
    ) -> list[str]:
        """Compatibility aliases for prior scheduled or historical mixed MT-2 openings that covered all
        remaining patch/window targets (including failed-open redrive and weekly budget release).
        Never matches lessons-only records."""
        wanted_patches = set(remaining_patches)
        keys: list[str] = []
        for p in (ctx.get("snapshots") or {}).values():
            if not isinstance(p, Mapping):
                continue
            if p.get("tenant_id") != persona["tenant_id"] or persona["persona_id"] not in (p.get("persona_ids") or []):
                continue
            cycle = p.get("persona_cycle") or {}
            for entry in (cycle.get("meetings") or {}).get("convened", []):
                if not isinstance(entry, Mapping):
                    continue
                if entry.get("meeting_type") != "MT-2" or not entry.get("idempotency_key"):
                    continue
                if entry.get("trigger") == "persona_consult_request":
                    continue
                c_patches, c_windows = _extract_scheduled_mt2_targets(entry)
                if not c_patches and not c_windows:
                    continue
                if wanted_patches and (entry.get("iso_week") != ctx["week"] or not (wanted_patches <= c_patches)):
                    continue
                if remaining_window is not None and remaining_window not in c_windows:
                    continue
                base_key = str(entry["idempotency_key"]).split(":retry-")[0]
                if base_key and base_key != current_key:
                    keys.append(base_key)
        return list(dict.fromkeys(keys))

    def _mt3(self, ctx, pid, first, enrolled=()):
        week = ctx["week"]
        tenant = ctx["persona"]["tenant_id"]
        if first is None:
            # AGORA-SERVANT-REVISIONS-AND-REPORT-20261127 (SD §13 residual 3): when no persona cycle is enrolled
            # or active, MT-3 meeting ideation does not fire, but the weekly attribution run request still happens
            # so weekly trader reports have settled arms.
            ctx["record"]["not_fired"].append({"meeting_type": "MT-3", "reason": "no_enrolled_persona"})
            ctx["record"]["weekly_outlier_run"] = self.ensure_weekly_attribution_run(
                tenant_id=tenant, snapshots=ctx["snapshots"], today=ctx["today"]
            )
            return
        if pid != first:
            ctx["record"]["not_fired"].append({"meeting_type": "MT-3", "reason": "not_first_enrolled_persona"})
            return
        self._convene(ctx, "MT-3", "weekly_first_enrolled_persona", f"Strategy ideation ({week})",
                      _key("MT-3", tenant, week), subject_ref=f"iso-week:{week}",
                      participants=enrolled_roster(pid, enrolled, trading_cap=4, extras=(RED_TEAM_ENTRY,)))
        ctx["record"]["weekly_outlier_run"] = self.ensure_weekly_attribution_run(
            tenant_id=tenant, snapshots=ctx["snapshots"], today=ctx["today"]
        )

    def ensure_weekly_attribution_run(
        self,
        *,
        tenant_id: str,
        snapshots: Mapping[str, Mapping[str, Any]] | None = None,
        today: date | None = None,
    ) -> dict[str, Any] | None:
        """Request the weekly attribution run idempotently per (tenant, ISO week), even when no persona cycle runs.

        Addresses SD-AGORA-SERVANT-CORE-CAPABILITIES-20261127 §13 residual 3 (AC3 of T11):
        weekly trader reports depend on the weekly attribution request occurring even if no
        persona cycle ticks in that ISO week.
        """
        if not self.config.enabled or not self.config.request_weekly_outlier_run:
            return None
        day = today or self.now().astimezone(timezone.utc).date()
        week = iso_week(day)
        clean_tenant = str(tenant_id or "").strip()
        cache_key = (clean_tenant, week)
        if cache_key in self._weekly_runs_requested or self._weekly_run_done_for_tenant(
            clean_tenant, week, snapshots or {}
        ):
            cached = self._weekly_runs_requested.get(cache_key) or {}
            return {
                "status": "already_requested",
                "iso_week": week,
                **({"run_id": cached["run_id"]} if cached.get("run_id") else {}),
            }
        if self.attribution is None or not getattr(self.attribution, "configured", True):
            return {"status": "not_requested", "iso_week": week, "reason": "attribution_owner_unconfigured"}
        window_end = (day - timedelta(days=day.weekday() + 1)).isoformat()  # last Sunday
        try:
            result = self.attribution.request_weekly_run(window_end)
            outcome = {
                "status": "requested",
                "iso_week": week,
                "window_end": window_end,
                "run_id": result.get("run_id"),
                "run_status": result.get("status"),
            }
            self._weekly_runs_requested[cache_key] = outcome
            return dict(outcome)
        except Exception as exc:
            return {
                "status": "not_requested",
                "iso_week": week,
                "reason": str(exc)[:120] or type(exc).__name__,
            }

    def run_without_persona_cycle(
        self,
        *,
        tenant_id: str,
        snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Ensure the weekly attribution run happens when no persona daily cycle has run."""
        record: dict[str, Any] = {
            "convened": [],
            "refused": [],
            "not_fired": [{"meeting_type": "MT-3", "reason": "no_persona_cycle_ran"}],
            "requests": [],
            "weekly_outlier_run": None,
        }
        try:
            if not self.config.enabled:
                record["not_fired"] = [{"reason": "meeting_triggers_disabled"}]
                return record
            today = self.now().astimezone(timezone.utc).date()
            record["weekly_outlier_run"] = self.ensure_weekly_attribution_run(
                tenant_id=tenant_id,
                snapshots=snapshots,
                today=today,
            )
        except Exception as exc:
            record["error"] = "meeting_triggers_unavailable:" + type(exc).__name__
        return record

    @staticmethod
    def _weekly_run_done_for_tenant(
        tenant_id: str, week: str, snapshots: Mapping[str, Mapping[str, Any]]
    ) -> bool:
        for p in snapshots.values():
            if p.get("tenant_id") != tenant_id:
                continue
            run = ((p.get("persona_cycle") or {}).get("meetings") or {}).get("weekly_outlier_run") or {}
            if run.get("status") == "requested" and run.get("iso_week") == week:
                return True
        return False

    @staticmethod
    def _weekly_run_done(ctx) -> bool:
        return MeetingTriggers._weekly_run_done_for_tenant(
            str(ctx["persona"].get("tenant_id") or ""), ctx["week"], ctx["snapshots"]
        )

    def _mt4(self, ctx, pid, first, enrolled):
        record = ctx["record"]
        if self.attribution is None:
            record["not_fired"].append({"meeting_type": "MT-4", "reason": "attribution_owner_unconfigured"})
            return
        since = (ctx["today"] - timedelta(days=self.config.attribution_lookback_days)).isoformat()
        try:
            records = self.attribution.new_records(since)
        except Exception as exc:
            record["not_fired"].append({"meeting_type": "MT-4", "reason": str(exc)[:120] or type(exc).__name__})
            return
        opened = 0
        for rec in sorted(records, key=lambda r: str(r.get("record_id"))):
            rid = rec.get("record_id")
            if not rid or rec.get("meeting_id"):
                continue
            subject_is_persona = rec.get("subject_kind") in {"persona", "pool_member"}
            owner = rec.get("subject_id") if subject_is_persona and rec.get("subject_id") in set(enrolled) else first
            if owner != pid:
                continue  # the persona closest to the finding (or the first enrolled for a trader) convenes
            if opened >= self.config.mt4_max_records_per_cycle:
                record["not_fired"].append({"meeting_type": "MT-4", "record_id": rid, "reason": "per_cycle_record_cap"})
                continue
            opened += 1
            self._convene(ctx, "MT-4", "attribution_record:" + str(rec.get("direction") or ""),
                          f"Performance attribution review {rid}: {rec.get('subject_kind')} {rec.get('subject_id')}",
                          _key("MT-4", ctx["persona"]["tenant_id"], rid), subject_ref=f"{rec.get('subject_kind')}:{rec.get('subject_id')}",
                          attribution_record_id=rid, evidence_refs=[f"attribution-record:{rid}"])
        if not opened:
            record["not_fired"].append({"meeting_type": "MT-4", "reason": "no_new_attribution_record"})

    @staticmethod
    def _mt5_count(snapshots: Mapping[str, Mapping[str, Any]], tenant: str) -> int:
        count = 0
        for p in snapshots.values():
            if p.get("tenant_id") != tenant:
                continue
            meetings = (p.get("persona_cycle") or {}).get("meetings") or {}
            count += sum(1 for c in meetings.get("convened", []) if c.get("meeting_type") == "MT-5")
        return count

    def _mt5(self, ctx, observe, pid, enrolled):
        record = ctx["record"]
        persona = ctx["persona"]
        tenant = persona["tenant_id"]
        regime = observe.get("regime") or (ctx["packet"].get("persona_cycle") or {}).get("regime")
        governed_records, saw_proposed = _extract_governed_records(regime)
        enrolled_regimes = observe.get("enrolled_regimes")
        if isinstance(enrolled_regimes, Mapping):
            for _, er in enrolled_regimes.items():
                er_gov, er_prop = _extract_governed_records(er)
                saw_proposed = saw_proposed or er_prop
                for sid, r in er_gov.items():
                    governed_records.setdefault(sid, r)
        if not governed_records:
            reason = "proposed_regime_record_only" if saw_proposed else "no_governed_regime_record"
            record["not_fired"].append({"meeting_type": "MT-5", "reason": reason})
            return

        cur_session = str((regime or {}).get("session") or "")
        # Merge governed active records from same-session packets of other enrolled personas in this tenant.
        for p in ctx["snapshots"].values():
            if p.get("tenant_id") != tenant:
                continue
            p_reg = (p.get("persona_cycle") or {}).get("regime") or ((p.get("persona_cycle") or {}).get("observe_bundle") or {}).get("regime")
            if isinstance(p_reg, Mapping) and cur_session and str(p_reg.get("session") or "") == cur_session:
                p_gov, _ = _extract_governed_records(p_reg)
                for sid, r in p_gov.items():
                    governed_records.setdefault(sid, r)

        market_state = _resolve_market_state(regime, governed_records, cur_session or ctx["today"].isoformat())
        prior_entries = _collect_prior_governed_regimes(ctx["snapshots"], tenant, cur_session, regime)

        transitions: list[dict[str, Any]] = []
        # 1. Macro axis transition on governed RegimeState
        cur_macro = _extract_macro_state(regime, governed_records, market_state)
        prev_macro, prev_macro_session = "", ""
        for pr_session, pr, pr_records in reversed(prior_entries):
            cand = _extract_macro_state(pr, pr_records, pr.get("market_state") if isinstance(pr.get("market_state"), Mapping) else None)
            if cand:
                prev_macro, prev_macro_session = cand, pr_session
                break
        if not prev_macro and isinstance((regime or {}).get("macro"), Mapping):
            m_obj = regime["macro"]
            if str(m_obj.get("previous_record_state") or "active").lower() == "active":
                explicit_prev = str(m_obj.get("previous_state") or m_obj.get("from_state") or "").strip()
                if explicit_prev and explicit_prev.lower() != "proposed":
                    prev_macro = explicit_prev
                    prev_macro_session = str(m_obj.get("from_session") or m_obj.get("previous_session") or "prior")
        if prev_macro and cur_macro and prev_macro != cur_macro:
            transitions.append({
                "axis": "macro",
                "scope": "macro",
                "from_state": prev_macro,
                "to_state": cur_macro,
                "from_session": prev_macro_session or "prior",
                "to_session": cur_session or ctx["today"].isoformat(),
            })

        # 2. Primary axis transition of any enrolled pool strategy
        for sid, rec in sorted(governed_records.items()):
            primary_axis, cur_state = _primary_axis_and_state(sid, rec, market_state)
            if not cur_state:
                continue
            prev_state, prev_session, prev_regime_id = "", "", None
            for pr_session, pr, pr_records in reversed(prior_entries):
                if sid in pr_records:
                    prev_rec = pr_records[sid]
                    _, cand_state = _primary_axis_and_state(
                        sid, prev_rec, pr.get("market_state") if isinstance(pr.get("market_state"), Mapping) else None
                    )
                    if cand_state:
                        prev_state, prev_session = cand_state, pr_session
                        prev_regime_id = prev_rec.get("regime_id")
                        break
            if not prev_state and not prior_entries:
                if str(rec.get("previous_record_state") or "active").lower() == "active":
                    explicit_prev = str(rec.get("previous_state") or rec.get("from_state") or "").strip()
                    if explicit_prev and explicit_prev.lower() != "proposed":
                        prev_state = explicit_prev
                        prev_session = str(rec.get("from_session") or rec.get("previous_session") or f"prior:{cur_session}")
                if not prev_state and cur_session:
                    snap = rec.get("feature_snapshot") if isinstance(rec.get("feature_snapshot"), Mapping) else {}
                    ax_map = snap.get("axes") if isinstance(snap.get("axes"), Mapping) else {}
                    ax_det = ax_map.get(primary_axis) if isinstance(ax_map.get(primary_axis), Mapping) else {}
                    if ax_det.get("sessions_in_state") == 1 and str(ax_det.get("last_switch_session") or "") == cur_session:
                        prev_state = str(ax_det.get("previous_state") or f"pre_switch:{cur_state}")
                        prev_session = f"switch:{cur_session}"
            if prev_state and cur_state and prev_state != cur_state:
                transitions.append({
                    "axis": primary_axis,
                    "scope": f"strategy:{sid}",
                    "strategy_id": sid,
                    "from_state": prev_state,
                    "to_state": cur_state,
                    "from_session": prev_session or "prior",
                    "to_session": cur_session or ctx["today"].isoformat(),
                    "from_regime_id": prev_regime_id,
                    "to_regime_id": rec.get("regime_id"),
                })

        if not transitions:
            record["not_fired"].append({"meeting_type": "MT-5", "reason": "no_regime_transition"})
            return

        sig = [(t["axis"], t["scope"], t["from_state"], t["to_state"], t["from_session"]) for t in transitions]
        key = _key("MT-5", tenant, sig)
        enrolled_sorted = sorted(dict.fromkeys([*(enrolled or ()), pid]))
        chair_id = enrolled_sorted[self._mt5_count(ctx["snapshots"], tenant) % len(enrolled_sorted)]
        peers = [p for p in enrolled_sorted if p != chair_id][:3]
        participants = [
            {"persona_id": chair_id, "role": "chair"},
            *[{"persona_id": p, "role": "trading_peer"} for p in peers],
            {"persona_id": "persona-risk-officer", "role": "risk_reviewer"},
        ]
        exposures = _collect_pool_exposures(persona, observe, ctx["snapshots"], enrolled_sorted)
        case_file, case_items = _build_mt5_case_file(
            governed_records=governed_records,
            market_state=market_state,
            exposures=exposures,
            transitions=transitions,
            session=cur_session or ctx["today"].isoformat(),
        )
        trigger_desc = "regime_transition:" + ";".join(f"{t['axis']}:{t['from_state']}->{t['to_state']}" for t in transitions)
        topic = (
            f"Regime interpretation ({cur_session or ctx['today'].isoformat()}): "
            + "; ".join(f"{t['scope']} ({t['axis']}) {t['from_state']}->{t['to_state']}" for t in transitions)
        )
        self._convene(
            ctx,
            "MT-5",
            trigger_desc,
            topic,
            key,
            subject_ref=f"regime:{cur_session or ctx['today'].isoformat()}",
            participants=participants,
            case_file=case_file,
            evidence_refs=[item["item_id"] for item in case_items],
            metadata={
                "regime_transitions": transitions,
                "regime_records": governed_records,
                "market_state": market_state,
                "pool_exposures": exposures,
                "chair_persona_id": chair_id,
            },
        )

    def _requests(self, ctx, cycle, observe=None):
        proposals = (cycle.get("output") or {}).get("proposals") or []
        decisions = cycle.get("decisions") or []
        tenant_id = str(ctx["persona"].get("tenant_id") or "")
        pid = ctx["persona"]["persona_id"]
        packet_id = ctx["packet"]["packet_id"]

        resolved_items: list[tuple[
            int,
            Mapping[str, Any],
            Mapping[str, Any],
            str,
            list[str],
            str,
            str | None,
            str | None,
            Any,
            str | None,
            _ConsultRequestDedupeSig | None,
        ]] = []
        sig_counts: dict[_ConsultRequestDedupeSig, int] = {}
        for index, proposal in enumerate(proposals):
            if proposal.get("kind") != "consult_request":
                continue
            params = proposal.get("parameters") or {}
            key = _key("request", tenant_id, packet_id, index)
            refs = _permitted_refs(proposal, cycle, tenant_id=tenant_id)
            action, mtype, subject_ref, detail = _resolve_request_target(
                params, refs, cycle, observe or {}, tenant_id
            )
            if action == "skip":
                continue  # a gate-panel consult request (e.g. harness patch) stays with its own loop
            if action == "open" and mtype is not None:
                question = params.get("question") if isinstance(params.get("question"), str) else ""
                topic = (" ".join(question.split()) or str(params.get("topic") or proposal.get("reason") or ""))[:500] \
                    or f"{mtype} requested by {pid}"
                norm_subject = subject_ref.strip() if isinstance(subject_ref, str) and subject_ref.strip() else None
                dedupe_sig: _ConsultRequestDedupeSig | None = _consult_request_dedupe_sig(
                    mtype, norm_subject, topic, detail, refs
                )
                sig_counts[dedupe_sig] = sig_counts.get(dedupe_sig, 0) + 1
            else:
                topic = None
                dedupe_sig = None
            resolved_items.append((index, proposal, params, key, refs, action, mtype, subject_ref, detail, topic, dedupe_sig))

        # When truly identical proposals (same meeting_type, subject_ref, question/topic, target
        # ticket identity, and permitted evidence refs) appear more than once in the same packet,
        # pin any already-held, replacement-exhausted, or existing redrive lineage index so
        # replaying the packet never opens a second meeting or bypasses replacement caps under a
        # different proposal-index idempotency key.
        held_sig_index: dict[_ConsultRequestDedupeSig, int] = {}
        redrive_sig_index: dict[_ConsultRequestDedupeSig, int] = {}
        for index, _, _, key, _, action, _, _, _, _, dedupe_sig in resolved_items:
            if action != "open" or dedupe_sig is None or sig_counts.get(dedupe_sig, 0) < 2:
                continue
            if dedupe_sig in held_sig_index:
                continue
            resolved_key, not_held, _ = self._resolve_key(ctx, key)
            if resolved_key is None:
                held_sig_index[dedupe_sig] = index
            elif not_held and dedupe_sig not in redrive_sig_index:
                redrive_sig_index[dedupe_sig] = index
        for dedupe_sig, index in redrive_sig_index.items():
            held_sig_index.setdefault(dedupe_sig, index)

        seen_in_cycle: set[_ConsultRequestDedupeSig] = set()
        for index, proposal, params, key, refs, action, mtype, subject_ref, detail, topic, dedupe_sig in resolved_items:
            if action == "refuse":
                reason = str(detail)
                ctx["record"]["refused"].append({
                    "meeting_type": mtype,
                    "trigger": "persona_consult_request",
                    "idempotency_key": key,
                    "reason": reason,
                })
                ctx["record"]["requests"].append({
                    "proposal_index": index,
                    "meeting_type": mtype,
                    "status": "meeting_refused",
                    "reason": reason,
                })
                if index < len(decisions):
                    decisions[index].update(status="meeting_refused", reason=reason)
                continue
            assert dedupe_sig is not None and topic is not None and mtype is not None
            if dedupe_sig in seen_in_cycle or (dedupe_sig in held_sig_index and held_sig_index[dedupe_sig] != index):
                ctx["record"]["refused"].append({
                    "meeting_type": mtype,
                    "trigger": "persona_consult_request",
                    "idempotency_key": key,
                    "reason": "duplicate_consult_request",
                })
                ctx["record"]["requests"].append({
                    "proposal_index": index,
                    "meeting_type": mtype,
                    "status": "meeting_refused",
                    "reason": "duplicate_consult_request",
                })
                if index < len(decisions):
                    decisions[index].update(status="meeting_refused", reason="duplicate_consult_request")
                continue
            before_refused = len(ctx["record"]["refused"])
            before_not_fired = len(ctx["record"]["not_fired"])
            entry = self._convene(ctx, mtype, "persona_consult_request", topic, key,
                                  subject_ref=subject_ref,
                                  participants=params.get("participants"),
                                  **({"evidence_refs": refs} if refs else {}),
                                  **_evidence_question_body(params),
                                  **_named_continuation_body(detail))
            if entry:
                seen_in_cycle.add(dedupe_sig)
                if mtype == "MT-2":
                    covered_patches, covered_windows = _record_covered_mt2_targets(ctx, proposal, subject_ref, refs)
                    if covered_patches or covered_windows:
                        entry["covered_targets"] = _format_covered_mt2_targets(covered_patches, covered_windows)
                        self._covered_mt2_targets[(tenant_id, pid, entry["idempotency_key"])] = (
                            frozenset(covered_patches),
                            frozenset(covered_windows),
                            ctx["week"],
                            str(entry["meeting_id"]) if entry.get("meeting_id") else None,
                            "consult_request",
                        )
                outcome: dict[str, Any] = {"status": "meeting_opened", "meeting_id": entry["meeting_id"]}
                if isinstance(detail, Mapping):
                    outcome["bound_series"] = {"meeting_type": mtype, "subject_ref": subject_ref}
            else:
                if len(ctx["record"]["refused"]) > before_refused:
                    fail_reason = ctx["record"]["refused"][-1]["reason"]
                elif len(ctx["record"]["not_fired"]) > before_not_fired:
                    fail_reason = ctx["record"]["not_fired"][-1]["reason"]
                else:
                    fail_reason = "already_convened"
                if fail_reason in {"already_convened", "replacement_budget_spent"}:
                    seen_in_cycle.add(dedupe_sig)
                if fail_reason == "already_convened" and mtype == "MT-2":
                    _record_covered_mt2_targets(ctx, proposal, subject_ref, refs)
                outcome = {
                    "status": "meeting_refused",
                    "reason": fail_reason,
                }
            ctx["record"]["requests"].append({"proposal_index": index, "meeting_type": mtype, **outcome})
            if index < len(decisions):
                decisions[index].update(status=outcome["status"], reason=outcome.get("reason") or "meeting_opened",
                                        **({"meeting_id": outcome["meeting_id"]} if entry else {}))


MAX_REQUEST_EVIDENCE_REFS = 8
_ISO_WEEK_RE = re.compile(r"\d{4}-W\d{2}")
_ConsultRequestDedupeSig = tuple[str, str | None, str, tuple[str, ...], tuple[str, ...]]


def _evidence_question_body(params: Mapping[str, Any]) -> dict[str, Any]:
    """The explicit shared question (never a generated title) as owner metadata; absent when none was asked."""
    q = params.get("question")
    q = " ".join(q.split())[:500] if isinstance(q, str) else ""
    return {"metadata": {"evidence_question": q}} if q else {}


def _named_continuation_body(detail: Any) -> dict[str, Any]:
    """Wire fields for an explicit named continuation: the cited original ticket and, when the
    owner-visible CaseFile carried it, the submitted revision. Background citations and series
    continuations send neither, keeping the existing request body."""
    if not isinstance(detail, Mapping) or not isinstance(detail.get("ticket_id"), str):
        return {}
    body: dict[str, Any] = {"continue_ticket_id": detail["ticket_id"]}
    if type(detail.get("submission_revision")) is int:
        body["submission_revision"] = detail["submission_revision"]
    return body


def _consult_request_dedupe_sig(
    mtype: str,
    norm_subject: str | None,
    topic: str,
    detail: Any,
    refs: Sequence[str],
) -> _ConsultRequestDedupeSig:
    """Canonical identity of a consult_request for intra-packet dedupe and replay suppression.

    Preserves resolved continuation target tickets and canonical permitted evidence refs so
    distinct Research tickets or evidence targets in the same series with an identical question
    are never dropped, while truly identical duplicate proposals collapse to one meeting.
    """
    target_tickets: tuple[str, ...] = ()
    if isinstance(detail, Mapping):
        tid = detail.get("ticket_id")
        tids = detail.get("ticket_ids")
        if isinstance(tid, str) and tid:
            rev = detail.get("submission_revision")
            target_tickets = (f"{tid}#{rev}" if type(rev) is int else tid,)
        elif isinstance(tids, Sequence) and not isinstance(tids, (str, bytes)):
            target_tickets = tuple(sorted({t for t in tids if isinstance(t, str) and t}))
    norm_refs = tuple(sorted(dict.fromkeys(r for r in refs if isinstance(r, str) and r)))
    return (mtype, norm_subject, topic, target_tickets, norm_refs)


def _positive_int(*values: Any) -> int | None:
    """First value that is a real int >= 1 (bool excluded); the owner-visible submitted revision."""
    for value in values:
        if type(value) is int and value >= 1:
            return value
    return None


def _is_stable_subject_ref(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    ref = value.strip()
    if not ref or len(ref) > 256:
        return False
    if ref.startswith(("meeting:", "mtg-", "week:", "trigger:")):
        return False
    return not _ISO_WEEK_RE.search(ref)


def _extract_mt2_covered_targets(
    proposal: Mapping[str, Any] | None = None,
    subject_ref: Any = None,
    refs: Sequence[Any] = (),
    covered_targets: Sequence[Any] = (),
) -> tuple[set[str], set[str]]:
    tokens: list[Any] = [*(covered_targets or ()), *(refs or ())]
    if isinstance(subject_ref, str) and subject_ref:
        tokens.append(subject_ref)
    if isinstance(proposal, Mapping):
        params = proposal.get("parameters")
        if isinstance(params, Mapping) and isinstance(params.get("subject_ref"), str) and params["subject_ref"]:
            tokens.append(params["subject_ref"])
    patches: set[str] = set()
    windows: set[str] = set()
    for tok in tokens:
        if not isinstance(tok, str):
            continue
        cleaned = tok.strip()
        if cleaned.startswith(("harness-patch:", "harness_patch:")):
            val = cleaned.split(":", 1)[1].strip()
            if val:
                patches.add(val)
        elif cleaned.startswith(("counterfactual-window:", "counterfactual_window:")):
            val = cleaned.split(":", 1)[1].strip()
            if val:
                windows.add(val)
    return patches, windows


def _extract_scheduled_mt2_targets(entry: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """Extract harness patch and counterfactual window targets from a scheduled or historical mixed MT-2
    convened entry, ignoring retired ``lessons:<N>`` tokens."""
    patches, windows = _extract_mt2_covered_targets(
        refs=entry.get("evidence_refs") or (),
        covered_targets=entry.get("covered_targets") or (),
    )
    raw_trigger = entry.get("trigger")
    if isinstance(raw_trigger, str) and raw_trigger:
        for part in raw_trigger.split(";"):
            cleaned = part.strip()
            if cleaned.startswith(("harness_patch:", "harness-patch:")):
                val = cleaned.split(":", 1)[1].strip()
                for item in val.split(","):
                    pid_item = item.strip()
                    if pid_item:
                        patches.add(pid_item)
            elif cleaned.startswith(("counterfactual_window:", "counterfactual-window:")):
                val = cleaned.split(":", 1)[1].strip()
                if val:
                    windows.add(val)
    return patches, windows


def _format_covered_mt2_targets(patches: set[str], windows: set[str]) -> list[str]:
    return [
        *(f"harness-patch:{p}" for p in sorted(patches)),
        *(f"counterfactual-window:{w}" for w in sorted(windows)),
    ][:MAX_REQUEST_EVIDENCE_REFS + 1]


def _record_covered_mt2_targets(
    ctx: dict[str, Any],
    proposal: Mapping[str, Any],
    subject_ref: str | None,
    refs: Sequence[str],
) -> tuple[set[str], set[str]]:
    patches, windows = _extract_mt2_covered_targets(proposal=proposal, subject_ref=subject_ref, refs=refs)
    if patches:
        ctx.setdefault("request_covered_patches", set()).update(patches)
    if windows:
        ctx.setdefault("request_covered_windows", set()).update(windows)
    return patches, windows


def _cited_research_work(
    refs: Sequence[str],
    cycle: Mapping[str, Any],
    observe: Mapping[str, Any],
    tenant_id: str,
) -> dict[str, dict[str, Any]]:
    """Scoped, permitted Research work items explicitly cited by this consult_request.

    Reads only trusted owner metadata already placed in the cycle's CaseFile (and matching Observe
    meeting_actions rows when a legacy CaseFile omitted meeting_type). Never guesses from prose."""
    obs_by_ticket: dict[str, Mapping[str, Any]] = {}
    actions = observe.get("meeting_actions") if isinstance(observe, Mapping) else None
    if isinstance(actions, Mapping):
        for lane in ("runnable", "verified_results"):
            for row in actions.get(lane) or ():
                if isinstance(row, Mapping) and isinstance(row.get("ticket_id"), str) and row["ticket_id"]:
                    obs_by_ticket.setdefault(row["ticket_id"], row)
    cited_set = set(refs)
    work: dict[str, dict[str, Any]] = {}
    for case in (cycle.get("case_files") or {}).values():
        for group in ((case or {}).get("groups") or {}).values():
            for item in (group or {}).get("items") or []:
                if not isinstance(item, Mapping):
                    continue
                item_id = item.get("item_id")
                if not isinstance(item_id, str) or item_id not in cited_set:
                    continue
                if item.get("kind") not in {"meeting_action_result", "meeting_action_ticket"}:
                    continue
                sf = item.get("subject_fields") if isinstance(item.get("subject_fields"), Mapping) else {}
                item_tenant = item.get("tenant_id") or sf.get("tenant_id")
                if item_tenant and tenant_id and str(item_tenant) != tenant_id:
                    continue
                tid = str(sf.get("ticket_id") or item.get("source_id") or "").strip()
                if not tid:
                    continue
                obs_row = obs_by_ticket.get(tid) or {}
                mtype = canonical_type(sf.get("meeting_type") or obs_row.get("meeting_type"))
                raw_sref = sf.get("subject_ref") if sf.get("subject_ref") is not None else obs_row.get("subject_ref")
                sref = raw_sref.strip() if _is_stable_subject_ref(raw_sref) else None
                work[tid] = {
                    "item_id": item_id,
                    "ticket_id": tid,
                    "meeting_type": mtype,
                    "subject_ref": sref,
                    "state": sf.get("state") or obs_row.get("state"),
                    "revision": _positive_int(sf.get("revision"), obs_row.get("revision")),
                }
    return work


def _resolve_request_target(
    params: Mapping[str, Any],
    refs: Sequence[str],
    cycle: Mapping[str, Any],
    observe: Mapping[str, Any],
    tenant_id: str,
) -> tuple[str, str | None, str | None, Any]:
    """Resolve (action, meeting_type, subject_ref, detail) for a consult_request.

    - Independent or background-citation requests keep model-supplied meeting_type/subject_ref (never guessed from prose).
    - Explicit continuations (continue_ticket_id or continue_series=True) deterministically bind the exact
      original (meeting_type, subject_ref) from permitted cited Research work and fail closed on conflicts,
      ambiguity, missing series, or uncited/unpermitted targets.
    """
    raw_ticket = params.get("continue_ticket_id")
    continue_series = params.get("continue_series")
    explicit = (raw_ticket is not None) or (continue_series is True)
    raw_mtype = params.get("meeting_type")
    mtype = canonical_type(raw_mtype)
    raw_subject = params.get("subject_ref")
    req_subject = raw_subject.strip() if isinstance(raw_subject, str) and raw_subject.strip() else None

    if not explicit:
        if mtype is None:
            return ("skip", None, None, None)
        return ("open", mtype, raw_subject, None)

    if continue_series is False:
        return ("refuse", mtype, None, "continuation_target_conflict")
    if raw_mtype is not None and str(raw_mtype).strip() != "" and mtype is None:
        return ("refuse", None, None, "continuation_target_conflict")
    if raw_subject is not None and not isinstance(raw_subject, str):
        return ("refuse", mtype, None, "continuation_target_conflict")

    cited_work = _cited_research_work(refs, cycle, observe, tenant_id)
    if raw_ticket is not None:
        if not isinstance(raw_ticket, str) or not raw_ticket.strip():
            return ("refuse", mtype, None, "continuation_target_not_cited_or_permitted")
        tid = raw_ticket.strip().removeprefix("meeting_action:")
        work = cited_work.get(tid)
        if work is None:
            return ("refuse", mtype, None, "continuation_target_not_cited_or_permitted")
        orig_type, orig_subject = work["meeting_type"], work["subject_ref"]
        if not orig_type or not orig_subject:
            return ("refuse", mtype or orig_type, None, "continuation_series_unavailable")
        if mtype is not None and mtype != orig_type:
            return ("refuse", mtype, None, "continuation_target_conflict")
        if req_subject is not None and req_subject != orig_subject:
            return ("refuse", orig_type, None, "continuation_target_conflict")
        detail: dict[str, Any] = {"ticket_id": tid, "item_id": work["item_id"]}
        if work.get("revision") is not None:
            detail["submission_revision"] = work["revision"]
        return ("open", orig_type, orig_subject, detail)

    # continue_series is True without naming a single continue_ticket_id
    if not cited_work:
        return ("refuse", mtype, None, "continuation_target_not_cited_or_permitted")
    if any(not w["meeting_type"] or not w["subject_ref"] for w in cited_work.values()):
        return ("refuse", mtype, None, "continuation_series_unavailable")
    series = {(w["meeting_type"], w["subject_ref"]) for w in cited_work.values()}
    if len(series) > 1:
        return ("refuse", mtype, None, "continuation_target_ambiguous")
    orig_type, orig_subject = next(iter(series))
    if mtype is not None and mtype != orig_type:
        return ("refuse", mtype, None, "continuation_target_conflict")
    if req_subject is not None and req_subject != orig_subject:
        return ("refuse", orig_type, None, "continuation_target_conflict")
    return ("open", orig_type, orig_subject, {"ticket_ids": sorted(cited_work)})


def _permitted_refs(
    proposal: Mapping[str, Any],
    cycle: Mapping[str, Any],
    *,
    tenant_id: str | None = None,
) -> list[str]:
    """Bounded references a consult_request may share: only same-tenant item ids of the shared case file
    the persona was shown (never private memory items), cited by the proposal itself."""
    allowed: set[str] = set()
    for case in (cycle.get("case_files") or {}).values():
        for group in ((case or {}).get("groups") or {}).values():
            for item in (group or {}).get("items") or []:
                if not isinstance(item, Mapping) or not isinstance(item.get("item_id"), str):
                    continue
                if item.get("memory_layer") == "persona_private" or item.get("relevance_scope") == "persona_private":
                    continue
                sf = item.get("subject_fields") if isinstance(item.get("subject_fields"), Mapping) else {}
                item_tenant = item.get("tenant_id") or sf.get("tenant_id")
                if tenant_id and item_tenant and str(item_tenant) != tenant_id:
                    continue
                allowed.add(item["item_id"])
    cited = [*(proposal.get("case_file_item_ids") or []), *(proposal.get("evidence_refs") or [])]
    refs: list[str] = []
    for ref in cited:
        if isinstance(ref, str) and ref in allowed and ref not in refs:
            refs.append(ref)
    return refs[:MAX_REQUEST_EVIDENCE_REFS]


# ------------------------------------------------------------------- MT-5 ---
def pool_exposure_for(persona_id: str, observe_bundle: Mapping[str, Any] | None = None,
                      pool: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build one enrolled pool's exposure summary for the MT-5 case file."""
    bundle = observe_bundle if isinstance(observe_bundle, Mapping) else {}
    pool_obj = pool if isinstance(pool, Mapping) else (bundle.get("pool") if isinstance(bundle.get("pool"), Mapping) else {})
    subject = bundle.get("cycle_subject") if isinstance(bundle.get("cycle_subject"), Mapping) else {}
    observations = bundle.get("observations") if isinstance(bundle.get("observations"), list) else []
    raw_members = pool_obj.get("members") if isinstance(pool_obj.get("members"), list) else (
        bundle.get("members") if isinstance(bundle.get("members"), list) else []
    )
    members = [
        {
            "artifact_ref": str(m.get("artifact_ref") or m.get("member_id") or ""),
            "stage": str(m.get("stage") or "active"),
            "risk_weight": float(m.get("risk_weight") or 0.0),
        }
        for m in raw_members
        if isinstance(m, Mapping) and (m.get("artifact_ref") or m.get("member_id")) and m.get("stage") != "removed"
    ]
    gross_weight = round(sum(abs(m["risk_weight"]) for m in members), 6)
    net_weight = round(sum(m["risk_weight"] for m in members), 6)
    latest_obs = observations[-1] if observations and isinstance(observations[-1], Mapping) else {}
    gross_exposure = (
        float(bundle["gross_exposure"])
        if isinstance(bundle.get("gross_exposure"), (int, float))
        else (
            float(latest_obs["gross_notional"])
            if isinstance(latest_obs.get("gross_notional"), (int, float))
            else gross_weight
        )
    )
    net_exposure = (
        float(bundle["net_exposure"])
        if isinstance(bundle.get("net_exposure"), (int, float))
        else net_weight
    )
    families = list(
        bundle.get("strategy_families")
        or subject.get("families")
        or ([bundle["strategy_family"]] if bundle.get("strategy_family") else [])
    )
    return {
        "persona_id": str(persona_id),
        "pool_version": pool_obj.get("pool_version", bundle.get("pool_version")),
        "strategy_families": [str(f) for f in families if str(f or "").strip()],
        "underlyings": [str(u) for u in (bundle.get("underlyings") or subject.get("underlyings") or []) if str(u or "").strip()],
        "members": members,
        "gross_exposure": gross_exposure,
        "gross_limit": float(latest_obs["gross_limit"]) if isinstance(latest_obs.get("gross_limit"), (int, float)) else bundle.get("gross_limit"),
        "net_exposure": net_exposure,
        "drawdown": float(latest_obs["drawdown"]) if isinstance(latest_obs.get("drawdown"), (int, float)) else bundle.get("drawdown"),
    }


def _extract_governed_records(regime: Any) -> tuple[dict[str, dict[str, Any]], bool]:
    """Return ``(governed_active_records, saw_proposed)``. Never accepts missing or proposed records."""
    if not isinstance(regime, Mapping):
        return {}, False
    regime_state = str(regime.get("state") or "").strip().lower()
    regime_model = str(regime.get("model_status") or "").strip().lower()
    saw_proposed = regime_state == "proposed" or regime_model == "candidate"
    raw_records = regime.get("records")
    items: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(raw_records, Mapping):
        for k, v in raw_records.items():
            if isinstance(v, Mapping):
                items.append((str(k), v))
    elif isinstance(raw_records, Sequence) and not isinstance(raw_records, (str, bytes)):
        for idx, v in enumerate(raw_records):
            if isinstance(v, Mapping):
                items.append((str(v.get("strategy_id") or f"strategy-{idx + 1}"), v))
    for _, r in items:
        st = str(r.get("state") or "").strip().lower()
        ms = str(r.get("model_status") or "").strip().lower()
        if st == "proposed" or ms == "candidate":
            saw_proposed = True
    if regime.get("status") not in (None, "observed") or regime_state == "proposed" or regime_model == "candidate":
        return {}, saw_proposed
    governed: dict[str, dict[str, Any]] = {}
    for key_id, r in items:
        r_state = str(r.get("state") or "active").strip().lower()
        r_model = str(r.get("model_status") or "approved").strip().lower()
        if r_state == "proposed" or r_model == "candidate":
            saw_proposed = True
            continue
        if r_state != "active" or r_model != "approved":
            continue
        rid = str(r.get("regime_id") or "").strip()
        if not rid:
            continue
        sid = str(r.get("strategy_id") or key_id).strip()
        governed[sid] = dict(r, regime_id=rid, strategy_id=sid, state="active")
    return governed, saw_proposed


def _primary_axis_and_state(
    strategy_id: str,
    rec: Mapping[str, Any],
    market_state: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    snap = rec.get("feature_snapshot") if isinstance(rec.get("feature_snapshot"), Mapping) else {}
    profile = snap.get("profile") if isinstance(snap.get("profile"), Mapping) else {}
    axis = str(rec.get("primary_axis") or profile.get("primary_axis") or "").strip()
    horizon = str(rec.get("horizon") or profile.get("horizon") or "").strip()
    explicit_state = str(rec.get("primary_state") or rec.get("axis_state") or "").strip()
    if explicit_state:
        return (axis or "primary"), explicit_state
    axes = snap.get("axes") if isinstance(snap.get("axes"), Mapping) else {}
    if axis and isinstance(axes.get(axis), Mapping):
        ax_det = axes[axis]
        if ax_det.get("available", True) and ax_det.get("state"):
            return axis, str(ax_det["state"]).strip()
    if axis and isinstance(market_state, Mapping):
        ms_axes = market_state.get("axes") if isinstance(market_state.get("axes"), Mapping) else {}
        ms_ax = ms_axes.get(axis)
        if isinstance(ms_ax, Mapping):
            h_det = ms_ax.get(horizon) if horizon and isinstance(ms_ax.get(horizon), Mapping) else ms_ax
            if isinstance(h_det, Mapping) and h_det.get("available", True) and h_det.get("state"):
                return axis, str(h_det["state"]).strip()
    cls = str(rec.get("regime_class") or "").strip()
    if cls in {"regime_transition", "mixed"}:
        return (axis or "primary"), ""
    return (axis or "primary"), cls


def _extract_macro_state(
    regime: Mapping[str, Any] | None,
    governed_records: Mapping[str, Mapping[str, Any]],
    market_state: Mapping[str, Any] | None = None,
) -> str:
    if not governed_records or not isinstance(regime, Mapping):
        return ""
    macro = regime.get("macro")
    if isinstance(macro, Mapping):
        if str(macro.get("state") or "").strip().lower() not in {"", "proposed", "unknown"} and macro.get("available", True):
            return str(macro["state"]).strip()
    elif isinstance(macro, str) and macro.strip().lower() not in {"", "proposed", "unknown"}:
        return macro.strip()
    ms = market_state if isinstance(market_state, Mapping) else (
        regime.get("market_state") if isinstance(regime.get("market_state"), Mapping) else {}
    )
    if str(ms.get("model_status") or "approved").lower() == "approved" and str(ms.get("state") or "current").lower() not in {"proposed", "invalidated"}:
        m_ax = (ms.get("axes") or {}).get("macro") if isinstance(ms.get("axes"), Mapping) else {}
        if isinstance(m_ax, Mapping) and m_ax.get("available", True) and str(m_ax.get("state") or "").strip():
            return str(m_ax["state"]).strip()
    for rec in governed_records.values():
        snap = rec.get("feature_snapshot") if isinstance(rec.get("feature_snapshot"), Mapping) else {}
        axes = snap.get("axes") if isinstance(snap.get("axes"), Mapping) else {}
        m_ax = axes.get("macro")
        if isinstance(m_ax, Mapping) and m_ax.get("available", True) and str(m_ax.get("state") or "").strip():
            return str(m_ax["state"]).strip()
        env_m = str(snap.get("macro_environment") or "").strip()
        if env_m and env_m.lower() not in {"unknown", "proposed"}:
            return env_m
    return ""


def _resolve_market_state(
    regime: Mapping[str, Any] | None,
    governed_records: Mapping[str, Mapping[str, Any]],
    session: str,
) -> dict[str, Any]:
    ms = (regime or {}).get("market_state") if isinstance(regime, Mapping) else None
    if isinstance(ms, Mapping) and ms:
        out = dict(ms)
        out.setdefault("market", "TW")
        out.setdefault("session", str((regime or {}).get("session") or session))
        out.setdefault("model_status", "approved")
        return out
    axes: dict[str, Any] = {}
    for rec in governed_records.values():
        snap = rec.get("feature_snapshot") if isinstance(rec.get("feature_snapshot"), Mapping) else {}
        for ax_name, ax_val in (snap.get("axes") or {}).items() if isinstance(snap.get("axes"), Mapping) else ():
            axes.setdefault(str(ax_name), ax_val)
        axis_name, axis_state = _primary_axis_and_state(str(rec.get("strategy_id") or ""), rec)
        if axis_name and axis_state and axis_name not in axes:
            axes[axis_name] = {"available": True, "state": axis_state}
    macro_state = _extract_macro_state(regime, governed_records)
    if macro_state and "macro" not in axes:
        axes["macro"] = {"available": True, "state": macro_state}
    return {
        "market": "TW",
        "session": session,
        "model_status": "approved",
        "state": "current",
        "axes": axes,
    }


def _collect_prior_governed_regimes(
    snapshots: Mapping[str, Mapping[str, Any]],
    tenant: str,
    cur_session: str,
    regime: Mapping[str, Any] | None,
) -> list[tuple[str, Mapping[str, Any], dict[str, dict[str, Any]]]]:
    candidates: list[tuple[str, int, Mapping[str, Any], dict[str, dict[str, Any]]]] = []
    idx = 0
    if isinstance(regime, Mapping):
        for k in ("previous", "previous_regime"):
            prev_reg = regime.get(k)
            if isinstance(prev_reg, Mapping):
                gov, _ = _extract_governed_records(prev_reg)
                if gov:
                    p_sess = str(prev_reg.get("session") or "")
                    if not (cur_session and p_sess and p_sess >= cur_session):
                        idx += 1
                        candidates.append((p_sess, idx, prev_reg, gov))
    for p in snapshots.values():
        if p.get("tenant_id") != tenant:
            continue
        p_cycle = p.get("persona_cycle") or {}
        p_reg = p_cycle.get("regime") or (p_cycle.get("observe_bundle") or {}).get("regime")
        if not isinstance(p_reg, Mapping):
            continue
        gov, _ = _extract_governed_records(p_reg)
        if not gov:
            continue
        p_sess = str(p_reg.get("session") or "")
        if cur_session and p_sess and p_sess >= cur_session:
            continue
        idx += 1
        candidates.append((p_sess, idx, p_reg, gov))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [(s, r, g) for s, _, r, g in candidates]


def _collect_pool_exposures(
    persona: Mapping[str, Any],
    observe: Mapping[str, Any],
    snapshots: Mapping[str, Mapping[str, Any]],
    enrolled: Sequence[str],
) -> dict[str, dict[str, Any]]:
    tenant = persona["tenant_id"]
    pid = persona["persona_id"]
    supplied = observe.get("pool_exposures") if isinstance(observe.get("pool_exposures"), Mapping) else {}
    exposures: dict[str, dict[str, Any]] = {}
    for epid in enrolled:
        if epid in supplied and isinstance(supplied[epid], Mapping):
            exposures[epid] = pool_exposure_for(epid, supplied[epid])
            continue
        if epid == pid:
            exposures[epid] = pool_exposure_for(epid, observe)
            continue
        peer_bundle: Mapping[str, Any] = {}
        for p in snapshots.values():
            if p.get("tenant_id") == tenant and epid in p.get("persona_ids", []):
                ob = (p.get("persona_cycle") or {}).get("observe_bundle")
                if isinstance(ob, Mapping) and ob:
                    peer_bundle = ob
        exposures[epid] = pool_exposure_for(epid, peer_bundle)
    return exposures


def _build_mt5_case_file(
    *,
    governed_records: Mapping[str, Mapping[str, Any]],
    market_state: Mapping[str, Any],
    exposures: Mapping[str, Mapping[str, Any]],
    transitions: Sequence[Mapping[str, Any]],
    session: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    for sid, rec in sorted(governed_records.items()):
        primary_axis, primary_state = _primary_axis_and_state(sid, rec, market_state)
        rid = str(rec["regime_id"])
        items.append({
            "item_id": f"facts:regime_record:{rid}",
            "group": "facts",
            "kind": "regime_record",
            "source_owner": "registry",
            "source_id": rid,
            "excerpt": json.dumps(rec, sort_keys=True, ensure_ascii=False),
            "regime_record": dict(rec),
            "subject_fields": {
                "strategy_id": sid,
                "regime_id": rid,
                "regime_class": str(rec.get("regime_class") or ""),
                "primary_axis": primary_axis,
                "primary_state": primary_state,
            },
        })
    ms_id = str(
        market_state.get("market_state_id")
        or f"{market_state.get('market', 'TW')}:{market_state.get('session') or session}:{market_state.get('model_set_version', 'approved')}:r{market_state.get('revision', 1)}"
    )
    items.append({
        "item_id": f"facts:market_state:{ms_id}",
        "group": "facts",
        "kind": "market_state",
        "source_owner": "registry",
        "source_id": ms_id,
        "excerpt": json.dumps(dict(market_state), sort_keys=True, ensure_ascii=False),
        "market_state": dict(market_state),
        "subject_fields": {
            "market": str(market_state.get("market") or "TW"),
            "session": str(market_state.get("session") or session),
            "market_state_id": ms_id,
        },
    })
    for epid, exp in sorted(exposures.items()):
        items.append({
            "item_id": f"facts:pool_exposure:{epid}",
            "group": "facts",
            "kind": "pool_exposure",
            "source_owner": "persona",
            "source_id": epid,
            "excerpt": json.dumps(dict(exp), sort_keys=True, ensure_ascii=False),
            "pool_exposure": dict(exp),
            "subject_fields": {
                "persona_id": epid,
                "gross_exposure": exp.get("gross_exposure"),
                "net_exposure": exp.get("net_exposure"),
            },
        })
    case_file = {
        "items": items,
        "regime_records": {k: dict(v) for k, v in governed_records.items()},
        "market_state": dict(market_state),
        "pool_exposures": {k: dict(v) for k, v in exposures.items()},
        "transitions": [dict(t) for t in transitions],
    }
    return case_file, items


# ------------------------------------------------------------------- MT-6 ---
RISK_OFFICER_ENTRY = {"persona_id": "persona-risk-officer", "role": "risk_reviewer"}
RED_TEAM_ENTRY = {"persona_id": "persona-red-team", "role": "red_team"}
MAX_MEETING_PARTICIPANTS = 5


def enrolled_roster(chair_id: str, enrolled: Sequence[str], *, trading_cap: int,
                    extras: Sequence[Mapping[str, str]] = ()) -> list[dict[str, str]]:
    """Explicit roster: the convening persona chairs, other enrolled trading personas are peers, then panel roles.

    Without it the consultation owner builds a one-persona default roster for a persona convener and refuses
    cross-persona meetings (``insufficient_participants``). Total size stays within max_participants.
    """
    ids = [chair_id, *[p for p in sorted(dict.fromkeys(enrolled or ())) if p != chair_id]]
    cap = max(1, min(trading_cap, MAX_MEETING_PARTICIPANTS - len(extras)))
    return [{"persona_id": p, "role": "chair" if i == 0 else "trading_peer"} for i, p in enumerate(ids[:cap])] \
        + [dict(e) for e in extras]


def quarter_review_due(today: date, cfg: MeetingTriggerConfig) -> bool:
    """Quarter end: the last N days of a quarter or the first N days of the next (allocation runs after close)."""
    nxt = (today + timedelta(days=cfg.quarter_end_days))
    prev = (today - timedelta(days=cfg.quarter_end_days))
    return quarter_of(nxt) != quarter_of(today) or quarter_of(prev) != quarter_of(today)


def convene_quarterly_review(*, tenant: str, quarter: str, opener: Callable[..., dict[str, Any]],
                             reader: Callable[[str], "dict | None"], chair_persona_id: str,
                             config: MeetingTriggerConfig | None = None,
                             enrolled: Sequence[str] = ()) -> dict[str, Any]:
    """Open MT-6 for the closed quarter and read its state; returns what the allocation run needs.

    status: ``ready`` (closed minutes: evidence_ref set), ``pending`` (convened, still running),
    ``refused`` / ``unavailable`` (reason recorded; the allocation keeps its own gates and may proceed).
    """
    extra: dict[str, Any] = {}
    if enrolled:  # the first enrolled persona chairs; the evaluator convener is not a trading persona
        extra["participants"] = enrolled_roster(sorted(enrolled)[0], enrolled, trading_cap=3,
                                                extras=(RISK_OFFICER_ENTRY, RED_TEAM_ENTRY))
    try:
        opened = opener(meeting_type="MT-6", topic=f"Quarterly review {quarter}",
                        convened_by={"kind": "persona", "id": chair_persona_id},
                        subject_ref=f"quarter:{quarter}", idempotency_key=_key("MT-6", tenant, quarter), **extra)
    except Exception as exc:
        return {"status": "refused", "quarter": quarter, "reason": _reason(exc)}
    meeting_id = opened.get("meeting_id")
    if not meeting_id:
        return {"status": "unavailable", "quarter": quarter, "reason": "meeting_id_missing"}
    try:
        detail = reader(str(meeting_id)) or {}
    except Exception as exc:
        return {"status": "unavailable", "quarter": quarter, "meeting_id": meeting_id, "reason": _reason(exc)}
    state = str(detail.get("status") or opened.get("status") or "")
    if state == "closed" and (detail.get("synthesis") or {}):
        return {"status": "ready", "quarter": quarter, "meeting_id": meeting_id,
                "evidence_ref": f"consultation://meetings/{meeting_id}", "outcome": (detail["synthesis"] or {}).get("outcome")}
    if state in {"refused", "failed"}:
        return {"status": "refused", "quarter": quarter, "meeting_id": meeting_id, "reason": "meeting_" + state}
    return {"status": "pending", "quarter": quarter, "meeting_id": meeting_id}
