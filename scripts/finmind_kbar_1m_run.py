"""tw-finmind-kbar-1m owner-path session run (non-blocking receipt)."""
import json, os, subprocess, time, urllib.error, urllib.request
from dataclasses import replace as dataclass_replace
from datetime import datetime, timedelta, timezone

from services.source_ingestion.active_universe import (
    DEFAULT_SOURCE_UPDATE_RULES,
    INTRADAY_MINUTE_CONNECTOR_ID,
    INTRADAY_MINUTE_DATASET,
    INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION,
)
from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter

api_url = os.environ["SOURCE_INGEST_API_URL"].rstrip("/")
token = os.environ["SOURCE_INGEST_CONTROLLER_TOKEN"]
timeout = float(os.environ.get("SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS") or "900")
cid = INTRADAY_MINUTE_CONNECTOR_ID
base = {"connector_id": cid, "dataset": INTRADAY_MINUTE_DATASET}


schedule_enabled = False


def done(status, reason, **kw):
    global schedule_enabled
    if schedule_enabled:
        schedule_enabled = False
        try:
            call(f"/api/source-ingest/connectors/{cid}/schedule", method="PUT",
                 payload={"interval_seconds": 86400, "enabled": False}, limit=15.0)
        except BaseException:  # noqa: BLE001
            pass
    print(json.dumps({**base, "status": status, "reason": reason, **kw}, sort_keys=True))
    raise SystemExit(0)


