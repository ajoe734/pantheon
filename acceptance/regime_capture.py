"""Read-only capture of the seven originals that acceptance/regime_hosted.py checks.

    python3 -I acceptance/regime_capture.py [--session D] [--tenant T] [--originals DIR] [--out DIR]

Only GETs are sent (plus persona_day's existing viewer dev-login exchange). It never calls evaluate,
training, approval or any write, and it judges nothing: run the checker on --out for a verdict.
A file that cannot be read whole is left out and listed with a fixed code; nothing is derived,
filtered down or filled in. A roster and run listings that name different jobs are both kept and
listed as runs.incomplete_roster. Stdout carries counts, hashes, versions and codes only.

Environment: ACCEPTANCE_BFF_URL, ACCEPTANCE_VIEWER_CLIENT_ID, ACCEPTANCE_VIEWER_CLIENT_SECRET;
optional ACCEPTANCE_REGISTRY_URL and ACCEPTANCE_REGISTRY_TOKEN (an existing Registry read identity).
--originals holds JSON that existing callers already saved, for what has no HTTP read interface.
--out must be new or empty; it receives raw records, so keep it off shared or uploaded paths.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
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
# The existing caller that already holds the data and could save it.
SAVERS = {
    "evaluations": "services/persona/persona_cycle_controller.py observe_regime (receives the response, keeps no receipt)",
    "strategies": "Registry owner: services/registry/regime/store.py RegimeStore.list_regimes",
    "roster": "services/persona/persona_cycle_controller.py registrar pass (report['jobs'])",
    "runs": "services/persona/persona_cycle_controller.py registrar pass (gateway cron.runs)",
}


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


def market_state(registry, session):
    body = read(registry, f"/api/registry/regime/market-state/{MARKET}/{quote(session, safe='')}",
                "registry_interface_unconfigured")
    need(isinstance(body, dict) and isinstance(body.get("market_states"), list), "invalid_payload")
    need(body["market_states"], "empty_sample")
    need(not any(body.get(k) for k in ("has_more", "hasMore", "truncated", "next_page_token")), "truncated")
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


def model_status(registry, tenant):
    """Per model family: approved, candidate, other, none_visible, or unknown when it cannot be read."""
    out = {}
    for axis in MODEL_AXES:
        for horizon in HORIZONS:
            family = f"regime-{MARKET.lower()}-{axis}-{horizon}"
            try:
                views = read(registry, f"/api/registry/strategies/{family}/entries", "unknown")
                need(isinstance(views, list), "invalid_payload")
                states = {v["entry"]["artifact_state"] for v in views if v["entry"]["owner_tenant"] == tenant}
                status = next((s for s in ("approved", "candidate") if s in states),
                              "other" if states else "none_visible")
            except (Missing, KeyError, TypeError):
                status = "unknown"
            out[f"{axis}/{horizon}"] = status
    return out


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


def evaluations(root, tenant):
    receipts = original(root, "evaluations")
    need(isinstance(receipts, list), "invalid_payload")
    need(receipts, "empty_sample")
    need(all(isinstance(r, dict) and r.get("request_id") and isinstance(r.get("response"), dict)
             and isinstance(r["response"].get("sets"), list) for r in receipts), "not_a_success_receipt")
    need(all(r.get("tenant_id") == tenant for r in receipts), "cross_tenant")
    return receipts


def strategies(root, tenant):
    rows = original(root, "strategies")
    need(isinstance(rows, list), "invalid_payload")
    need(rows, "empty_sample")
    need(all(isinstance(r, dict) and isinstance(r.get("record"), dict) and r.get("owner_tenant") for r in rows),
         "owner_tenant_missing")
    need(all(r["owner_tenant"] == tenant for r in rows), "cross_tenant")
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
    return chosen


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
        "evaluations": lambda: evaluations(originals, tenant),
        "strategies": lambda: strategies(originals, tenant),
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
    return {"report": "regime-capture-v1", "session": session, "tenant": tenant,
            "complete": not missing, "files": files, "counts": counts, "missing": sorted(missing),
            "model_status": model_status(registry, tenant), "versions": versions}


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
    args = parser.parse_args(argv)
    bff, registry = fetchers(os.environ)
    with tempfile.TemporaryDirectory() as scratch:
        report = capture(bff=bff, registry=registry, tenant=args.tenant, session=args.session,
                         out=args.out or scratch, originals=args.originals)
    print(json.dumps(report, sort_keys=True))
    return 0  # gaps are reported, not judged; regime_hosted gives the verdict


if __name__ == "__main__":
    sys.exit(main())
