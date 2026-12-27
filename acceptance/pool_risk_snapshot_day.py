#!/usr/bin/env python3
"""Daily, read-only check: every trading paper pool has a risk snapshot for the last completed session.

Owner: PAPER-POOL-RISK-SNAPSHOT-20261125 (SD_PAPER_RISK_MANAGEMENT_2026-11-24 section 3.1);
sources: POOL-RISK-SNAPSHOT-DAILY-CHECK-READS-REAL-SOURCES-20261125.

GET only, viewer identity only, after the viewer token exchange. Writes nothing but its stdout.
Reads (all existing routes, each response capped at 5 MiB):
  - /bff/personas, /bff/personas/{id}  trading personas and the served pool health;
  - /api/v1/runtime-bindings           persona -> paper runtime;
  - /api/v1/telemetry/{runtime_id}/summary  the served ``pool_risk_snapshots`` rows;
  - /bff/management/trade-journeys     released decisions: the last completed session is the Taipei trading
    day of the newest released decision (stage trade_decision succeeded) of the trading personas; when none
    exists, the newest mark date (as_of) on the snapshot rows of the other pools. Never a calendar route,
    never weekday arithmetic.
Per persona: no row for the session is failed; a row whose equity or gross_exposure is null is failed with the
row's own reason; pool health unknown with fewer than 20 rows is pending (exit 0, names the row count), unknown
only on ``drawdown_utilisation`` (``drawdown_or_drawdown_limit_missing``) when the 20-row window splits
monotonically into verified pre-ladder policy rows (same ``risk_policy_id``, strictly earlier numeric
``risk_policy_version`` and distinct ``risk_policy_digest`` vs the post-ladder suffix, valid ``gross_limit``
and ``drawdown_pct``, ``drawdown_limit``/``drawdown_warn_limit``/``ladder_state`` None with
``policy_drawdown_risk_off_missing``, no ``unavailable_reason`` or ``policy_unavailable``) followed by a
non-empty trailing drawdown-ready suffix ending at the session, all of one pool and matching the health window
bounds, AND backed by an untruncated single-runtime ``pool_drawdown_ladder_history`` proving no earlier row
or policy-history read ever carried ladder thresholds/state, no pre-ladder policy errors, and every
pre-ladder policy ref strictly earlier in version with a distinct digest, is pending (exit 0, names the ready
row count), and any other unknown with 20 or more rows is failed. An unreadable source is failed with its name.

Exit: 0 passed or pending, 1 failed, 77 only when ACCEPTANCE_BFF_URL is unset. See acceptance/README.md.
"""
from __future__ import annotations

import importlib.util
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

_spec = importlib.util.spec_from_file_location("persona_day_for_pool_risk", Path(__file__).with_name("persona_day.py"))
persona_day = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(persona_day)

MEASURES = ("gross_utilisation", "drawdown_utilisation", "idle_day_share")
HEALTH_WINDOW_ROWS = 20
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
TAIPEI = timezone(timedelta(hours=8))
# Route templates this check reads; a test resolves each in the BFF application.
READ_ROUTES = (
    "/bff/personas", "/bff/personas/{persona_id}", "/api/v1/runtime-bindings",
    "/api/v1/telemetry/{runtime_id}/summary", "/bff/management/trade-journeys",
)


class SourceUnreadable(Exception):
    def __init__(self, source: str, cause: Any):
        super().__init__(f"{source}_unreadable:{cause}")
        self.source = source


def _read(fetch: Callable[[str], Any], source: str, path: str) -> Any:
    try:
        body = fetch(path)
    except Exception as exc:  # noqa: BLE001 - reason only, never a body
        raise SourceUnreadable(source, str(exc) if isinstance(exc, persona_day.ProbeHttpError) else type(exc).__name__) from None
    meta = body.get("meta") if isinstance(body, Mapping) else None
    if isinstance(meta, Mapping) and (meta.get("status") in {"unavailable", "degraded"} or meta.get("read_state") == "unavailable"):
        raise SourceUnreadable(source, "source_reports_unavailable")
    if not isinstance(body, Mapping):
        raise SourceUnreadable(source, "not_an_object")
    return body