def call(path, *, method="GET", payload=None, limit=30.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        api_url + path, data=data, method=method,
        headers={"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=limit) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


symbols = list(dict.fromkeys(s.strip() for s in os.environ.get("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "").split(",") if s.strip()))
if not symbols:
    done("skipped", "no_active_taiwan_symbols", requests_made=0)
symbols = symbols[:INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION]
run_date = os.environ.get("KBAR_SESSION_DATE", "").strip()
if not run_date:
    done("failed", "session_date_missing", requests_made=0)
rule = next((r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == cid and r.dataset == INTRADAY_MINUTE_DATASET), None)
if rule is None:
    done("failed", "kbar_update_rule_missing")
rule = dataclass_replace(rule, max_symbols_per_run=INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION)
adapter = FinMindTaiwanKBarAdapter()
conn = adapter.connector().to_dict()
conn.pop("schema_version", None)
raw_fetch = dict(adapter.fetch_config())
fetch = {k: raw_fetch[k] for k in ("mode", "adapter", "max_records", "adapter_config", "request", "next_watermark") if k in raw_fetch}
RECON_KEY = "persona_source_reconciliation"
conn.setdefault("metadata", {})[RECON_KEY] = {"managed_by": "persona_source_provisioning_reconciler"}
# A late session starts only while the one bounded run timeout still has room for it.
LATE_SESSION_MIN_SECONDS = 60.0
# After a failed run the owner cools the whole connector (even a forced run), longer on each repeat of
# the same failure. Scheduling into the cooldown would leave a queued job that the next refresh claims
# ahead of its newest session. The failed run's receipt states the backoff; this is the fallback.
COOLDOWN_SECONDS = float(os.environ.get("SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS") or "60") + 2.0
# Older queued jobs one session may run first before its own job is claimed.
QUEUED_JOB_DRAIN_LIMIT = 5
# Sessions an earlier queued job fetched during this run.
drained_days = set()
started = time.monotonic()
# Failures that no other session of this run can get past.
STOP_MARKERS = (("FinMindQuotaError", "provider_402_quota_stop"), ("402", "provider_402_quota_stop"),
                ("FinMindCredentialError", "provider_credential_error"),
                ("DiskBudgetExhausted", "disk_budget_exhausted"))
PLAN_EXEC_TIMEOUT_SECONDS = 60.0
PLAN_CODE = "from services.source_ingestion.intraday_backfill import print_session_plan; print_session_plan()"


def read_session_plan():
    """KBAR_SESSION_PLAN when set, else the plan from the API container, which alone sees the live store."""
    raw = os.environ.get("KBAR_SESSION_PLAN", "").strip()
    container = os.environ.get("KBAR_API_CONTAINER_ID", "").strip()
    if raw or not container:
        return raw
    symbol_env = os.environ.get("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "")
    try:
        proc = subprocess.run(
            ["docker", "exec", "-e", f"KBAR_SESSION_DATE={run_date}",
             "-e", f"SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS={symbol_env}", container, "python3", "-c", PLAN_CODE],
            capture_output=True, text=True, errors="replace", check=True, timeout=PLAN_EXEC_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return '{"error":"plan_exec_failed"}'
    return proc.stdout.strip()


def plan_sessions():
    """The run day first, then earlier sessions the live store lacks (newest first)."""
    raw = read_session_plan()
    if not raw:
        return [], "plan_not_provided", []
    try:
        plan = json.loads(raw)
        if plan.get("error"):
            return [], f"plan_error:{plan['error']}", []
        late, stored = [], []
        for item in plan["sessions"]:
            day, missing = str(item["session_date"]), [str(s) for s in item["missing"]]
            if day >= run_date:
                continue
            wanted = [s for s in symbols if s in missing]
            (late if wanted else stored).append((day, wanted))
        return sorted(late, reverse=True), "ok", [day for day, _ in stored]
    except Exception as exc:  # noqa: BLE001
        return [], f"plan_invalid:{type(exc).__name__}", []


def broker_window_imminent(wait=0.0):
    """True when now, or any moment of the next ``wait`` seconds, is inside a broker window."""
    now = time.gmtime()
    minutes = now.tm_hour * 60 + now.tm_min + now.tm_sec / 60
    return any(minutes < w and minutes + wait / 60 >= w - 25 for w in (11 * 60 + 30, 13 * 60 + 30))


def mine(ran, key):
    return [r for r in (ran.get(key) or []) if isinstance(r, dict) and r.get("connector_id") in (None, cid)]


def claimed_days(ran):
    """Session dates of the queued jobs a run-scheduled answer actually claimed."""
    jobs = [((r.get("frontier") or {}).get("job_parameters") or {}) for key in ("ran", "failed") for r in mine(ran, key)]
    return [str(job["run_date"])[:10] for job in jobs if job.get("run_date")]


def cooldown_seconds(items):
    repeats = [(((i.get("receipt") or {}).get("typed_failure") or {}).get("failure_repeat") or {}) for i in items]
    backoffs = [float(r["backoff_seconds"]) + 2.0 for r in repeats if r.get("backoff_seconds") is not None]
    return max(backoffs, default=COOLDOWN_SECONDS)


def stop_reason_in(text):
    return next((reason for marker, reason in STOP_MARKERS if marker in text), None)


def error_text(items):
    # Match the error strings when there are any: ids in the full dump may contain "402".
    errors = "; ".join(str(i.get("error")) for i in items if i.get("error"))
    return errors, errors or json.dumps(items, default=str)


def run_session(day, wanted, limit):
    """One session through the owner path: schedule, run-scheduled, read the outcome back."""
    try:
        sched = call("/api/source-ingest/active-universe/schedule", method="POST", payload={
            "members": [{"symbol": s, "tier": "core_universe", "market": "TW", "reason": "paper_active",
                         "metadata": {"mode": "paper", "status": "active"}} for s in wanted],
            "rules": [rule.to_dict()], "run_date": day, "enqueue": True,
        })
        enqueued = [i for i in (sched.get("enqueued") or sched.get("enqueued_items") or []) if isinstance(i, dict) and i.get("connector_id") == cid]
        if not enqueued:
            reasons = [str(s.get("reason")) for s in (sched.get("skipped") or []) if isinstance(s, dict) and s.get("connector_id") == cid]
            return {"status": "skipped", "reason": ",".join(reasons) or "kbar_not_enqueued", "requests_made": 0}
        deadline = time.monotonic() + limit
        older = []
        while True:
            ran = call("/api/source-ingest/run-scheduled", method="POST",
                       limit=max(1.0, deadline - time.monotonic()), payload={
                           "max_concurrency": 1, "force_connector_ids": [cid], "exclusive_connector_ids": [cid]})
            claimed = claimed_days(ran)
            if not claimed or day in claimed:
                break
            # The owner claims its oldest queued job first, so one left by an earlier run went ahead of ours.
            older += claimed
            if mine(ran, "failed"):
                break
            drained_days.update(claimed)
            if (len(older) >= QUEUED_JOB_DRAIN_LIMIT or broker_window_imminent()
                    or deadline - time.monotonic() < LATE_SESSION_MIN_SECONDS):
                break
        try:
            final = call(f"/api/source-ingest/connectors/{cid}")
        except Exception:  # noqa: BLE001
            final = {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        return {"status": "failed", "detail": body,
                "reason": "provider_402_quota_stop" if exc.code == 402 else f"http_{exc.code}"}
    except Exception as exc:  # noqa: BLE001 - non-blocking: every error is a receipt
        return {"status": "failed", "reason": f"kbar_run_error:{type(exc).__name__}", "stop": True}
    bad = mine(ran, "failed")
    bad += [r for r in (ran.get("ran") or []) if isinstance(r, dict) and r.get("connector_id") == cid
            and (r.get("error") or str(r.get("status") or r.get("outcome") or "").lower() in {"failed", "error", "dlq"})]
    ran_mine = [r for r in (ran.get("ran") or []) if isinstance(r, dict) and r.get("connector_id") == cid]
    intraday = ((final.get("state") or {}).get("intraday_outcome") or {}) if isinstance(final, dict) else {}
    seen = claimed_days(ran) or ([str(intraday.get("session_date") or day)] if ran_mine else [])
    if day not in seen and (seen or older):
        # Our own job is still queued: never report another session's run as this one.
        stop = stop_reason_in(error_text(bad)[1]) if bad else None
        return {"status": "failed", "reason": stop or "claimed_session_mismatch", "stop": bool(stop),
                "cooldown": cooldown_seconds(bad) if bad else 0.0, "left_queued": True,
                "detail": f"requested {day}, owner ran {','.join(older or seen)}"[:300]}
    if str(intraday.get("session_date") or day) != day:
        intraday = {}
    istatus = str(intraday.get("status") or "")
    if bad:
        errors, marked = error_text(bad)
        detail = (errors + " | " if errors else "") + json.dumps(bad, default=str)
        stop = stop_reason_in(marked + str(intraday.get("error_type") or ""))
        return dict(status="failed", reason=stop or "kbar_run_failed", stop=bool(stop), detail=detail[:300],
                    cooldown=cooldown_seconds(bad))
    if not ran_mine:
        reasons = [str(s.get("reason")) for s in (ran.get("skipped") or []) if isinstance(s, dict) and s.get("connector_id") == cid]
        return {"status": "skipped", "reason": ",".join(reasons) or "kbar_not_run", "requests_made": 0,
                "intraday_status": istatus or None}
    if istatus.lower() in {"failed", "error"}:
        ireason = str(intraday.get("reason") or "")
        detail = (ireason + " | " if ireason else "") + json.dumps(intraday, default=str)
        return {"status": "failed", "reason": "kbar_intraday_outcome_failed", "detail": detail[:300],
                "intraday_status": istatus, "cooldown": COOLDOWN_SECONDS}
    return {"status": "completed", "enqueued": len(enqueued), "ran": len(ran_mine),
            "intraday_status": istatus or None, "backfill": intraday.get("backfill") or {}}


def session_entry(day, wanted, result):
    """Flat receipt row: fetched, skipped or failed, with the reason."""
    fill = result.get("backfill") or {}
    state, reason = result["status"], result.get("reason")
    if state == "completed":
        requests = fill.get("requests")
        state = "skipped" if requests == 0 else "fetched"
        if requests == 0:
            reason = "already_stored" if fill.get("skipped_already_complete") else str(result.get("intraday_status"))
        else:
            reason = str(result.get("intraday_status") or "refreshed")
    return {"session_date": day, "result": state, "reason": reason, "symbols": len(wanted),
            "requests": fill.get("requests")}


try:
    try:
        existing = call(f"/api/source-ingest/connectors/{cid}")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        existing = None
    if existing is None:
        call("/api/source-ingest/connectors", method="POST", payload={"connector": conn, "fetch": fetch})
    else:
        econn = existing.get("connector") or {}
        emeta = econn.get("metadata") or {}
        if str(econn.get("status") or "").lower() == "disabled":
            retired = (emeta.get(RECON_KEY) or {}).get("retired_by_authoritative_snapshot") is True
            if emeta.get("operator_stop") or not retired:
                done("skipped", "operator_stopped", requests_made=0, symbols=len(symbols))
            call(f"/api/source-ingest/connectors/{cid}/lifecycle", method="PUT", payload={
                "status": "enabled", "reason": "dev_tw_market_refresh_kbar_1m_reenable",
                "actor_id": "dev-tw-market-refresh"})
    call(f"/api/source-ingest/connectors/{cid}/schedule", method="PUT", payload={"interval_seconds": 86400, "enabled": True})
    schedule_enabled = True
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace")[:300]
    reason = "provider_402_quota_stop" if exc.code == 402 else f"http_{exc.code}"
    done("failed", reason, detail=body)
except Exception as exc:  # noqa: BLE001 - non-blocking: every error is a receipt
    done("failed", f"kbar_run_error:{type(exc).__name__}")

late, plan_status, stored_days = plan_sessions()
newest_started = time.monotonic()
newest = run_session(run_date, symbols, timeout)
longest = time.monotonic() - newest_started
sessions = [session_entry(run_date, symbols, newest)]
stop_reason = newest.get("reason") if newest.get("stop") or newest.get("reason") == "provider_402_quota_stop" else None
late_failed = False
# A session the owner did not run stays queued; scheduling more would stack jobs ahead of tomorrow's.
def owner_left_queued(result):
    return result["status"] == "skipped" or result.get("left_queued")


halted = f"not_attempted_after:{newest['reason']}" if owner_left_queued(newest) else None
cooldown = newest.get("cooldown", COOLDOWN_SECONDS) if newest["status"] == "failed" else 0.0
for day, wanted in late:
    remaining = timeout - (time.monotonic() - started)
    wait = cooldown
    blocked = stop_reason or halted or ("broker_window_imminent" if broker_window_imminent(wait) else None)
    if not blocked and remaining - wait < max(LATE_SESSION_MIN_SECONDS, longest):
        blocked = "run_timeout_budget"
    if blocked:
        sessions.append({"session_date": day, "result": "skipped", "reason": blocked,
                         "symbols": len(wanted), "requests": 0})
        continue
    if wait:
        time.sleep(wait)
        cooldown = 0.0
        if broker_window_imminent():
            sessions.append({"session_date": day, "result": "skipped", "reason": "broker_window_imminent",
                             "symbols": len(wanted), "requests": 0})
            continue
    began = time.monotonic()
    result = run_session(day, wanted, remaining - wait)
    cooldown = result.get("cooldown", COOLDOWN_SECONDS) if result["status"] == "failed" else 0.0
    longest = max(longest, time.monotonic() - began)
    sessions.append(session_entry(day, wanted, result))
    late_failed = late_failed or result["status"] == "failed"
    if owner_left_queued(result):
        halted = f"not_attempted_after:{result['reason']}"
    if result.get("stop") or result.get("reason") == "provider_402_quota_stop":
        stop_reason = result["reason"]
for item in sessions:
    if item["session_date"] in drained_days and item["reason"] == "already_stored":
        item.update(result="fetched", reason="ran_from_earlier_queued_job", requests=None)
sessions += [{"session_date": day, "result": "skipped", "reason": "already_stored", "symbols": 0, "requests": 0}
             for day in stored_days]
sessions.sort(key=lambda item: item["session_date"], reverse=True)
report = {"sessions": sessions, "catch_up": plan_status}

if newest["status"] != "completed":
    extra = {k: newest[k] for k in ("detail", "requests_made", "intraday_status") if k in newest}
    done(newest["status"], newest["reason"], symbols=len(symbols), **extra, **report)
if stop_reason or late_failed:
    done("failed", stop_reason or "kbar_catch_up_session_failed", symbols=len(symbols), session_date=run_date, **report)
if plan_status.startswith(("plan_error", "plan_invalid")):
    done("failed", "kbar_catch_up_plan_unavailable", symbols=len(symbols), session_date=run_date, **report)
done("completed", "refreshed", session_date=run_date, symbols=len(symbols), enqueued=newest["enqueued"],
     ran=newest["ran"], intraday_status=newest["intraday_status"], **report)
