"""Read-only capture of the seven originals that acceptance/regime_hosted.py checks.

    python3 -I acceptance/regime_capture.py [--session D] [--tenant T] [--originals DIR] [--out DIR]
    python3 -I acceptance/regime_capture.py --print-strategy-export   (see acceptance/README.md)

Only GETs are sent (plus persona_day's existing viewer dev-login exchange). It never calls evaluate,
training, approval or any write, and it judges nothing: run the checker on --out for a verdict.
A file that cannot be read whole is left out and listed with a fixed code; nothing is derived,
filtered down or filled in. Files that were read whole but do not cover each other, or lack a model
report or approval, are kept and listed under missing. Stdout carries counts, hashes, versions and
fixed codes only.

Environment: ACCEPTANCE_BFF_URL, ACCEPTANCE_VIEWER_CLIENT_ID, ACCEPTANCE_VIEWER_CLIENT_SECRET;
optional ACCEPTANCE_REGISTRY_URL and ACCEPTANCE_REGISTRY_TOKEN (an existing Registry read identity).
--originals holds JSON for what has no HTTP read interface: the persona controller's saved
evaluations/roster/runs and the Registry owner's strategies.json export.
--out must be new or empty; it receives raw records, so keep it off shared or uploaded paths.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # python -I drops the script's repo root

from acceptance import persona_day  # noqa: E402
from services.registry.regime.evaluator import HORIZONS, MARKET, MODEL_AXES  # noqa: E402

MAX_PAGES = 200
# Where each file comes from. "originals" files have no HTTP read interface.
SOURCES = {
    "models": "Registry GET /api/registry/entries/{registry_id} for the ids in the market state",
    "market": "Registry GET /api/registry/regime/market-state/TW/{session}",
    "evaluations": "originals: saved success receipts of POST /api/registry/regime/evaluate",
    "strategies": "originals: RegimeStore.list_regimes rows (public /regime/states drops owner_tenant)",
    "roster": "personas: BFF GET /bff/personas; jobs: originals (the BFF has no cron reader)",
    "runs": "originals: full cron.runs listing per job (the BFF has no cron reader)",
    "packets": "BFF GET /bff/ooda/packets, all pages",
}
# Who holds each original. RegimeOriginals files sit in the persona container under
# /data/bff/regime_originals/<tenant>/<Taipei day>/.
SAVERS = {
    "evaluations": "persona container: RegimeOriginals evaluations.json (persona_cycle_controller.py observe_regime)",
    "strategies": "Registry owner: regime_capture.py --print-strategy-export, run inside the registry container",
    "roster": "persona container: RegimeOriginals roster.json (registrar pass)",
    "runs": "persona container: RegimeOriginals runs.json (registrar pass, gateway cron.runs)",
}
# Run inside the registry container with TENANT SESSION as arguments; stdout is strategies.json.
# It uses that service's own store settings, a read-only Postgres session and no schema bootstrap.
# Rows of other tenants are not copied; builtin and ownerless rows are, so that capture reports them.
STRATEGY_EXPORT = """\
import json, os, sys
os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"
from services.registry import pg_store
from services.registry.models import BUILTIN_TENANT
from services.registry.regime.store import RegimeStore

tenant, session = sys.argv[1:3]
if pg_store._registry_backend() != "postgres":
    sys.exit("registry_store_not_durable")
try:
    store = RegimeStore.postgres(pg_store._registry_dsn(), bootstrap=False)
    rows = store.list_regimes(session=session, market="TW")
except Exception:
    sys.exit("registry_read_failed")
