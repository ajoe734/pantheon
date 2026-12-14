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


def index_by(records, key, where):
    result = {}
    for i, row in enumerate(rows(records, where)):
        loc = f"{where}[{i}].{key}"
        value = identifier(row.get(key), loc)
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
    if (task["title"] or "").strip().upper().startswith("ACCEPTANCE TEST") or any(
        (s or "").strip().lower() in ("test", "acceptance", "synthetic") for s in scopes
    ):
        return True
    if any((latest.get(k) or "").strip().lower() in ("manual", "stub") for k in ("adapter", "dispatch_mode")):
        return True
    if task["task_type"] == "rapid_eval":
        ids = lineage_ids(task, latest)
        require(all(pid in personas for pid in ids), "personas.missing_lineage")
        return bool(ids) and all(personas[pid] for pid in ids)
    return False


class Check:
    def __init__(self, tenant):
        self.tenant = identifier(tenant, "tenant_id")
        self.counts = {}
        self.failures = []
        self.times = []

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
                        self.times.append(timestamp(child, where + "." + key))
                elif isinstance(child, (list, dict)):
                    self.scope(child, where)

    def read(self, capture, where, request, *surfaces):
        require(isinstance(capture, dict) and capture.get("tenant_id") == self.tenant
                and capture.get("http_status") == 200 and "captured_at" in capture
                and same(capture.get("request"), request), where + ".capture")
        self.scope(capture, where)
        require(max(self.times) - min(self.times) <= timedelta(seconds=300), where + ".window")
        body = capture["body"]
        if not surfaces:
            require(number(capture["total"], where) == len(rows(body, where)), where + ".total")
            return body
        meta = body["meta"]
        require("snapshot_at" in meta and meta.get("status", "ok") == "ok", where + ".meta")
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
            if task["task_type"] == "collector_query_plan":
                collectors += 1
            elif not hidden(task, grouped[tid], personas):
                visible[tid] = task
        hidden_count = len(tasks) - collectors - len(visible)
        ordered = sorted(visible, key=lambda tid: (visible[tid]["created_at"], tid), reverse=True)
        total_runs = sum(len(grouped[tid]) for tid in visible)
        pages = rows(snapshot["research_pages"], "research_pages")
        details = rows(snapshot["details"], "details")
        self.counts.update(collector_checks=collectors, hidden=hidden_count, visible_tasks=len(visible),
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
            self.compare(item[key], task[key], loc + "." + key)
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
