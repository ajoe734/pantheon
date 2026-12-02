"""Tests for weekly OSS inventory and paginated alert flattening."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from scripts.security import oss_weekly_inventory as inv
from scripts.security.dependabot_reachability import flatten_alert_pages

TODAY = dt.date(2026, 12, 2)


def make_repo(root: Path) -> None:
    (root / "dependencies/locks").mkdir(parents=True)
    (root / "dependencies/constraints-core.txt").write_text("fastapi==0.1.0\nnumpy==1.0.0\n")
    (root / "dependencies/locks/svc.txt").write_text("fastapi==0.1.0\nanyio==4.0.0\n")
    (root / "svc").mkdir()
    (root / "svc/Dockerfile").write_text("FROM python:3.12-slim\nFROM scratch\n")
    (root / "docker-compose.yml").write_text("services:\n  a:\n    image: redis:7@sha256:" + "a" * 64 + "\n")
    wf = root / ".github/workflows"
    wf.mkdir(parents=True)
    (wf / "x.yml").write_text("steps:\n  - uses: actions/checkout@v6\n  - uses: a/b@" + "c" * 40 + "\n")


def fake_fetch(url: str) -> dict:
    if "fastapi" in url:
        return {"releases": {"0.1.0": [{}], "0.2.0": [{"upload_time_iso_8601": "2026-11-01T00:00:00Z"}],
                             "0.3.0rc1": [{}], "0.9.9": [{"yanked": True}]}}
    if "numpy" in url:
        return {"releases": {"1.0.0": [{}], "2.0.0": [{"upload_time_iso_8601": "2026-10-01T00:00:00Z"}]}}
    raise RuntimeError("boom")


class InventoryTests(unittest.TestCase):
    def test_offline_marks_unknown_not_success(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            make_repo(Path(d))
            r = inv.build_report(Path(d), TODAY, None, "sha", 10)
        self.assertEqual(r["week"], "2026-W49")
        self.assertTrue(all(c["disposition"] == "unknown_source" for c in r["components"]))
        self.assertEqual(r["counts"]["images"], 2)
        self.assertEqual({a["sha_pinned"] for a in r["actions"]}, {True, False})

    def test_latest_ignores_prerelease_and_yanked_and_flags_major(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            make_repo(Path(d))
            r = inv.build_report(Path(d), TODAY, fake_fetch, "sha", 10)
        by = {(c["name"], c["source_kind"]): c for c in r["components"]}
        self.assertEqual(by[("fastapi", "constraint")]["latest_stable"], "0.2.0")
        self.assertEqual(by[("numpy", "constraint")]["disposition"], "test_candidate_major")
        self.assertEqual(by[("anyio", "lock")]["latest_status"], "not_queried_lock_transitive")

    def test_source_failure_and_budget_are_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            make_repo(Path(d))
            r = inv.build_report(Path(d), TODAY, fake_fetch, "sha", 1)
        statuses = {c["name"]: c["latest_status"] for c in r["components"] if c["source_kind"] == "constraint"}
        self.assertEqual(statuses["numpy"], "lookup_budget_exhausted")

    def test_host_allowlist(self) -> None:
        with self.assertRaises(ValueError):
            inv.http_json("https://evil.example.com/x")

    def test_size_cap_marks_truncation_incomplete(self) -> None:
        report = {"components": [{"x": "y" * 100} for _ in range(100)], "truncated": False}
        out = inv.enforce_cap(report, cap=2000)
        self.assertTrue(out["truncated"] and out["incomplete"])
        self.assertLess(len(json.dumps(out)), 2100)

    def test_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.json"
            self.assertEqual(inv.staleness(p, TODAY)["status"], "missing")
            p.write_text(json.dumps({"generated_on": "2026-11-20", "week": "x"}))
            self.assertEqual(inv.staleness(p, TODAY)["status"], "stale")
            p.write_text(json.dumps({"generated_on": "2026-12-01", "week": "x"}))
            self.assertEqual(inv.staleness(p, TODAY)["status"], "fresh")

    def test_deployed_receipt_readback(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(inv.deployed_readback(None, root, TODAY)["reason"], "no_receipt_given")
            self.assertEqual(inv.deployed_readback(Path("x.json"), root, TODAY)["reason"], "receipt_missing")
            (root / "bad.json").write_text("{}")
            self.assertTrue(inv.deployed_readback(Path("bad.json"), root, TODAY)["reason"]
                            .startswith("receipt_unparseable"))
            rec = {"observed_at": "2026-12-01T03:23:08+00:00", "probe_status": "ok",
                   "deployed_versions": {"pantheon_sha": "a" * 40, "gateway_image_id": "sha256:f",
                                         "gateway_openclaw_version": "OpenClaw 2026.7.1"}}
            (root / "r.json").write_text(json.dumps(rec))
            out = inv.deployed_readback(Path("r.json"), root, TODAY)
            self.assertEqual(out["status"], "receipt_derived")
            self.assertEqual(out["gateway_image_id"], "sha256:f")
            self.assertIsNone(out["adapter_image_id"])  # absent stays explicit None
            rec["observed_at"] = "2026-11-01T00:00:00+00:00"
            (root / "r.json").write_text(json.dumps(rec))
            self.assertEqual(inv.deployed_readback(Path("r.json"), root, TODAY)["status"], "stale")


class PaginationTests(unittest.TestCase):
    def test_flatten_101_plus_alerts_across_pages(self) -> None:
        pages = [[{"number": i} for i in range(100)], [{"number": 100}, {"number": 101}]]
        self.assertEqual(len(flatten_alert_pages(pages)), 102)

    def test_flat_array_and_empty_list(self) -> None:
        self.assertEqual(len(flatten_alert_pages([{"number": 1}])), 1)
        self.assertEqual(flatten_alert_pages([]), [])
        self.assertEqual(flatten_alert_pages([[]]), [])

    def test_error_payload_is_not_an_empty_success(self) -> None:
        with self.assertRaises(SystemExit):
            flatten_alert_pages({"message": "Forbidden"})


if __name__ == "__main__":
    unittest.main()