json.dump([r for r in rows if r.get("owner_tenant") in (tenant, BUILTIN_TENANT, None, "")], sys.stdout)
"""


class Missing(Exception):
    """Carries only a fixed code."""


def need(condition, code):
    if not condition:
        raise Missing(code)


def read(fetch, path, unavailable):
    need(fetch is not None, unavailable)
    try:
        return fetch(path)
    except persona_day.ProbeHttpError as exc:
        status = str(exc).rsplit(":", 1)[-1]
        raise Missing({"401": "permission_denied", "403": "permission_denied",
                       "404": "not_found"}.get(status, "read_failed")) from None
    except Exception:
        raise Missing("read_failed") from None


def pages(fetch, path, unavailable):
    """Every row of a BFF listing, or nothing."""
    rows, token, seen = [], None, set()
    for _ in range(MAX_PAGES):
        body = read(fetch, path + ("" if token is None else "&page_token=" + quote(token, safe="")), unavailable)
        need(isinstance(body, dict) and isinstance(body.get("items"), list)
             and isinstance(body.get("page_info"), dict), "invalid_payload")
        need(all(isinstance(r, dict) for r in body["items"]), "invalid_payload")
        need(not (body.get("meta") or {}).get("redacted_evidence_count"), "redacted")
        rows += body["items"]
        token = body["page_info"].get("next_page_token")
        if not token:
            total = body["page_info"].get("total")
            need(total is None or total == len(rows), "truncated")
            return rows
        token = str(token)
        need(token not in seen, "truncated")
        seen.add(token)
    raise Missing("truncated")


def original(root, name):
    need(root is not None, "no_read_interface")
    path = Path(root) / (name + ".json")
    need(path.is_file(), "no_existing_original")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise Missing("unreadable") from None


def unique(values):
    values = list(values)
    need(all(isinstance(v, str) and v for v in values), "invalid_payload")
    need(len(set(values)) == len(values), "duplicate_row")


def market_state(registry, session):
    body = read(registry, f"/api/registry/regime/market-state/{MARKET}/{quote(session, safe='')}",
                "registry_interface_unconfigured")
    need(isinstance(body, dict) and isinstance(body.get("market_states"), list), "invalid_payload")
    need(body["market_states"], "empty_sample")
    need(not any(body.get(k) for k in ("has_more", "hasMore", "truncated", "next_page_token")), "truncated")
    need(body.get("market") == MARKET and body.get("session") == session
         and all(isinstance(s, dict) and s.get("market") == MARKET and s.get("session") == session
                 for s in body["market_states"]), "wrong_session")
    return body


def models(registry, market, tenant):
    need(registry is not None, "registry_interface_unconfigured")
    need(market is not None, "market_unavailable")
    try:
        ids = sorted({m["registry_id"] for state in market["market_states"] for m in state["models"].values()})
    except (KeyError, TypeError, AttributeError):
        raise Missing("invalid_payload") from None
    need(ids, "empty_sample")
    entries = []
    for rid in ids:
        view = read(registry, "/api/registry/entries/" + quote(str(rid), safe=""), "registry_interface_unconfigured")
        need(isinstance(view, dict) and isinstance(view.get("entry"), dict), "invalid_payload")
        need(view["entry"].get("owner_tenant") == tenant, "cross_tenant")
        entries.append(view["entry"])
    return entries


def code_or_none(value):
    """Registry text reaches the report only when it has the shape of a fixed code."""
    return value if isinstance(value, str) and re.fullmatch("[a-z0-9_]{1,64}", value) else None


def reason_code(value):
    """The reason shapes of services/research/regime/validation.py; exception text is cut to its prefix."""
    if not isinstance(value, str):
        return None
    if value == "validation_passed":
        return value
    gate = "(?:history|refits|switches_per_year|expected_duration_sessions|label_stability)"
    if re.fullmatch(f"gates_failed:{gate}(?:,{gate})*", value):
        return value
    short = re.match("history_short:[0-9]{1,9}<[0-9]{1,9}", value)
    if short:
        rest = value[short.end():]
        if not rest:
            return value
        return short.group() + ";final_fit_failed" if rest.startswith(";final_fit_failed:") else None
    prefix, separator, _ = value.partition(":")
    known = ("axis_unavailable", "fit_failed", "cadence_invalid", "final_fit_failed")
    return prefix if separator and prefix in known else None


def whole(value):
    """A positive whole number as int (the research report writes some as floats), else None."""
    if type(value) is float and value.is_integer():
        value = int(value)
    return value if type(value) is int and value > 0 else None


def validation_summary(entry):
    """Measured history depth and the validation outcome one stored entry records; None where it has none."""
    summary = entry.get("evaluation_summary")
    report = summary.get("validation") if isinstance(summary, dict) else None
    report = report if isinstance(report, dict) else {}
    gates = report.get("gates")
    history = gates.get("history") if isinstance(gates, dict) else None
    depth = history.get("value") if isinstance(history, dict) else None
    if depth is None:  # too little history runs no gates; the report still counts its frame rows
        protocol = report.get("protocol")
        rows = whole(report.get("sessions"))
        cadence = whole(protocol.get("cadence_sessions")) if isinstance(protocol, dict) else None
        depth = rows * cadence if rows and cadence else None
    return {"artifact_state": code_or_none(entry.get("artifact_state")),
            "validation_status": code_or_none(report.get("status")),
            "reason": reason_code(report.get("reason")),
            "history_sessions": whole(depth)}


def model_status(registry, tenant):
    """Per model family: (status, validation summaries). Status is approved, candidate, other,
    none_visible, or unknown when it cannot be read."""
    out, history = {}, {}
    for axis in MODEL_AXES:
        for horizon in HORIZONS:
            family = f"regime-{MARKET.lower()}-{axis}-{horizon}"
            try:
                views = read(registry, f"/api/registry/strategies/{family}/entries", "unknown")
                need(isinstance(views, list), "invalid_payload")
                owned = [v["entry"] for v in views if v["entry"]["owner_tenant"] == tenant]
                states = {e["artifact_state"] for e in owned}
                if owned:
                    history[f"{axis}/{horizon}"] = [validation_summary(e) for e in owned]
                status = next((s for s in ("approved", "candidate") if s in states),
                              "other" if states else "none_visible")
            except (Missing, KeyError, TypeError):
                status = "unknown"
            out[f"{axis}/{horizon}"] = status
    return out, history


def model_gaps(entries):
    """What a stored model entry must carry before the checker can read it."""
    gaps = set()
    for entry in entries:
        summary = validation_summary(entry)
        meta = entry.get("metadata")
        if summary["validation_status"] is None or summary["history_sessions"] is None:
            gaps.add("models.validation_report_missing")
        if not (isinstance(meta, dict) and meta.get("model_version") and entry.get("version")):
            gaps.add("models.model_version_missing")
        if not all(entry.get(k) for k in ("approval_decision_id", "approver", "approved_at", "approval_evidence")):
            gaps.add("models.approval_missing")
    return gaps


def personas(bff, tenant):
    """The daily-cycle owner personas, chosen by persona_day's own controller rule."""
    rows = pages(bff, "/bff/personas?page_size=200", "bff_unavailable")
    need(all((r.get("tenant_id") or r.get("tenantId")) in (None, "", tenant) for r in rows), "cross_tenant")
    judged, _ = persona_day.partition_personas(rows)
    need(judged, "empty_sample")
    return [{**r, "persona_id": r.get("persona_id") or r.get("id"), "tenant_id": tenant,
             "lifecycle_state": r.get("owner_lifecycle_state") or r.get("ownerLifecycleState")} for r in judged]


