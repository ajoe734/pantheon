"""tw-finmind-kbar-1m owner-path session run (non-blocking receipt)."""
import json, os, urllib.error, urllib.request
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
    sched = call("/api/source-ingest/active-universe/schedule", method="POST", payload={
        "members": [{"symbol": s, "tier": "core_universe", "market": "TW", "reason": "paper_active",
                     "metadata": {"mode": "paper", "status": "active"}} for s in symbols],
        "rules": [rule.to_dict()], "run_date": run_date, "enqueue": True,
    })
    enqueued = [i for i in (sched.get("enqueued") or sched.get("enqueued_items") or []) if isinstance(i, dict) and i.get("connector_id") == cid]
    if not enqueued:
        reasons = [str(s.get("reason")) for s in (sched.get("skipped") or []) if isinstance(s, dict) and s.get("connector_id") == cid]
        done("skipped", ",".join(reasons) or "kbar_not_enqueued", requests_made=0, symbols=len(symbols))
    ran = call("/api/source-ingest/run-scheduled", method="POST", limit=timeout, payload={
        "max_concurrency": 1, "force_connector_ids": [cid], "exclusive_connector_ids": [cid]})
    try:
        final = call(f"/api/source-ingest/connectors/{cid}")
    except Exception:  # noqa: BLE001
        final = {}
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace")[:300]
    reason = "provider_402_quota_stop" if exc.code == 402 else f"http_{exc.code}"
    done("failed", reason, detail=body)
except Exception as exc:  # noqa: BLE001 - non-blocking: every error is a receipt
    done("failed", f"kbar_run_error:{type(exc).__name__}")
bad = [f for f in (ran.get("failed") or []) if isinstance(f, dict) and f.get("connector_id") in (None, cid)]
bad += [r for r in (ran.get("ran") or []) if isinstance(r, dict) and r.get("connector_id") == cid
        and (r.get("error") or str(r.get("status") or r.get("outcome") or "").lower() in {"failed", "error", "dlq"})]
if bad:
    text = json.dumps(bad, default=str)
    errors = "; ".join(str(i.get("error")) for i in bad if isinstance(i, dict) and i.get("error"))
    detail = (errors + " | " if errors else "") + text
    done("failed", "provider_402_quota_stop" if "402" in text or "FinMindQuotaError" in text else "kbar_run_failed",
         detail=detail[:300], symbols=len(symbols))
intraday = ((final.get("state") or {}).get("intraday_outcome") or {}) if isinstance(final, dict) else {}
istatus = str(intraday.get("status") or "")
ran_mine = [r for r in (ran.get("ran") or []) if isinstance(r, dict) and r.get("connector_id") == cid]
if not ran_mine:
    reasons = [str(s.get("reason")) for s in (ran.get("skipped") or []) if isinstance(s, dict) and s.get("connector_id") == cid]
    done("skipped", ",".join(reasons) or "kbar_not_run", requests_made=0, symbols=len(symbols),
         intraday_status=istatus or None)
if istatus.lower() in {"failed", "error"}:
    ireason = str(intraday.get("reason") or "")
    detail = (ireason + " | " if ireason else "") + json.dumps(intraday, default=str)
    done("failed", "kbar_intraday_outcome_failed", detail=detail[:300],
         symbols=len(symbols), intraday_status=istatus)
done("completed", "refreshed", session_date=run_date, symbols=len(symbols), enqueued=len(enqueued),
     ran=len(ran_mine), intraday_status=istatus or None)
