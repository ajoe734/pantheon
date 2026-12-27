#!/usr/bin/env python3
"""Check a de-identified, single-window research and Alpha export offline.

Use --snapshot FILE --tenant-id ALIAS. See the DEV-3 evidence manifest for
the capture contract. Only counts and field/row locations leave the verifier.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path


class Invalid(ValueError):
    """A structural failure. Messages contain only verifier-owned labels."""


def require(ok, where):
    if not ok:
        raise Invalid(where)


def identifier(value, where):
    require(isinstance(value, str) and value and value == value.strip(), where)
    return value


def rows(value, where):
    require(isinstance(value, list) and all(isinstance(r, dict) for r in value), where)
    return value


def number(value, where):
    require(type(value) is int and value >= 0, where)
    return value


def timestamp(value, where):
    require(isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value
    ), where)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def same(a, b):
    # JSON booleans must never satisfy numeric counters or vice versa.
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def tenant_stamp(*records, where="tenant_id"):
    require(all(isinstance(row, dict) for row in records), "tenant_record")
    stamps = {
        identifier(row[key], where)
        for row in records
        for key in ("tenant_id", "tenantId")
        if row.get(key) is not None
    }
    require(len(stamps) <= 1, "conflicting_tenant")
    return next(iter(stamps), None)


def resolve_run_owners(runs, task_owners, tenant, excluded_unscoped_count=None):
    present_unscoped = sum(1 for owner in task_owners.values() if owner is None)
    budget = 0 if excluded_unscoped_count is None else number(
        excluded_unscoped_count, "tasks.excluded_unscoped_count"
    )
    absent_parents = set()
    resolved = []
    for i, run in enumerate(runs):
        loc = f"runs[{i}]"
        tid = identifier(run["task_id"], f"{loc}.task_id")
        parts = [run]
        for key in ("parameters", "metadata"):
            value = run.get(key)
            if value is not None:
                require(isinstance(value, dict), f"{loc}.{key}")
                parts.append(value)
        stamp = tenant_stamp(*parts, where=f"{loc}.tenant_id")
        if tid in task_owners:
            parent_owner = task_owners[tid]
            if parent_owner is not None:
                require(stamp in (None, parent_owner), f"{loc}.ownership")
                resolved.append(parent_owner)
            else:
                require(stamp == tenant, f"{loc}.ownership")
                resolved.append(tenant)
        else:
            if stamp is None:
                require(False, f"{loc}.unknown_task")
            require(stamp == tenant, f"{loc}.ownership")
            absent_parents.add(tid)
            require(present_unscoped + len(absent_parents) <= budget, f"{loc}.unknown_task")
            resolved.append(tenant)
    return resolved


def index_by(records, key, where, *, owner_ids=False):
    result = {}
    for i, row in enumerate(rows(records, where)):
        loc = f"{where}[{i}].{key}"
        if owner_ids and key not in row:
            row = {**row, key: row.get("id")}
        value = identifier(row.get(key), loc)
        if owner_ids and "id" in row:
            require(row["id"] == value, loc + ".conflicting_id")
        require(value not in result, loc + ".duplicate")
        result[value] = row
    return result


def lineage_ids(task, latest):
    for row in (latest, task):
        for container in (row, row.get("metadata") or {}):
            lineage = container.get("dataset_lineage")
            if isinstance(lineage, dict):
                ids = lineage.get("persona_ids")
                if ids is None:
                    ids = [lineage["persona_id"]] if lineage.get("persona_id") else []
                require(isinstance(ids, list), "persona_ids")
                return [identifier(pid, "persona_id") for pid in ids]
    return []


def hidden(task, runs, personas):
    """Recount the default research view from owner facts, before pagination."""
    latest = runs[-1] if runs else {}
    scopes = (task.get("data_scope"), task["constraints"].get("data_scope"),
              latest.get("data_scope"), (latest.get("parameters") or {}).get("data_scope"))
    if (task.get("title") or "").strip().upper().startswith("ACCEPTANCE TEST") or any(
        (s or "").strip().lower() in ("test", "acceptance", "synthetic") for s in scopes
    ):
        return True
    if any((latest.get(k) or "").strip().lower() in ("manual", "stub") for k in ("adapter", "dispatch_mode")):
        return True
    if task.get("task_type") == "rapid_eval":
        ids = lineage_ids(task, latest)
        require(all(pid in personas for pid in ids), "personas.missing_lineage")
        return bool(ids) and all(personas[pid] for pid in ids)
    return False


class Check:
    def __init__(self, tenant):
        self.tenant = tenant
        self.counts = {}
        self.failures = []
        self.earliest = self.latest = None

    def compare(self, actual, expected, where):
        if not same(actual, expected):
            self.failures.append(where)

    def scope(self, value, where):
        if isinstance(value, list):
            for i, row in enumerate(value):
                self.scope(row, f"{where}[{i}]")
        elif isinstance(value, dict):
            for key, child in value.items():
                if key in ("tenant_id", "tenantId"):
                    require(child == self.tenant, where + ".tenant_id")
                elif key in ("snapshot_at", "snapshotAt", "captured_at", "last_known_at"):
                    if key != "last_known_at" or child is not None:
                        at = timestamp(child, where + "." + key)
                        self.earliest = min(self.earliest or at, at)
                        self.latest = max(self.latest or at, at)
                elif isinstance(child, (list, dict)):
                    self.scope(child, where)

    def read(self, capture, where, request, *surfaces):
        fields = {"tenant_id", "captured_at", "request", "http_status", "body"}
        if not surfaces:
            fields.add("total")
        if where == "tasks":
            fields.add("excluded_unscoped_count")
        require(isinstance(capture, dict) and set(capture) == fields and capture["tenant_id"] == self.tenant
                and same(capture["http_status"], 200)
                and same(capture.get("request"), request), where + ".capture")
        self.scope(capture, where)
        require(self.latest - self.earliest <= timedelta(seconds=300), where + ".window")
        body = capture["body"]
        if not surfaces:
            require(number(capture["total"], where) == len(rows(body, where)), where + ".total")
            return body
        meta = body["meta"]
        require("snapshot_at" in meta and meta.get("status", "ok") == "ok", where + ".meta")
        if "research_tasks" in surfaces:
            require(meta["status"] == "ok", where + ".status")
        for key in surfaces:
            source = meta["surfaces"][key]
            require(source["status"] == "ok" and source["source"] == "research_orchestrator",
                    where + "." + key)
        return body

    def research(self, snapshot, tasks, grouped, personas):
        visible = {}
        excluded = number(snapshot["tasks"]["excluded_unscoped_count"], "tasks.excluded_unscoped_count")
        collectors = 0
        for tid, task in tasks.items():
            if task.get("task_type") == "collector_query_plan":
                collectors += 1
            elif not hidden(task, grouped[tid], personas):
                visible[tid] = task
        hidden_count = len(tasks) - collectors - len(visible)
        ordered = sorted(visible, key=lambda tid: (visible[tid]["created_at"], tid), reverse=True)
        total_runs = sum(len(grouped[tid]) for tid in visible)
        pages = rows(snapshot["research_pages"], "research_pages")
        details = rows(snapshot["details"], "details")
        self.counts.update(excluded_unscoped=excluded, collector_checks=collectors,
                           hidden=hidden_count, visible_tasks=len(visible),
                           visible_runs=total_runs, research_pages=len(pages), details=len(details))
        require(pages, "research_pages.empty")
        if not visible or not total_runs:
            self.failures.append("research.empty_sample")

        listed = []
        size = number(pages[0]["request"]["page_size"], "research.page_size")
        require(1 <= size <= 200, "research.page_size")
        for i, capture in enumerate(pages):
            loc = f"research_pages[{i}]"
            offset = i * size
            request = {"view": "research", "include_non_real": False, "page_size": size,
                       "page_token": str(offset) if i else None}
            body = self.read(capture, loc, request, "research_tasks")
            items = rows(body["items"], loc + ".items")
            end = offset + size
            token = str(end) if end < len(ordered) else None
            self.compare(body["page_info"], {"page_size": size, "total": len(ordered),
                                             "next_page_token": token}, loc + ".page_info")
            self.compare(body["next_page_token"], token, loc + ".next_page_token")
            self.compare([r["task_id"] for r in items], ordered[offset:end], loc + ".task_ids")
            for alias in ("data", "tasks"):
                self.compare(body[alias], items, loc + "." + alias)
            for meta in (body["meta"], body["meta"]["surfaces"]["research_tasks"]):
                self.compare(meta["hidden_non_real_count"], hidden_count, loc + ".hidden_non_real_count")
                self.compare(meta["excluded_unscoped_count"], excluded, loc + ".excluded_unscoped_count")
            listed.extend(items)
        self.compare(len(pages), max(1, (len(visible) + size - 1) // size), "research.page_count")
        self.counts["listed"] = len(listed)
        listing = index_by(listed, "task_id", "listed")
        opened = {}
        for i, capture in enumerate(details):
            loc = f"details[{i}]"
            tid = identifier(capture["request"]["task_id"], loc + ".request")
            require(tid not in opened, loc + ".duplicate")
            body = self.read(capture, loc, {"task_id": tid}, "research_tasks")
            detail = body["data"]
            self.compare(body["task"], detail, loc + ".task")
            self.compare({k: v for k, v in body.items() if k not in ("data", "task", "meta")},
                         detail, loc + ".root")
            self.compare(detail["task_id"], tid, loc + ".task_id")
            opened[tid] = detail
        self.counts["detail_runs"] = sum(len(rows(d["runs"], "detail.runs")) for d in opened.values())
        for label, actual in (("listed", listing), ("details", opened)):
            for i, tid in enumerate(ordered):
                if tid not in actual:
                    self.failures.append(f"{label}.missing_expected[{i}]")
            for i, tid in enumerate(actual):
                if tid not in visible:
                    self.failures.append(f"{label}[{i}].unexpected")
                else:
                    self.task(actual[tid], visible[tid], grouped[tid], f"{label}[{i}]", label == "details")

    def task(self, item, task, runs, loc, detail):
        for key in ("task_id", "status", "task_type", "created_at"):
            self.compare(item[key], task.get(key), loc + "." + key)
        self.compare(item["id"], task.get("id") or task["task_id"], loc + ".id")
        self.compare(item["is_non_real"], False, loc + ".is_non_real")
        self.compare(item["non_real_reason"], None, loc + ".non_real_reason")
        self.compare(item["run_count"], len(runs), loc + ".run_count")
        fields = ("run_id", "adapter", "dispatch_mode", "status", "requested_mode", "created_at")
        expected = {k: runs[-1].get(k) for k in fields} if runs else None
        self.compare(item["latest_run"], expected, loc + ".latest_run")
        if detail:
            actual = rows(item["runs"], loc + ".runs")
            self.compare(len(actual), len(runs), loc + ".runs.length")
            for i, (row, owner) in enumerate(zip(actual, runs)):
                for key in (*fields, "task_id", "updated_at", "tenant_id"):
                    self.compare(row.get(key), owner.get(key), f"{loc}.runs[{i}].{key}")
                self.compare(row["id"], owner.get("id") or owner["run_id"], f"{loc}.runs[{i}].id")

    def alpha(self, snapshot, runs):
        entries = self.read(snapshot["entries"], "entries", {})
        self.counts["entries"] = len(entries)
        index_by(entries, "strategy_spec_id", "entries")
        # The board reads exactly the first tenant-stamped /runs?limit=200
        # page. Legacy unstamped runs still belong in research drilldowns.
        stamped = sorted((r for r in runs if "tenant_id" in r),
                         key=lambda r: (r["created_at"], r["run_id"]), reverse=True)
        passed = {r["run_id"] for r in stamped[:200] if r["status"].lower() == "completed"
                  and gate_passed(r.get("metadata") or {})}
        expected = {}
        for i, entry in enumerate(entries):
            loc = f"entries[{i}]"
            require(entry["tenant_id"] == self.tenant, loc + ".tenant")
            identifier(entry["strategy_id"], loc + ".strategy_id")
            cid = identifier(entry["admission_id"] or entry.get("id") or entry["strategy_spec_id"], loc)
            require(cid not in expected, loc + ".duplicate")
            for prefix in ("experiment", "authority"):
                if entry[prefix + "_task_id"] is not None:
                    identifier(entry[prefix + "_task_id"], loc + ".task_id")
                ids = entry[prefix + "_run_ids"]
                if ids is not None:
                    require(isinstance(ids, list) and len({identifier(r, loc) for r in ids}) == len(ids),
                            loc + ".run_ids")
            status = entry["admission_status"]
            require(entry["status"] == status == "admitted", loc + ".status")
            if entry["queue_status"] is not None:
                identifier(entry["queue_status"], loc + ".queue_status")
            lane = "scaffolded"
            if (entry["queue_status"] or "").strip().lower() == "completed":
                # No inferred links via strategy, spec text or authority_run_ids.
                promoted = gate_passed(entry) or passed.intersection(entry["experiment_run_ids"] or [])
                lane = "replicated" if promoted else "document_checked"
            expected[cid] = (lane, entry)
        replicated = sum(lane == "replicated" for lane, _ in expected.values())
        self.counts.update(alpha_runs_used=min(200, len(stamped)), expected_replicated=replicated)
        if not replicated:
            self.failures.append("alpha.empty_sample")

        pages = rows(snapshot["alpha_pages"], "alpha_pages")
        require(pages, "alpha_pages.empty")
        size = number(pages[0]["request"]["page_size"], "alpha.page_size")
        require(1 <= size <= 100, "alpha.page_size")
        lanes = ("discovered", "scaffolded", "replicated")
        for i, capture in enumerate(pages):
            loc = f"alpha_pages[{i}]"
            body = self.read(capture, loc, {"page": i + 1, "page_size": size},
                             "alpha_factory", "alpha_factory_runs")
            meta = body["meta"]
            require(meta["filters"]["lane"] is None, loc + ".lane_filter")
            surface = meta["surfaces"]["alpha_factory_runs"]
            self.compare(surface["runs_used"], min(len(stamped), 200), loc + ".runs_used")
            self.compare(surface.get("truncated", False), len(stamped) > 200, loc + ".truncated")
            data = body["data"]
            for key in ("snapshotAt", "snapshot_at"):
                self.compare(data[key], meta["snapshot_at"], loc + "." + key)
            self.compare(data["counts"]["passes"], {"status": "ok", "value": replicated}, loc + ".passes")
            board = {lane: rows(data[lane], loc + "." + lane) for lane in (*lanes, "document_checked")}
            columns = index_by(data["lanes"], "id", loc + ".lanes")
            self.compare(list(columns), list(lanes), loc + ".lanes")
            for lane in lanes:
                self.compare(columns[lane]["items"], board[lane], loc + ".lanes." + lane)
            if i == 0:
                baseline = board
                self.counts.update(alpha_pages=len(pages), replicated=len(board["replicated"]),
                                   replicated_lane=len(columns["replicated"]["items"]))
                self.cards(board, expected)
                flat = [item for lane in lanes for item in board[lane]]
                self.compare(len(pages), max(1, (len(flat) + size - 1) // size), "alpha.page_count")
            else:
                self.compare(board, baseline, loc + ".board_changed")
            end = (i + 1) * size
            self.compare(body["page_info"], {"page": i + 1, "page_size": size, "total": len(flat),
                                             "next_page_token": str(i + 2) if end < len(flat) else None},
                         loc + ".page_info")
            for payload in (body, data):
                self.compare(payload["items"], flat[i * size:end], loc + ".items")

    def cards(self, board, expected):
        seen = set()
        for lane, items in board.items():
            for i, card in enumerate(items):
                loc = f"alpha.{lane}[{i}]"
                self.compare(card["lane"], lane, loc + ".lane")
                cid = identifier(card["id"], loc + ".id")
                # These other board entities are not replication records.
                kind = card.get("kind")
                if ((lane == "discovered" and kind in ("research_demand", "hypothesis_card"))
                        or (lane == "scaffolded" and kind == "template_search")):
                    require(not any(k in card for k in ("admission_id", "strategy_id", "strategy_spec_id",
                                                         "queue_status", "gate")), loc + ".kind")
                    continue
                require(kind is None and cid not in seen, loc + ".kind_or_duplicate")
                seen.add(cid)
                if cid not in expected:
                    self.failures.append(loc + ".no_entry")
                    continue
                expected_lane, entry = expected[cid]
                self.compare(lane, expected_lane, loc + ".classification")
                for key in ("admission_id", "tenant_id", "strategy_id", "strategy_spec_id", "status",
                            "admission_status", "queue_status", "experiment_task_id", "experiment_run_ids",
                            "authority_task_id", "authority_run_ids", "approval_decision_id"):
                    self.compare(card[key], entry[key], loc + "." + key)
                for key in ("strategy_id", "strategy_spec_id", "approval_decision_id", "experiment_task_id",
                            "experiment_run_ids", "authority_run_ids"):
                    self.compare(card["lineage"][key], entry[key], loc + ".lineage." + key)
                gate = {"passed": True, "source": "owner_run_gate"} if lane == "replicated" else None
                self.compare(card.get("gate"), gate, loc + ".gate")
        self.counts["admission_cards"] = len(seen)
        for i, cid in enumerate(expected):
            if cid not in seen:
                self.failures.append(f"entries[{i}].missing_card")

    def verify(self, snapshot):
        sources = {"tasks", "runs", "entries", "research_pages", "details", "alpha_pages"}
        require(isinstance(snapshot, dict) and sources <= set(snapshot) <= sources | {"personas"}, "sources")
        tasks = index_by(self.read(snapshot["tasks"], "tasks", {}), "task_id", "tasks", owner_ids=True)
        excluded = number(snapshot["tasks"]["excluded_unscoped_count"], "tasks.excluded_unscoped_count")
        self.counts["owner_tasks"] = len(tasks)
        for i, task in enumerate(tasks.values()):
            require(isinstance(task["constraints"], dict) and
                    (task.get("tenant_id") or task["constraints"].get("tenant_id")) == self.tenant,
                    f"tasks[{i}].tenant")
            identifier(task["status"], f"tasks[{i}].status")
            timestamp(task["created_at"], f"tasks[{i}].created_at")
        runs = list(index_by(self.read(snapshot["runs"], "runs", {}), "run_id", "runs", owner_ids=True).values())
        self.counts["owner_runs"] = len(runs)
        resolve_run_owners(runs, dict.fromkeys(tasks, self.tenant), self.tenant, excluded)
        grouped = defaultdict(list)
        for i, run in enumerate(runs):
            identifier(run["status"], f"runs[{i}].status")
            timestamp(run["created_at"], f"runs[{i}].created_at")
            grouped[run["task_id"]].append(run)
        for group in grouped.values():
            group.sort(key=lambda r: (r["created_at"], r.get("updated_at") or "", r["run_id"]))
        personas = {}
        if "personas" in snapshot:
            records = index_by(self.read(snapshot["personas"], "personas", {}), "persona_id", "personas")
            for pid, row in records.items():
                require(row["data_scope"] in ("regular", "test", "unknown")
                        and type(row["release_probe"]) is bool, "personas.classification")
                personas[pid] = row["data_scope"] == "test" or row["release_probe"]
        self.research(snapshot, tasks, grouped, personas)
        self.alpha(snapshot, runs)


def gate_passed(record):
    gate = record.get("replication_gate")
    if gate is None:
        return False
    require(isinstance(gate, dict) and type(gate.get("passed")) is bool, "replication_gate.passed")
    return gate["passed"]


def document_links(snapshot, tenant):
    """Additional proof for a fully compared board whose only failure is alpha.empty_sample.

    The redacted owner export retains both ordered ID lists on each admission,
    but only the outer research records. A manual authority receipt is a link,
    never a gate result. Count even unstamped receipts without adding them to
    the board's newest 200 stamped runs.
    """
    tasks = index_by(snapshot["tasks"]["body"], "task_id", "tasks", owner_ids=True)
    runs = index_by(snapshot["runs"]["body"], "run_id", "runs", owner_ids=True)
    by_parent = defaultdict(set)
    for rid, run in runs.items():
        by_parent[run["task_id"]].add(rid)
    seen_authority, seen_experiments = set(), set()
    completed = set()
    for i, entry in enumerate(snapshot["entries"]["body"]):
        if (entry["queue_status"] or "").lower() != "completed":
            continue
        loc = f"entries[{i}].document_link"
        admission = identifier(entry["admission_id"], loc)
        identifier(entry["approval_decision_id"], loc)
        parent = identifier(entry["authority_task_id"], loc)
        experiment = identifier(entry["experiment_task_id"], loc)
        authority, experiments = entry["authority_run_ids"], entry["experiment_run_ids"]
        require(parent in tasks and parent != experiment and authority and experiments
                and len(authority) == len(experiments)
                and set(authority) == by_parent[parent]
                and not seen_authority.intersection(authority)
                and not seen_experiments.intersection(experiments)
                and not runs.keys() & set(experiments) and not gate_passed(entry), loc)
        task = tasks[parent]
        require(tenant_stamp(task, task["constraints"]) == tenant
                and task.get("task_type") != "collector_query_plan"
                and not (task.get("title") or "").upper().startswith("ACCEPTANCE TEST"), loc)
        for rid, eid in zip(authority, experiments):
            run = runs[rid]
            params = run.get("parameters")
            require(isinstance(params, dict) and tenant_stamp(params) == tenant
                    and run["status"].lower() == "completed"
                    and not gate_passed(run.get("metadata") or {})
                    and all((run.get(k) or "").lower() != "stub" for k in ("adapter", "dispatch_mode"))
                    and all((r.get("data_scope") or "").strip().lower() not in ("test", "acceptance", "synthetic")
                            for r in (task, task["constraints"], run, params)), loc)
            # Raw owner diagnostics can also check the inner link before redaction.
            if "experiment_run" in params:
                inner = params["experiment_run"]
                require(isinstance(inner, dict) and inner["run_id"] == eid and inner["task_id"] == experiment
                        and inner["status"] == "completed" and inner["strategy_spec_id"] == entry["strategy_spec_id"]
                        and tenant_stamp(inner, params) == tenant, loc)
        completed.add(admission)
        seen_authority.update(authority)
        seen_experiments.update(experiments)
    board = snapshot["alpha_pages"][0]["body"]["data"]
    docs = index_by(board["document_checked"], "id", "alpha.document_checked")
    require(completed and completed == docs.keys() and not board["replicated"], "alpha.document_population")
    for card in docs.values():
        require(card.get("document_check_reason") in ("no_passing_gate_result", "retired",
                                                       "simulation_or_raw_market_seed"), "alpha.document_reason")
    return {"live_replicated": 0, "live_document_checked": len(docs), "live_positive_pending": 1,
            "live_authority_runs": len(seen_authority)}


def verify_snapshot(snapshot, tenant_id):
    check = Check(tenant_id)
    try:
        identifier(tenant_id, "tenant_id")
        check.verify(snapshot)
    except Invalid as exc:
        check.failures.append(str(exc))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        check.failures.append("missing_or_malformed_field")
    return {"passed": not check.failures, "counts": check.counts, "failures": check.failures}


def unique_object(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), "duplicate_json_key")
    return result


def invalid_constant(_):
    raise Invalid("non_finite_number")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--tenant-id", required=True)
    args = parser.parse_args()
    try:
        with args.snapshot.open(encoding="utf-8") as stream:
            snapshot = json.load(stream, object_pairs_hook=unique_object, parse_constant=invalid_constant)
        report = verify_snapshot(snapshot, args.tenant_id)
    except (OSError, ValueError, RecursionError):
        report = {"passed": False, "counts": {}, "failures": ["invalid_snapshot"]}
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
