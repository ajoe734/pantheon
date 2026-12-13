"""Tests for weekly OSS inventory and paginated alert flattening."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        # lock rows are evaluated too (anyio has no source here: explicit, not success)
        self.assertEqual(by[("anyio", "lock")]["latest_status"], "source_unreachable")
        self.assertEqual(by[("anyio", "lock")]["disposition"], "unknown_source")
        self.assertEqual(by[("fastapi", "lock")]["latest_stable"], "0.2.0")
        self.assertEqual(r["lookups"]["queried"], 3)

    def test_runner_python_separates_candidate_from_actual_runner(self) -> None:
        # Research shape (2026-12-02 Dev readback): the image installs the py3.11 lock;
        # the py3.12 vectorbt lock has no repo image. numpy 2.5.x requires Python >=3.12.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "dependencies/locks").mkdir(parents=True)
            (root / "dependencies/constraints-research.txt").write_text("numpy==2.4.6\n")
            (root / "dependencies/locks/research.txt").write_text(
                "#    uv pip compile --python-version 3.11 x\nnumpy==2.4.6\nnumba==0.68.0\n")
            (root / "dependencies/locks/research-vectorbt.txt").write_text(
                "#    uv pip compile --python-version 3.12 x\nnumpy==2.5.3\n")
            (root / "svc").mkdir()
            (root / "svc/Dockerfile").write_text(
                "FROM python:3.11-slim\nCOPY dependencies/locks/research.txt ./requirements.lock\n"
                "COPY dependencies/constraints-research.txt /tmp/c.txt\n")

            def fetch(url: str) -> dict:
                return {"releases": {
                    "2.4.6": [{"requires_python": ">=3.11"}],
                    "2.5.3": [{"requires_python": ">=3.12"}],
                    "2.5.5": [{"requires_python": ">=3.12",
                               "upload_time_iso_8601": "2026-11-15T21:30:10Z"}]}}

            r = inv.build_report(root, TODAY, fetch, "sha", 10)
        files = {f["path"]: f for f in r["lock_files"]}
        runner = files["dependencies/locks/research.txt"]
        self.assertEqual(runner["runner_status"], "repo_image")
        self.assertEqual(runner["runners"], [{"dockerfile": "svc/Dockerfile", "python": "3.11"}])
        self.assertEqual(runner["python"], "3.11")
        cand = files["dependencies/locks/research-vectorbt.txt"]
        self.assertEqual((cand["runner_status"], cand["python"]), ("no_repo_image", "3.12"))
        c = next(c for c in r["components"] if c["source_kind"] == "constraint")
        self.assertEqual(c["latest_stable"], "2.5.5")  # upstream fact kept
        self.assertEqual(c["latest_requires_python"], ">=3.12")
        self.assertEqual(c["runner_python_check"], "latest_requires_newer_python")
        self.assertEqual(c["latest_for_runner"], "2.4.6")
        self.assertEqual(c["disposition"], "blocked_requires_python")
        self.assertFalse(any(k.startswith("_") for k in c))

    def test_runner_python_picks_newest_installable_release(self) -> None:
        c = {"locked_version": "1.0.0", "python": "3.11", "latest_status": "ok",
             "latest_stable": "3.0.0", "latest_requires_python": ">=3.12"}
        inv.apply_runner_python(c, [("3.0.0", ">=3.12"), ("1.2.0", ">=3.10"), ("1.0.0", None)])
        self.assertEqual(c["latest_for_runner"], "1.2.0")
        self.assertEqual(inv.decide(c), "test_candidate")

    def test_pep440_post_release_is_latest(self) -> None:
        # qdldl shape (PyPI 2026-12-03): latest is 0.1.9.post1; digits-only filter picked 0.1.7.
        rel = {"0.1.7": [{}], "0.1.8": [{"yanked": True}], "0.1.9": [{}],
               "0.1.9.post1": [{"upload_time_iso_8601": "2026-01-01T00:00:00Z"}],
               "0.2.0rc1": [{}], "0.2.0.dev3": [{}], "0.1.10a1": [{}]}
        found = inv.latest_pypi("qdldl", lambda url: {"releases": rel})
        self.assertEqual(found["latest_stable"], "0.1.9.post1")
        self.assertEqual([v for v, _ in found["_stable_desc"]], ["0.1.9.post1", "0.1.9", "0.1.7"])
        base = {"latest_status": "ok", "latest_stable": "0.1.9.post1"}
        self.assertEqual(inv.decide({**base, "locked_version": "0.1.9.post1"}), "keep")
        self.assertEqual(inv.decide({**base, "locked_version": "0.1.9"}), "test_candidate")
        self.assertEqual(inv.decide({**base, "locked_version": "0.1.7"}), "test_candidate")

    def test_qdldl_lock_row_is_keep_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "dependencies/locks").mkdir(parents=True)
            (root / "dependencies/locks/q.txt").write_text(
                "#    uv pip compile --python-version 3.12 x\nqdldl==0.1.9.post1\n")
            r = inv.build_report(root, TODAY, lambda url: {"releases": {
                "0.1.7": [{}], "0.1.9.post1": [{"requires_python": ">=3.8"}]}}, "sha", 10)
        c = r["components"][0]
        self.assertEqual((c["latest_stable"], c["disposition"]), ("0.1.9.post1", "keep"))

    def test_already_current_post_and_local_versions_keep(self) -> None:
        base = {"latest_status": "ok", "latest_stable": "2.1.0"}
        self.assertEqual(inv.decide({**base, "locked_version": "2.1.0+cpu"}), "keep")
        self.assertEqual(inv.decide({**base, "locked_version": "2.1"}), "keep")
        self.assertEqual(inv.decide({**base, "locked_version": "2.1.0.post2"}), "keep_locked_newer")
        self.assertEqual(inv.decide({**base, "locked_version": "1.9.0+cu121"}), "test_candidate_major")

    def test_never_downgrade_when_locked_is_newer(self) -> None:
        base = {"latest_status": "ok", "latest_stable": "1.4.0"}
        self.assertEqual(inv.decide({**base, "locked_version": "1.10.0"}), "keep_locked_newer")
        self.assertEqual(inv.decide({**base, "locked_version": "1.5.0rc1"}), "keep_locked_newer")
        self.assertEqual(inv.decide({**base, "locked_version": "not-a-version"}), "unparsed_version")
        blocked = {"latest_status": "ok", "latest_stable": "3.0", "locked_version": "1.10.0",
                   "runner_python_check": "latest_requires_newer_python", "latest_for_runner": "1.9.0"}
        self.assertEqual(inv.decide(blocked), "blocked_requires_python")

    def test_response_cap_admits_real_numpy_sized_payload(self) -> None:
        body = json.dumps({"releases": {}, "pad": "x" * (4 * 1024 * 1024)}).encode()
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.side_effect = lambda n: body[:n]
        with mock.patch.object(inv.urllib.request, "urlopen", return_value=resp):
            self.assertIn("releases", inv.http_json("https://pypi.org/pypi/numpy/json"))
            self.assertGreater(len(body), 2 * 1024 * 1024)
        big = b"{" + b" " * (inv.MAX_RESPONSE_BYTES + 5) + b"}"
        resp.__enter__.return_value.read.side_effect = lambda n: big[:n]
        with mock.patch.object(inv.urllib.request, "urlopen", return_value=resp):
            with self.assertRaises(RuntimeError):
                inv.http_json("https://pypi.org/pypi/x/json")

    def test_source_failure_and_budget_are_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            make_repo(Path(d))
            r = inv.build_report(Path(d), TODAY, fake_fetch, "sha", 1)
        statuses = {c["name"]: c["latest_status"] for c in r["components"] if c["source_kind"] == "constraint"}
        self.assertEqual(statuses["numpy"], "lookup_budget_exhausted")
        self.assertEqual((r["lookups"]["queried"], r["lookups"]["budget_exhausted"]), (1, 2))
        self.assertEqual(r["lookups"]["package_status_counts"],
                         {"lookup_budget_exhausted": 2, "source_unreachable": 1})

    def test_active_lock_rows_use_own_version_and_runner_python(self) -> None:
        # Real layout (PR #8239 review): constraints-research.txt is stale (numpy 1.26.4) and
        # bound to no image; the active services-research.txt lock is numpy 2.4.6 on a
        # python:3.11 image; OSS packages (numba, vectorbt) exist only in service locks.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "dependencies/locks").mkdir(parents=True)
            (root / "dependencies/constraints-research.txt").write_text("numpy==1.26.4\n")
            (root / "dependencies/locks/services-research.txt").write_text(
                "#    uv pip compile --python-version 3.11 x\n"
                "numpy==2.4.6\nnumba==0.68.1\nvectorbt==1.1.1\n")
            (root / "dependencies/locks/services-research-vectorbt.txt").write_text(
                "#    uv pip compile --python-version 3.12 x\nnumpy==2.5.3\n")
            (root / "dependencies/locks/zz-unbound.txt").write_text("aaa-extra==1.0\n")
            (root / "svc").mkdir()
            (root / "svc/Dockerfile").write_text(
                "FROM python:3.11-slim\nCOPY dependencies/locks/services-research.txt ./r.lock\n")
            calls: list[str] = []

            def fetch(url: str) -> dict:
                calls.append(url)
                if "/numpy/" in url:
                    return {"releases": {"1.26.4": [{"requires_python": ">=3.9"}],
                                         "2.4.6": [{"requires_python": ">=3.11"}],
                                         "2.5.5": [{"requires_python": ">=3.12"}]}}
                if "/numba/" in url:
                    return {"releases": {"0.68.1": [{"requires_python": ">=3.10"}]}}
                raise RuntimeError("down")

            r = inv.build_report(root, TODAY, fetch, "sha", 3)
        by = {(c["name"], c["source"].rsplit("/", 1)[-1]): c for c in r["components"]}
        active = by[("numpy", "services-research.txt")]
        self.assertEqual((active["python"], active["latest_status"]), ("3.11", "ok"))
        self.assertEqual(active["runner_python_check"], "latest_requires_newer_python")
        self.assertEqual(active["latest_for_runner"], "2.4.6")
        self.assertEqual(active["disposition"], "blocked_requires_python")
        stale = by[("numpy", "constraints-research.txt")]
        self.assertEqual((stale["runner_python_check"], stale["disposition"]),
                         ("no_runner_python", "test_candidate_major"))
        cand = by[("numpy", "services-research-vectorbt.txt")]
        self.assertEqual((cand["runner_python_check"], cand["disposition"]), ("ok", "test_candidate"))
        self.assertEqual(by[("numba", "services-research.txt")]["disposition"], "keep")
        vbt = by[("vectorbt", "services-research.txt")]
        self.assertEqual((vbt["latest_status"], vbt["disposition"]), ("source_unreachable", "unknown_source"))
        # one lookup per package; runner-installed packages are queried before unbound ones
        self.assertEqual(len(calls), 3)
        self.assertEqual(by[("aaa-extra", "zz-unbound.txt")]["latest_status"], "lookup_budget_exhausted")
        self.assertEqual(r["lookups"]["budget_exhausted"], 1)

    def test_host_allowlist(self) -> None:
        with self.assertRaises(ValueError):
            inv.http_json("https://evil.example.com/x")

    def test_size_cap_bounds_exact_cli_bytes(self) -> None:
        for cap in (2000, 2163, 5000):
            report = {"week": "2026-W49", "unavailable": ["x"], "truncated": False,
                      "components": [{"x": "y" * 100} for _ in range(100)],
                      "images": [{"i": "z" * 50} for _ in range(20)], "actions": [], "lock_files": []}
            out = inv.enforce_cap(report, cap=cap)
            self.assertLessEqual(len(inv.serialize(out)), cap)
            self.assertTrue(out["truncated"] and out["incomplete"])
            self.assertEqual(out["kept_counts"]["components"], len(out["components"]))
            self.assertEqual(out["truncated_counts"]["components"], 100)

    def test_cli_output_file_is_within_cap(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            make_repo(root)
            (root / "dependencies/locks/big.txt").write_text(
                "".join(f"pkg{i}==1.0.{i}\n" for i in range(400)))
            out = root / "r.json"
            with mock.patch.object(inv, "MAX_BYTES", 6000), contextlib.redirect_stdout(io.StringIO()):
                rc = inv.main(["--repo-root", d, "--today", "2026-12-02", "--json-output", str(out)])
            self.assertEqual(rc, 0)
            self.assertLessEqual(out.stat().st_size, 6000)
            data = json.loads(out.read_text())
            self.assertTrue(data["incomplete"])
            self.assertEqual(data["previous"], {"status": "missing"})

    def test_untruncated_report_is_not_incomplete(self) -> None:
        report = {"components": [], "truncated": False}
        self.assertNotIn("incomplete", inv.enforce_cap(report, cap=1000))

    def test_metadata_over_cap_raises(self) -> None:
        with self.assertRaises(ValueError):
            inv.enforce_cap({"meta": "m" * 500, "components": []}, cap=100)

    def test_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.json"
            self.assertEqual(inv.staleness(p, TODAY)["status"], "missing")
            self.assertEqual(inv.staleness(None, TODAY)["status"], "missing")
            p.write_text("not json")
            self.assertEqual(inv.staleness(p, TODAY)["status"], "unreadable")
            p.write_text(json.dumps({"generated_on": "2026-11-20", "week": "x"}))
            self.assertEqual(inv.staleness(p, TODAY)["status"], "stale")
            p.write_text(json.dumps({"generated_on": "2026-11-25", "week": "x", "incomplete": True}))
            fresh = inv.staleness(p, TODAY)
            self.assertEqual((fresh["status"], fresh["complete"]), ("fresh", False))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(inv.main(["--today", "2026-12-02", "--check-staleness", str(p)]), 0)
                self.assertEqual(inv.main(["--today", "2026-12-20", "--check-staleness", str(p)]), 3)
                self.assertEqual(inv.main(["--today", "2026-12-02", "--check-staleness",
                                           str(Path(d) / "none.json")]), 3)

    def test_previous_report_embedded(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            make_repo(Path(d))
            prev = Path(d) / "prev.json"
            prev.write_text(json.dumps({"generated_on": "2026-11-17", "week": "2026-W47"}))
            r = inv.build_report(Path(d), TODAY, None, "sha", 10, previous=prev, environment="e")
        self.assertEqual(r["previous"]["status"], "stale")  # missed W48 is explicit
        self.assertEqual((r["artifact_name"], r["environment"]), ("oss-weekly-inventory-2026-W49", "e"))


def art(i: int, week: str, created: str, run: int, branch: str = "dev", expired: bool = False) -> dict:
    return {"id": i, "name": inv.ARTIFACT_PREFIX + week, "created_at": created, "expired": expired,
            "workflow_run": {"id": run, "head_branch": branch, "head_sha": f"s{i}"}}


class SupersessionTests(unittest.TestCase):
    def test_window_names_span_year_boundary(self) -> None:
        names = inv.window_names(dt.date(2027, 1, 5))
        self.assertEqual(names[0], "oss-weekly-inventory-2027-W01")
        self.assertEqual(names[1], "oss-weekly-inventory-2026-W53")
        self.assertEqual(len(names), inv.MAX_LIVE_WEEKS + 1)

    def test_same_week_reruns_keep_current_run_only(self) -> None:
        listing = [art(1, "2026-W49", "2026-12-01T01:00:00Z", 10),
                   art(2, "2026-W49", "2026-12-02T05:00:00Z", 11),
                   art(3, "2026-W49", "2026-12-02T06:00:00Z", 12),
                   art(4, "2026-W48", "2026-11-24T01:00:00Z", 9)]
        plan = inv.plan_artifacts(listing, TODAY, current_run_id=11)
        self.assertEqual([k["id"] for k in plan["keep"]], [2, 4])
        self.assertEqual(sorted(x["id"] for x in plan["delete"]), [1, 3])
        self.assertEqual(plan["previous"]["id"], 4)

    def test_pre_upload_selects_newest_prior_report(self) -> None:
        listing = [art(1, "2026-W48", "2026-11-24T01:00:00Z", 9),
                   art(2, "2026-W48", "2026-11-25T01:00:00Z", 8)]
        plan = inv.plan_artifacts(listing, TODAY)
        self.assertEqual((plan["previous"]["id"], plan["previous"]["run_id"]), (2, 8))
        # mid-week rerun after this week's scheduled run compares against it
        listing.append(art(5, "2026-W49", "2026-12-01T01:00:00Z", 10))
        self.assertEqual(inv.plan_artifacts(listing, TODAY)["previous"]["id"], 5)

    def test_live_count_capped_and_other_branches_deleted(self) -> None:
        listing = [art(i, f"2026-W{49 - i:02d}", f"2026-11-{28 - i:02d}T00:00:00Z", 100 + i)
                   for i in range(7)]
        listing.append(art(50, "2026-W49", "2026-12-02T00:00:00Z", 200, branch="feature"))
        listing.append(art(51, "2026-W40", "2026-10-01T00:00:00Z", 201, expired=True))
        listing.append({"id": 52, "name": "unrelated", "workflow_run": {}})
        plan = inv.plan_artifacts(listing + listing[:1], TODAY, current_run_id=100)
        self.assertEqual(len(plan["keep"]), inv.MAX_LIVE_WEEKS)
        self.assertEqual(sorted(x["id"] for x in plan["delete"]), [5, 6, 50])

    def test_no_previous_is_none(self) -> None:
        self.assertIsNone(inv.plan_artifacts([], TODAY)["previous"])

    def test_cli_plan_accepts_api_pages(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "l.json"
            p.write_text(json.dumps([{"total_count": 1, "artifacts": [art(1, "2026-W48", "x", 9)]},
                                     {"total_count": 0, "artifacts": []}]))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(inv.main(["--today", "2026-12-02", "--plan-artifacts", str(p)]), 0)
            self.assertEqual(json.loads(buf.getvalue())["previous"]["id"], 1)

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
