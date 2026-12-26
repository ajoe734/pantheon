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
TOLERANCE = Decimal("0.05")
OPEN = ("open", "investigating")  # incidents owner open_only used by cockpit health
PATHS = {
    "cockpit": "/bff/management/cockpit?view=overview",
    "fleet": "/bff/management/persona-fleet?purpose=trading&archived=exclude&page_size=200",
    "pulse": "/bff/management/trading-pulse",
    "ranking": "/bff/management/quarterly-ranking?page_size=200",
    "exposure": "/bff/management/portfolio-book/exposure",
    "strategies": "/bff/strategies?page_size=20",
    "personas": "/bff/personas?page_size=200",
    "incidents": "/bff/incidents?status=" + ",".join(OPEN) + "&page_size=200",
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
    public = rows(ranking["evidence_refs"], allow_empty=True)
    require(count(ranking["summary"]["evidence_ref_count"]) == len(public))
    for ref in public:
        label(ref["ref_id"])
    # Public quarter evidence can be empty. Each trading row must still
    # substantiate its ranking with visible (including telemetry) references.
    for item in rows(ranking["items"]):
        for ref in rows(item["evidence_refs"]):
            label(ref["ref_id"])


def incidents(pages):
    doc = pages["incidents"]
    require(doc["meta"]["surfaces"]["incidents"]["status"] == "ok")
    items = rows(doc["items"], allow_empty=True)
    complete_page(doc, items)
    unique_ids(items, "incident_id")
    require(all(row["status"] in OPEN for row in items))
    groups = rows(pages["cockpit"]["data"]["runtime_health"]["groups"])
    group, = [g for g in groups if g["group_id"] == "incident"]
    require(group["status"] in ("ok", "degraded"))
    require(count(group["details"]["open_incidents"]) == len(items))


def risk(pages):
    # Radar counts indicators, not incidents. Check its own population separately.
    doc = pages["risk"]
    require(doc["meta"]["surfaces"]["risk_radar"]["status"] in ("ok", "degraded"))
    items = rows(doc["data"]["items"])
    complete_page(doc, items)
    summary = doc["data"]["summary"]
    require(count(summary["indicator_count"]) == count(summary["returned_indicator_count"]) == len(items))
    states = buckets(summary["by_risk_state"])
    require(states == Counter(label(row["risk_state"]) for row in items))
    totals = (states["critical"], states["watch"] + states["elevated"], states["unknown"],
              states["ok"] + states["normal"])
    require(sum(totals) == len(items))
    for key, total in zip(("critical", "watch", "unknown", "ok"), totals):
        require(count(summary[key + "_count"]) == total)


CHECKS = (roster, pnl_currency, pnl, strategy_buckets, persona_buckets, ranking_evidence, incidents, risk)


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
    # The full directory can exceed 200 rows. Never reconcile a partial page.
    if name == "personas":
        seen = set()
        for _ in range(9):
            cursor = doc["page_info"]["next_page_token"]
            if not cursor:
                break
            require(label(cursor) not in seen)
            seen.add(cursor)
            more = read_page(url + "&" + urlencode({"page_token": cursor}), token, deadline)
            require(count(more["page_info"]["total"]) == doc["page_info"]["total"])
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
