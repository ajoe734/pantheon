#!/usr/bin/env python3
"""Read-only Management comparison. Only fixed labels and timings leave the process.

Run with ACCEPTANCE_BFF_URL and the stage's ACCEPTANCE_VIEWER_CLIENT_ID and
ACCEPTANCE_VIEWER_CLIENT_SECRET. The only POST is the existing viewer login.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import Future
from decimal import Decimal
from urllib.parse import urlencode

BUDGET = 12.0
WARN_AFTER = 5.0
MAX_BYTES = 8 * 1024 * 1024
MAX_PAGES = 10
TOLERANCE = Decimal("0.05")
OPEN = ("open", "investigating")  # incidents owner open_only used by cockpit health
RETIRED_RUNTIME_STATES = frozenset({
    "retired", "terminated", "stopped", "decommissioned",
    "superseded", "cancelled", "archived", "expired", "revoked",
})
PATHS = {
    "cockpit": "/bff/management/cockpit?view=overview",
    "fleet": "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=200",
    "pulse": "/bff/management/trading-pulse",
    "ranking": "/bff/management/quarterly-ranking?page_size=200",
    "exposure": "/bff/management/portfolio-book/exposure",
    "strategies": "/bff/strategies?page_size=20",
    "personas": "/bff/personas?page_size=200",
    # Only single-status filters reach the owner before its history limit.
    **{f"incidents_{status}": f"/bff/incidents?status={status}&page_size=200" for status in OPEN},
    "risk": "/bff/management/risk-radar?page_size=200",
}


def require(condition):
    if not condition:
        raise ValueError


def label(value):
    require(isinstance(value, str) and value.strip() and value == value.strip())
    return value


def count(value):
    require(type(value) is int and value >= 0)
    return value


def rows(value, *, allow_empty=False):
    require(isinstance(value, list) and (value or allow_empty) and all(isinstance(r, dict) for r in value))
    return value


def buckets(value):
    require(isinstance(value, dict) and value)
    return Counter({label(k): count(v) for k, v in value.items()})


def complete_page(doc, items):
    info = doc["page_info"]
    require(not info["next_page_token"] and count(info["total"]) == len(items))


def unique_ids(items, key="persona_id"):
    ids = {label(row[key]) for row in items}
    require(len(ids) == len(items))
    return ids


def roster(pages):
    today = pages["cockpit"]["data"]["today"]
    expected = unique_ids(rows(today["items"]))
    require(count(today["summary"]["persona_count"]) == len(expected))
    for name, field in (("fleet", "total_personas"), ("ranking", "persona_count")):
        doc = pages[name]
        items = rows(doc["data"]["items"])
        complete_page(doc, items)
        require(count(doc["data"]["summary"][field]) == len(items))
        ids = unique_ids(items)
        if name == "fleet":
            # Older trading records can be unclassified. The directory's test
            # scope also covers baseline provenance absent from fleet metadata.
            require(all(r["persona_purpose"] == "trading" and r["archived"] is False
                        and r["data_scope"] in ("regular", "unknown", "test") for r in items))
            tests = {r["id"] for r in rows(pages["personas"]["items"]) if r["listScope"] == "test"}
            ids -= tests | {r["persona_id"] for r in items if r["data_scope"] == "test"}
        require(ids == expected)
    pulse = pages["pulse"]["data"]
    runtimes = rows(pulse["runtime_rows"])
    scope = pulse["summary"]["operator_scope"]
    require(scope["status"] == "verified" and count(scope["persona_count"]) == len(expected))
    require(count(scope["runtime_count"]) == count(pulse["summary"]["runtime_count"]) == len(runtimes))
    unique_ids(runtimes, "runtime_id")
    # Multiple serving runtimes may legitimately belong to one persona.
    require({label(r["persona_id"]) for r in runtimes} == expected)


def money(value):
    require(type(value) in (int, float, Decimal))
    number = Decimal(str(value))
    require(number.is_finite())
    return number


def pnl_currency(pages):
    capital = pages["cockpit"]["data"]["portfolio_book_summary"]
    pulse = pages["pulse"]["data"]
    summary = pulse["summary"]
    exposure = pages["exposure"]["data"]["summary"]
    require(capital["currency"] == summary["pnl_currency"] == "TWD")
    currencies = [exposure[k] for k in ("currency", "pnl_currency") if k in exposure]
    require(currencies and all(c == "TWD" for c in currencies))
    for row in rows(pulse["runtime_rows"]):
        require(row["pnl_currency"] == "TWD")


def pnl(pages):
    capital = pages["cockpit"]["data"]["portfolio_book_summary"]
    pulse = pages["pulse"]["data"]
    summary = pulse["summary"]
    exposure = pages["exposure"]["data"]["summary"]
    runtime_total = Decimal(0)
    for row in rows(pulse["runtime_rows"]):
        runtime_total += money(row["telemetry_summary"]["metrics"]["pnl"])
    values = [money(x["total_pnl"]) for x in (capital, summary, exposure)]
    values.append(runtime_total)
    require(max(values) - min(values) <= TOLERANCE)


def strategy_buckets(pages):
    doc = pages["strategies"]
    counts = buckets(doc["meta"]["visible_state_counts"])
    # The unfiltered Registry page excludes retired families, the facets include them.
    total = count(doc["page_info"]["total"])
    require("retired" in counts and total == sum(counts.values()) - counts["retired"])
    if doc["meta"].get("state_counts") is not None:
        require(counts <= buckets(doc["meta"]["state_counts"]))
    observed = Counter(label(row["state"]) for row in rows(doc["items"]))
    require(not observed["retired"] and observed <= counts)
    require(sum(observed.values()) == min(20, total))


def persona_buckets(pages):
    doc = pages["personas"]
    people = rows(doc["items"])
    complete_page(doc, people)
    unique_ids(people, "id")
    info = doc["page_info"]
    require(count(info["canonical_total"]) == count(info["filtered_total"]) == len(people))
    # /personas supplies projected states, not a precomputed status histogram.
    states = Counter(label(row["state"]) for row in people)
    for row in people:
        scope = label(row["listScope"])
        require(scope in {"current", "retired", "test", "research"})
        if scope != "test":  # test provenance takes precedence even after retirement
            require((scope == "retired") == (row["state"] == "retired"))
    fleet = pages["fleet"]["data"]
    trading = {r["id"] for r in people if r["personaPurpose"] == "trading" and r["state"] != "retired"}
    require(unique_ids(rows(fleet["items"])) == trading)
    population = fleet["summary"]["population"]
    require(count(population["authorized_total"]) == len(people))
    require(count(population["archived_total"]) == states["retired"])
    require(count(population["active_total"]) == len(people) - states["retired"])
    require(buckets(population["by_purpose"]) == Counter(label(r["personaPurpose"]) for r in people))
    require(buckets(fleet["summary"]["by_lifecycle_state"]) ==
            Counter(label(r["state"]) for r in rows(fleet["items"])))


def ranking_evidence(pages):
    ranking = pages["ranking"]["data"]
    summary = ranking["summary"]
    public = rows(ranking["evidence_refs"], allow_empty=True)
    require(count(summary["evidence_ref_count"]) == len(public))
    for ref in public:
        label(ref["ref_id"])
    # Public quarter evidence can be empty. Each trading row must substantiate
    # its ranking with visible references, except an unranked row in a new
    # quarter whose metrics report missing_quarter_series and null pnl.
    ranked_rows_absent = True
    for item in rows(ranking["items"]):
        unranked = "rank" in item and item["rank"] is None
        if not unranked:
            ranked_rows_absent = False
        refs = rows(item["evidence_refs"], allow_empty=True)
        if refs:
            for ref in refs:
                label(ref["ref_id"])
        else:
            require(unranked)
            metrics = item["metrics"]
            require(
                isinstance(metrics, dict)
                and metrics["pnl"] is None
                and metrics["pnl_return_reason"] == "missing_quarter_series"
            )
    if ranked_rows_absent:
        require(count(summary["ranked_count"]) == 0 and summary["top_persona_id"] is None)


def incidents(pages):
    combined = []
    for status in OPEN:
        doc = pages[f"incidents_{status}"]
        require(doc["meta"]["surfaces"]["incidents"]["status"] == "ok")
        items = rows(doc["items"], allow_empty=True)
        complete_page(doc, items)
        require(all(row["status"] == status for row in items))
        combined.extend(items)
    unique_ids(combined, "incident_id")
    groups = rows(pages["cockpit"]["data"]["runtime_health"]["groups"])
    group, = [g for g in groups if g["group_id"] == "incident"]
    require(group["status"] in ("ok", "degraded"))
    require(count(group["details"]["open_incidents"]) == len(combined))


def risk_page(doc):
    require(doc["meta"]["surfaces"]["risk_radar"]["status"] in ("ok", "degraded"))
    items = rows(doc["data"]["items"])
    summary = doc["data"]["summary"]
    require(count(summary["returned_indicator_count"]) == len(items))
    total = count(doc["page_info"]["total"])
    require(count(summary["indicator_count"]) == total)
    states = buckets(summary["by_risk_state"])
    totals = (states["critical"], states["watch"] + states["elevated"], states["unknown"],
              states["ok"] + states["normal"])
    require(sum(totals) == total)
    for key, expected in zip(("critical", "watch", "unknown", "ok"), totals):
        require(count(summary[key + "_count"]) == expected)
    return states


def risk(pages):
    doc = pages["risk"]
    states = risk_page(doc)
    items = doc["data"]["items"]
    complete_page(doc, items)
    unique_ids(items, "id")
    require(states == Counter(label(row["risk_state"]) for row in items))


def fleet_runtime_bindings(pages):
    today_items = rows(pages["cockpit"]["data"]["today"]["items"])
    active_cockpit_ids = {
        label(item["persona_id"])
        for item in today_items
        if str(item.get("runtime_status") or "").strip().lower() not in RETIRED_RUNTIME_STATES
    }
    fleet_by_id = {
        label(row["persona_id"]): row
        for row in rows(pages["fleet"]["data"]["items"])
    }
    for persona_id in active_cockpit_ids:
        binding = fleet_by_id[persona_id].get("runtime_binding")
        if binding is None:
            continue
        require(isinstance(binding, dict))
        state = binding.get("state")
        if state is None:
            continue
        require(label(state).lower() != "retired")


CHECKS = (roster, fleet_runtime_bindings, pnl_currency, pnl, strategy_buckets, persona_buckets, ranking_evidence, incidents, risk)


def validate(pages):
    failures = []
    for check in CHECKS:
        try:
            check(pages)
        except (LookupError, TypeError, ValueError, ArithmeticError, AttributeError):
            failures.append(check.__name__)
    return failures


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_page(url, token, deadline):
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    with urllib.request.build_opener(NoRedirect).open(request, timeout=remaining) as response:
        require(response.status == 200)
        raw = response.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES)
    doc = json.loads(raw, parse_float=Decimal)
    require(isinstance(doc, dict))
    return doc


def fetch(name, base, token, deadline):
    url = base + PATHS[name]
    doc = read_page(url, token, deadline)
    if name not in ("personas", "risk"):
        return doc
    seen = set()
    states = risk_page(doc) if name == "risk" else None
    while (cursor := doc["page_info"]["next_page_token"]) is not None:
        require(len(seen) < MAX_PAGES - 1 and label(cursor) not in seen)
        seen.add(cursor)
        more = read_page(url + "&" + urlencode({"page_token": cursor}), token, deadline)
        require(count(more["page_info"]["total"]) == doc["page_info"]["total"])
        if name == "risk":
            # Only returned_indicator_count is page-local. Validate it before merging.
            require(risk_page(more) == states)
            doc["data"]["items"].extend(more["data"]["items"])
            doc["data"]["summary"]["returned_indicator_count"] += more["data"]["summary"]["returned_indicator_count"]
        else:
            doc["items"].extend(rows(more["items"]))
        doc["page_info"]["next_page_token"] = more["page_info"]["next_page_token"]
    return doc


def start_read(fn, *args):
    # A socket timeout alone cannot bound DNS or a trickling response. Daemon
    # readers let the one-shot CLI return at the shared wall-clock deadline.
    future = Future()
    started = time.monotonic()

    def read():
        try:
            result, reason = fn(*args), None
        except TimeoutError:
            result, reason = None, "timeout"
        except urllib.error.HTTPError as exc:
            exc.close()
            result, reason = None, "http_error"
        except urllib.error.URLError as exc:
            result, reason = None, "timeout" if isinstance(exc.reason, TimeoutError) else "read_failed"
        except Exception:
            result, reason = None, "read_failed"
        future.set_result((result, reason, time.monotonic() - started))

    threading.Thread(target=read, daemon=True).start()
    return future, started


def run_probe(base, env, minter):
    started = time.monotonic()
    deadline = started + BUDGET
    failures, warnings, seconds = [], [], {}

    def collect(name, job):
        future, begin = job
        try:
            result, reason, elapsed = future.result(timeout=max(0, deadline - time.monotonic()))
        except TimeoutError:
            result, reason, elapsed = None, "timeout", time.monotonic() - begin
        if begin + elapsed > deadline:
            result, reason = None, "timeout"
        seconds[name] = round(elapsed, 4)
        if elapsed > WARN_AFTER:
            warnings.append(name)
        if reason:
            failures.append(name + "." + reason)
        return result

    client = env.get("ACCEPTANCE_VIEWER_CLIENT_ID", "").strip()
    secret = env.get("ACCEPTANCE_VIEWER_CLIENT_SECRET", "").strip()
    if not base or not client or not secret:
        return {"status": "skipped", "failures": ["viewer_config_missing"], "warnings": [], "seconds": {}}
    token = collect("login", start_read(minter, base, client, secret))
    if token:
        jobs = {key: start_read(fetch, key, base.rstrip("/"), token, deadline) for key in PATHS}
        pages = {key: collect(key, job) for key, job in jobs.items()}
        failures.extend(validate(pages))
    elif not failures:
        failures.append("login.failed")
    return {"status": "failed" if failures else "passed", "failures": failures,
            "warnings": warnings, "seconds": seconds}


def main():
    try:
        if __package__:
            from .dev_acceptance_stage import mint_viewer_token
        else:
            from dev_acceptance_stage import mint_viewer_token
        report = run_probe(os.environ.get("ACCEPTANCE_BFF_URL"), os.environ, mint_viewer_token)
    except Exception:
        report = {"status": "failed", "failures": ["probe_internal_error"]}
    print(json.dumps(report))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