def roster(bff, root, tenant, counts):
    eligible = personas(bff, tenant)
    counts["eligible_personas"] = len(eligible)
    saved = original(root, "roster")
    need(isinstance(saved, dict) and isinstance(saved.get("jobs"), dict), "invalid_payload")
    need(saved["jobs"], "empty_sample")
    return {"personas": eligible, "jobs": saved["jobs"]}


def runs(root):
    listings = original(root, "runs")
    need(isinstance(listings, dict) and all(isinstance(v, dict) and isinstance(v.get("entries"), list)
                                            for v in listings.values()), "invalid_payload")
    need(listings, "empty_sample")
    need(all(v.get("hasMore") is False and not v.get("has_more") and not v.get("truncated")
             and v.get("offset", 0) == 0 and v.get("total") == len(v["entries"]) for v in listings.values()),
         "truncated")
    return listings


def roster_covers_runs(roster, listings):
    """The roster contract of regime_hosted.natural_runs: one distinct job per persona, one listing per job."""
    ids = [p["persona_id"] for p in roster["personas"]]
    jobs = roster["jobs"]
    mapped = list(jobs.values())
    if not all(isinstance(v, str) and v for v in ids + mapped):
        return False
    return (len(ids) == len(jobs) == len(set(mapped)) and set(ids) == set(jobs)
            and set(listings) == set(mapped))


