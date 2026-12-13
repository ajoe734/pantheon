"""tw-finmind-kbar-1m post-close gate (moved out of deploy_nonprod_vm.sh to keep remote.sh small)."""
import json, os
from datetime import datetime, time, timedelta, timezone

from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

tz = timezone(timedelta(hours=8))
pinned = os.environ.get("PANTHEON_REFRESH_PREFLIGHT_NOW", "").strip()
now_u = datetime.fromisoformat(pinned.replace("Z", "+00:00")) if pinned else datetime.now(timezone.utc)
now_t = now_u.astimezone(tz)
base = {"connector_id": "tw-finmind-kbar-1m", "dataset": "tw_price_1m", "taipei_date": str(now_t.date()), "checked_at": now_u.isoformat()}


def emit(status, **kw):
    print(json.dumps({"status": status, **base, **kw}, sort_keys=True))
    raise SystemExit(0)


if now_t.weekday() >= 5:
    emit("skipped", reason="weekend")
evidence = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=str(now_t.date()))
if evidence is None:
    emit("skipped", reason="calendar_unavailable")
if str(now_t.date()) in (evidence.get("holidays") or {}):
    emit("skipped", reason="holiday")
if now_t.time() < time(15, 50):
    emit("skipped", reason="not_yet_published_before_1550_taipei")
utc_minutes = now_u.astimezone(timezone.utc).hour * 60 + now_u.astimezone(timezone.utc).minute
for window_minutes in (11 * 60 + 30, 13 * 60 + 30):
    if window_minutes - 25 <= utc_minutes < window_minutes:
        emit("skipped", reason="broker_window_imminent")
emit("proceed", session_date=str(now_t.date()))