def _day(value: Any) -> Optional[date]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(TAIPEI).date()


def decision_day(journey: Mapping[str, Any]) -> Optional[date]:
    """Taipei trading day of a released decision: stage trade_decision succeeded."""
    stage = (journey.get("stages") or {}).get("trade_decision")
    if not isinstance(stage, Mapping) or stage.get("status") != "succeeded":
        return None
    return _day(stage.get("updated_at") or journey.get("created_at"))


def pool_health_of(detail: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    pool = (detail.get("data") or {}).get("strategyPool") or {}
    health = pool.get("health")
    if not isinstance(health, Mapping):
        health = ((pool.get("current") or {}).get("decision") or {}).get("health")
    return health if isinstance(health, Mapping) else None


def persona_rows(
    fetch: Callable[[str], Any], persona_id: str, bindings: list
) -> tuple[dict[str, Mapping[str, Any]], int, bool, Optional[Mapping[str, Any]]]:
    """({as_of: row}, retained row count, one_pool_window, ladder_history) from paper runtime summaries.

    ``one_pool_window`` is False when the merged rows name different pools or two runtimes serve different
    rows for one day: such a merge is no pool's window. ``ladder_history`` is kept only when exactly one
    runtime contributes snapshot rows.
    """
    rows: dict[str, Mapping[str, Any]] = {}
    count = 0
    pools: set[str] = set()
    conflicting = False
    contributing_runtimes = 0
    ladder_history: Optional[Mapping[str, Any]] = None
    for binding in bindings:
        if binding.get("persona_id") != persona_id or binding.get("retired_at"):
            continue
        if str(binding.get("status") or "").strip().lower() in {"retired", "failed"}:
            continue
        if (binding.get("deployment_stage") or binding.get("deployment_mode")) != "paper" or not binding.get("runtime_id"):
            continue
        runtime = urllib.parse.quote(str(binding["runtime_id"]), safe="")
        summary = _read(fetch, "telemetry_summary", f"/api/v1/telemetry/{runtime}/summary").get("data")
        if not isinstance(summary, Mapping):
            raise SourceUnreadable("telemetry_summary", "no_data")
        served = summary.get("pool_risk_snapshots")
        served = served if isinstance(served, list) else []
        if served:
            contributing_runtimes += 1
            hist = summary.get("pool_drawdown_ladder_history")
            ladder_history = hist if (contributing_runtimes == 1 and isinstance(hist, Mapping)) else None
        for row in served:
            if isinstance(row, Mapping) and row.get("as_of"):
                day = str(row["as_of"])[:10]
                pools.add(str(row.get("pool_id") or ""))
                conflicting = conflicting or (day in rows and rows[day] != row)
                rows[day] = row
        retained = summary.get("pool_risk_snapshot_retained_days")
        count = max(count, retained if isinstance(retained, int) and not isinstance(retained, bool) else len(served))
    return rows, count, len(pools) <= 1 and not conflicting, ladder_history


def _iso_day(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _finite_num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _parse_policy_version(value: Any) -> Optional[tuple[int, ...]]:
    """Parse a numeric policy version string (e.g. '2.0', 'v3.1') into a normalized int tuple."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    if not text:
        return None
    raw_parts = text.split(".")
    if not all(part and part.isascii() and part.isdigit() for part in raw_parts):
        return None
    parts = [int(part) for part in raw_parts]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _resolved_policy_ref(row: Mapping[str, Any]) -> Optional[tuple[str, tuple[int, ...], str]]:
    """Return (risk_policy_id, parsed_version, risk_policy_digest) for a fully resolved policy_ref."""
    ref = row.get("policy_ref")
    if not isinstance(ref, Mapping) or ref.get("unavailable_reason"):
        return None
    policy_id = ref.get("risk_policy_id")
    version_raw = ref.get("risk_policy_version")
    digest = ref.get("risk_policy_digest")
    if not all(isinstance(v, str) and v.strip() for v in (policy_id, version_raw, digest)):
        return None
    parsed_version = _parse_policy_version(version_raw)
    if parsed_version is None:
        return None
    return policy_id.strip(), parsed_version, digest.strip()


def _drawdown_limit_warmup_days(
    rows: Mapping[str, Mapping[str, Any]],
    session: Optional[date],
    health: Mapping[str, Any],
    count: int = HEALTH_WINDOW_ROWS,
    ladder_history: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Trailing drawdown-ready day count for a monotonic pre-ladder -> post-ladder 20-day window.

    Returns ``ready_suffix`` in [1, HEALTH_WINDOW_ROWS - 1] only when every suffix row has a valid
    ``gross_limit`` and fully resolved ``policy_ref``, every older prefix row carries verified
    pre-ladder provenance, the window matches the ``window_start``/``window_end`` that health
    supplies, AND telemetry supplied an untruncated single-runtime ``pool_drawdown_ladder_history``
    proving that no earlier retained row or policy-history read ever carried drawdown ladder fields,
    no pre-ladder policy error occurred, and every pre-ladder policy ref matches a suffix
    ``risk_policy_id`` with a strictly earlier numeric version and distinct digest. Returns None
    otherwise so regressions, outages, missing current limits, truncated history, or unexplained
    20/20 unknowns fail closed.
    """
    if session is None:
        return None
    session_iso = session.isoformat()
    if session_iso not in rows:
        return None
    ordered = [rows[d] for d in sorted(rows) if d <= session_iso][-HEALTH_WINDOW_ROWS:]
    if len(ordered) != HEALTH_WINDOW_ROWS or str(ordered[-1].get("as_of") or "")[:10] != session_iso:
        return None
    for bound, edge in (("window_start", ordered[0]), ("window_end", ordered[-1])):
        if health.get(bound) is not None and str(health[bound])[:10] != str(edge.get("as_of") or "")[:10]:
            return None

    def _drawdown_ready(r: Mapping[str, Any]) -> bool:
        dd = _finite_num(r.get("drawdown_pct"))
        dl = _finite_num(r.get("drawdown_limit"))
        return dd is not None and dd >= 0.0 and dl is not None and dl > 0.0

    ready_suffix = 0
    for r in reversed(ordered):
        if _drawdown_ready(r):
            ready_suffix += 1
        else:
            break
    if not (1 <= ready_suffix < HEALTH_WINDOW_ROWS):
        return None

    prefix = ordered[:-ready_suffix]
    suffix = ordered[-ready_suffix:]
    suffix_digests: set[str] = set()
    min_suffix_ver_by_id: dict[str, tuple[int, ...]] = {}
    for r in suffix:
        gl = _finite_num(r.get("gross_limit"))
        s_ref = _resolved_policy_ref(r)
        if gl is None or gl <= 0.0 or s_ref is None:
            return None
        s_id, s_ver, s_digest = s_ref
        suffix_digests.add(s_digest)
        prev_min = min_suffix_ver_by_id.get(s_id)
        if prev_min is None or s_ver < prev_min:
            min_suffix_ver_by_id[s_id] = s_ver

    for r in prefix:
        dd = _finite_num(r.get("drawdown_pct"))
        gl = _finite_num(r.get("gross_limit"))
        nulls = r.get("nulls") if isinstance(r.get("nulls"), Mapping) else {}
        if dd is None or dd < 0.0:
            return None
        if gl is None or gl <= 0.0:
            return None
        if r.get("drawdown_limit") is not None:
            return None
        if r.get("drawdown_warn_limit") is not None:
            return None
        if r.get("ladder_state") is not None:
            return None
        if r.get("policy_unavailable"):
            return None
        if nulls.get("drawdown_limit") != "policy_drawdown_risk_off_missing":
            return None
        if "ladder_state" in nulls and nulls.get("ladder_state") != "policy_drawdown_ladder_missing":
            return None
        p_ref = _resolved_policy_ref(r)
        if p_ref is None:
            return None
        p_id, p_ver, p_digest = p_ref
        if p_digest in suffix_digests:
            return None
        if p_id not in min_suffix_ver_by_id:
            return None
        if not (p_ver < min_suffix_ver_by_id[p_id]):
            return None

    if not isinstance(ladder_history, Mapping):
        return None
    if ladder_history.get("history_complete") is not True:
        return None
    hist_retained = ladder_history.get("retained_days")
    if isinstance(hist_retained, bool) or not isinstance(hist_retained, int):
        return None
    if hist_retained != count or hist_retained < len(ordered):
        return None
    first_row_day = _iso_day(ladder_history.get("first_row_day"))
    window_first = str(ordered[0].get("as_of") or "")[:10]
    if first_row_day is None or first_row_day > window_first:
        return None
    if hist_retained == len(ordered) and first_row_day != window_first:
        return None
    first_ladder_day = _iso_day(ladder_history.get("first_ladder_day"))
    if first_ladder_day is None or first_ladder_day != str(suffix[0].get("as_of") or "")[:10]:
        return None
    if ladder_history.get("pre_ladder_policy_errors") is not False:
        return None
    pre_refs = ladder_history.get("pre_ladder_policy_refs")
    if not isinstance(pre_refs, list):
        return None
    for raw_ref in pre_refs:
        p_ref = _resolved_policy_ref({"policy_ref": raw_ref})
        if p_ref is None:
            return None
        p_id, p_ver, p_digest = p_ref
        if p_digest in suffix_digests or p_id not in min_suffix_ver_by_id or not (p_ver < min_suffix_ver_by_id[p_id]):
            return None
    return ready_suffix


def judge_persona(persona_id: str, rows: Mapping[str, Mapping[str, Any]], count: int,
                  health: Optional[Mapping[str, Any]], session: Optional[date],
                  one_pool_window: bool = True,
                  ladder_history: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    failures: list[str] = []
    pending: list[str] = []
    if session is None:
        failures.append("last_session_unknown")
    else:
        row = rows.get(session.isoformat())
        if row is None:
            failures.append("no_row_for_last_session")
        else:
            nulls = row.get("nulls") if isinstance(row.get("nulls"), Mapping) else {}
            for field in ("equity", "gross_exposure"):
                if row.get(field) is None:
                    failures.append(f"{field}_null:{nulls.get(field) or 'no_reason_on_row'}")
    unknown = [m for m in MEASURES if not health or (health.get(m) or {}).get("status") != "known"]
    reasons = {m: ((health or {}).get(m) or {}).get("reason") for m in unknown}
    if unknown:
        if count < HEALTH_WINDOW_ROWS:
            pending.append(f"pool_health_pending:rows={count}/{HEALTH_WINDOW_ROWS}")
        elif (
            unknown == ["drawdown_utilisation"]
            and reasons.get("drawdown_utilisation") == "drawdown_or_drawdown_limit_missing"
        ):
            ready_days = (
                _drawdown_limit_warmup_days(rows, session, health, count, ladder_history)
                if one_pool_window else None
            )
            if ready_days is not None:
                pending.append(f"pool_health_drawdown_limit_pending:rows={ready_days}/{HEALTH_WINDOW_ROWS}")
            else:
                failures.append(f"pool_health_unknown:rows={count}")
        else:
            failures.append(f"pool_health_unknown:rows={count}")
    status = "failed" if failures else "pending" if pending else "passed"
    return {"persona_id": persona_id, "status": status, "passed": status != "failed", "failures": failures,
            "pending": pending, "row_count": count, "unknown_reasons": reasons}


def run(fetch: Callable[[str], Any], now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    report: dict[str, Any] = {"checked_at": now.isoformat(), "pools": [], "last_completed_session": None}
    try:
        listing = _read(fetch, "personas", "/bff/personas?page_size=200")
        trading, left_out = persona_day.partition_personas(listing.get("items") or listing.get("data") or [])
        report["left_out_count"] = len(left_out)
        if not trading:
            return {**report, "verdict": "failed", "reason": "no_active_trading_persona"}
        bindings = _read(fetch, "runtime_bindings", "/api/v1/runtime-bindings").get("data")
        if not isinstance(bindings, list):
            raise SourceUnreadable("runtime_bindings", "not_a_list")
        loaded: dict[str, tuple] = {}
        decisions: list[date] = []
        for persona in trading:
            pid = str(persona.get("persona_id") or persona.get("id"))
            loaded[pid] = persona_rows(fetch, pid, [b for b in bindings if isinstance(b, Mapping)])
            query = urllib.parse.urlencode({"tenant_id": persona.get("tenant_id") or persona.get("tenantId") or "",
                                            "environment": "paper", "persona_id": pid,
                                            "sort": "updated_at_desc", "page_size": 50})
            items = (_read(fetch, "trade_journeys", "/bff/management/trade-journeys?" + query).get("data") or {}).get("items") or []
            days = [d for d in (decision_day(j) for j in items if isinstance(j, Mapping)) if d]
            if days:
                decisions.append(max(days))
        details = {pid: _read(fetch, "persona_detail", f"/bff/personas/{urllib.parse.quote(pid, safe='')}") for pid in loaded}
    except SourceUnreadable as exc:
        return {**report, "verdict": "failed", "reason": str(exc), "source": exc.source}
    results = []
    for pid, (rows, count, one_pool_window, ladder_history) in loaded.items():
        session = max(decisions) if decisions else max(
            (d for other, (other_rows, *_) in loaded.items() if other != pid for d in other_rows), default=None)
        session = session if isinstance(session, date) else date.fromisoformat(session) if session else None
        report["last_completed_session"] = session.isoformat() if session else report["last_completed_session"]
        results.append(judge_persona(pid, rows, count, pool_health_of(details[pid]), session,
                                     one_pool_window, ladder_history))
    verdict = "failed" if any(r["status"] == "failed" for r in results) else \
        "pending" if any(r["status"] == "pending" for r in results) else "passed"
    return {**report, "verdict": verdict, "pools": results,
            "session_source": "released_decisions" if decisions else "other_pool_snapshot_rows"}


def _get_capped(base: str, path: str, token: str) -> Any:
    request = urllib.request.Request(base.rstrip("/") + path, method="GET",
                                     headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - operator-supplied BFF URL
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise persona_day.ProbeHttpError(f"http_{exc.code}") from None
    except Exception as exc:
        raise persona_day.ProbeHttpError(type(exc).__name__) from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise persona_day.ProbeHttpError("response_over_5MiB")
    return json.loads(body)


def main() -> int:
    base = os.environ.get("ACCEPTANCE_BFF_URL", "").strip()
    if not base:
        print("skipped: ACCEPTANCE_BFF_URL not set")
        return 77
    client_id = os.environ.get("ACCEPTANCE_VIEWER_CLIENT_ID", "").strip()
    secret = os.environ.get("ACCEPTANCE_VIEWER_CLIENT_SECRET", "")
    if not client_id or not secret:
        print(json.dumps({"verdict": "failed", "reason": "credential_missing:viewer_client"}))
        return 1
    try:
        token = persona_day._login(base, client_id, secret)
        report = run(lambda path: _get_capped(base, path, token))
    except persona_day.ProbeHttpError as exc:
        print(json.dumps({"verdict": "failed", "reason": str(exc)}))
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"verdict": "failed", "reason": "read_failed:" + type(exc).__name__}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report["verdict"] in {"passed", "pending"} else 1


if __name__ == "__main__":
    sys.exit(main())