def evaluations(root, tenant, session):
    receipts = original(root, "evaluations")
    need(isinstance(receipts, list), "invalid_payload")
    need(receipts, "empty_sample")
    need(all(isinstance(r, dict) and r.get("request_id") and isinstance(r.get("response"), dict)
             and isinstance(r["response"].get("sets"), list) for r in receipts), "not_a_success_receipt")
    need(all(r.get("tenant_id") == tenant for r in receipts), "cross_tenant")
    need(all(r["response"].get("market") == MARKET and r["response"].get("session") == session
             for r in receipts), "wrong_session")
    unique(r["request_id"] for r in receipts)
    return receipts


def strategies(root, tenant, session):
    rows = original(root, "strategies")
    need(isinstance(rows, list), "invalid_payload")
    need(rows, "empty_sample")
    need(all(isinstance(r, dict) and isinstance(r.get("record"), dict) and r.get("owner_tenant") for r in rows),
         "owner_tenant_missing")
    need(all(r["owner_tenant"] == tenant for r in rows), "cross_tenant")
    need(all(r.get("market") == MARKET and r.get("session") == session for r in rows), "wrong_session")
    unique(r["record"].get("regime_id") for r in rows)
    return rows


def packets(bff, tenant, session):
    """Every persona packet of the Taipei day, referenced or not."""
    chosen = []
    for packet in pages(bff, "/bff/ooda/packets?page_size=200", "bff_unavailable"):
        if "persona_cycle" not in packet:
            continue
        ms = (packet.get("producer") or {}).get("cron_run_at_ms")
        need(type(ms) is int, "invalid_payload")
        day = (datetime.fromtimestamp(ms / 1000, timezone.utc) + timedelta(hours=8)).date().isoformat()
        if day == session:
            need(packet.get("tenant_id") == tenant, "cross_tenant")
            chosen.append(packet)
    need(chosen, "empty_sample")
    unique(p.get("packet_id") for p in chosen)
    return chosen


def missing_strategy_rows(receipts, rows):
    """True when a saved receipt names a new strategy record that the exported rows do not hold."""
    named = set()
    for receipt in receipts:
        for result in receipt["response"]["sets"]:
            if isinstance(result, dict) and result.get("model_status") == "approved":
                new = result.get("new_regime_ids")
                named.update(i for i in (new if isinstance(new, list) else []) if isinstance(i, str))
    return not named <= {row["record"]["regime_id"] for row in rows}


def capture(*, bff, registry, tenant, session, out, originals=None):
    """``bff`` and ``registry`` perform a GET of a path and return JSON, or are None."""
    out = Path(out)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("out_not_empty")  # a stale file would be judged as part of this capture
    data, files, counts = {}, {}, {}
    steps = {
        "market": lambda: market_state(registry, session),
        "models": lambda: models(registry, data.get("market"), tenant),
        "evaluations": lambda: evaluations(originals, tenant, session),
        "strategies": lambda: strategies(originals, tenant, session),
        "roster": lambda: roster(bff, originals, tenant, counts),
        "runs": lambda: runs(originals),
        "packets": lambda: packets(bff, tenant, session),
    }
    for name, step in steps.items():
        files[name] = {"source": SOURCES[name]}
        try:
            value = data[name] = step()
        except Missing as exc:
            files[name].update(status="missing", code=str(exc))
            if name in SAVERS:
                files[name]["can_be_saved_by"] = SAVERS[name]
            continue
        raw = json.dumps(value, sort_keys=True).encode()
        (out / (name + ".json")).write_bytes(raw)
        rows = {"market": "market_states", "roster": "personas"}.get(name)
        files[name].update(status="captured", count=len(value[rows] if rows else value),
                           sha256=hashlib.sha256(raw).hexdigest())
    versions = {
        "model_set_versions": sorted({str(s.get("model_set_version")) for s in data.get("market", {}).get(
            "market_states", []) if isinstance(s, dict)}),
        "models": sorted(str(e.get("version")) for e in data.get("models", [])),
    }
    missing = [f"{n}.{f['code']}" for n, f in files.items() if f["status"] == "missing"]
    if "roster" in data and "runs" in data and not roster_covers_runs(data["roster"], data["runs"]):
        missing.append("runs.incomplete_roster")
    if "evaluations" in data and len(data["evaluations"]) < 2:
        missing.append("evaluations.two_receipts_required")
    if "evaluations" in data and "strategies" in data and missing_strategy_rows(data["evaluations"],
                                                                                data["strategies"]):
        missing.append("strategies.rows_missing")
    statuses, history = model_status(registry, tenant)
    if "approved" not in statuses.values() and "unknown" not in statuses.values():
        missing.append("models.no_approved_model")
    missing += model_gaps(data.get("models", []))
    return {"report": "regime-capture-v1", "session": session, "tenant": tenant,
            "complete": not missing, "files": files, "counts": counts, "missing": sorted(missing),
            "model_status": statuses, "model_history": history, "versions": versions}


def fetchers(env):
    """GET callables for the configured identities; a failed login leaves the BFF unread."""
    bff = registry = None
    base = env.get("ACCEPTANCE_BFF_URL", "").strip()
    client_id = env.get("ACCEPTANCE_VIEWER_CLIENT_ID", "").strip()
    secret = env.get("ACCEPTANCE_VIEWER_CLIENT_SECRET", "")
    if base and client_id and secret:
        try:
            token = persona_day._login(base, client_id, secret)
            bff = lambda path: persona_day._get(base, path, token)  # noqa: E731
        except persona_day.ProbeHttpError:
            pass
    registry_url = env.get("ACCEPTANCE_REGISTRY_URL", "").strip()
    registry_token = env.get("ACCEPTANCE_REGISTRY_TOKEN", "").strip()
    if registry_url and registry_token:
        registry = lambda path: persona_day._get(registry_url, path, registry_token)  # noqa: E731
    return bff, registry


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--session", default=persona_day.cycle_day(datetime.now(timezone.utc)))
    parser.add_argument("--tenant", default=os.environ.get("ACCEPTANCE_TENANT_ID") or "tenant-dev")
    parser.add_argument("--originals")
    parser.add_argument("--out", help="keep the captured originals here; default: discarded on exit")
    parser.add_argument("--print-strategy-export", action="store_true",
                        help="print the read-only strategies.json export script and exit")
    args = parser.parse_args(argv)
    if args.print_strategy_export:
        print(STRATEGY_EXPORT, end="")
        return 0
    bff, registry = fetchers(os.environ)
    with tempfile.TemporaryDirectory() as scratch:
        report = capture(bff=bff, registry=registry, tenant=args.tenant, session=args.session,
                         out=args.out or scratch, originals=args.originals)
    print(json.dumps(report, sort_keys=True))
    return 0  # gaps are reported, not judged; regime_hosted gives the verdict


if __name__ == "__main__":
    sys.exit(main())
