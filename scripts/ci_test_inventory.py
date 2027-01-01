#!/usr/bin/env python3
"""Fail when a test file is run by no required CI job and is not in the inventory.

Rule: every test file (test_*.py and *_test.py, tracked by git, outside vendored
code) must be collected by a required CI job, or be listed in
docs/operations/ci-test-inventory.json with a reason and an owner.

What a job collects is derived from the required workflow definitions
themselves: every `pytest` / `unittest` / `unittest discover` command found in
the sources below is parsed and its path arguments are expanded against the
checkout (a directory argument covers every test file below it). There is no
second hand-kept list of covered files.

Usage:
  python3 scripts/ci_test_inventory.py check      # CI guard (exit 1 on violation)
  python3 scripts/ci_test_inventory.py report     # JSON of uncovered files
  python3 scripts/ci_test_inventory.py run-shard --shard I --of N [--batch-size K]
      # the default sweep: every tracked test file that no other job command
      # names and that is not in the inventory, split over N shards by a stable
      # hash of the path, batched by parent directory (same conftest chain)
      # with explicit per-file isolation for stateful/heavy files and automatic
      # per-file fallback on batch failure or timeout

The sweep is what makes a new test file run in CI by default: it is selected by
subtraction (all tracked tests minus files other jobs name minus the inventory),
so nothing has to be added to a list when a test file is created. A new test
that is red fails the sweep and must be fixed or listed with a reason and owner.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import fnmatch
import os
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INVENTORY_PATH = "docs/operations/ci-test-inventory.json"
# Required-CI definitions the guard reads (workflows that run on dev pull
# requests and dev pushes). Stage-0 sources (.github/workflows/stage-0-ci.yml
# and .github/pantheon-stage0-matrix.json) are intentionally excluded because
# stage 0 does not run on the dev PR/push path.
WORKFLOW_SOURCES = (
    ".github/workflows/branch-ci.yml",
)
# Extra import roots that unittest commands run with (PYTHONPATH=.orchestrator).
IMPORT_ROOTS = (".", ".orchestrator")
VENDORED_PARTS = {"node_modules", "vendor", "vendored", "third_party", ".venv", "venv", "site-packages"}
TEST_GLOBS = ("test_*.py", "*_test.py")
# Shard runner: its TARGETS constant is read, not copied.
SHARD_RUNNER = "scripts/ci_source_ingestion_test_shards.py"


def is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(name, g) for g in TEST_GLOBS)


def tracked_test_files(root: Path = REPO_ROOT) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"], cwd=root, check=True, capture_output=True
    ).stdout.decode()
    files = []
    for p in out.split("\0"):
        if not p or not is_test_file(p):
            continue
        if VENDORED_PARTS & set(p.split("/")):
            continue
        if (root / p).is_file():
            files.append(p)
    return sorted(files)


def _logical_lines(text: str) -> list[str]:
    text = text.replace("\\\n", " ")
    return text.splitlines()


def _command_strings(rel: str, root: Path) -> list[str]:
    text = (root / rel).read_text(encoding="utf-8")
    if rel.endswith(".json"):
        found: list[str] = []

        def walk(node):
            if isinstance(node, str):
                found.append(node)
            elif isinstance(node, list):
                for n in node:
                    walk(n)
            elif isinstance(node, dict):
                for n in node.values():
                    walk(n)

        walk(json.loads(text))
        return found
    return _logical_lines(text)


def _split_commands(line: str) -> list[list[str]]:
    """Return token lists, one per `-m pytest|unittest` invocation on the line."""
    if not re.search(r"-m\s+(pytest|unittest)\b", line):
        return []
    try:
        tokens = shlex.split(line, comments=True, posix=True)
    except ValueError:
        tokens = line.split()
    cmds: list[list[str]] = []
    for i, tok in enumerate(tokens):
        if tok == "-m" and i + 1 < len(tokens) and tokens[i + 1] in ("pytest", "unittest"):
            j = i + 1
            end = len(tokens)
            for k in range(j + 1, len(tokens)):
                if tokens[k] in ("&&", "||", ";", "|") or tokens[k].endswith(";"):
                    end = k
                    break
            cmds.append(tokens[j:end])
    return cmds


# Options that consume the next token as a value (not a test path).
_VALUE_OPTS = {
    "-k", "-m", "-p", "-c", "-o", "-n", "--maxfail", "--timeout", "--junitxml",
    "--rootdir", "--tb", "--durations", "--deselect", "--ignore", "--ignore-glob",
    "--confcutdir", "--basetemp", "-s", "-t", "--shard",
}


def _expand_dir(root: Path, rel: str, pattern_globs, ignores: list[str]) -> set[str]:
    base = root / rel
    out: set[str] = set()
    for p in base.rglob("*.py"):
        r = p.relative_to(root).as_posix()
        if not any(fnmatch.fnmatch(p.name, g) for g in pattern_globs):
            continue
        if VENDORED_PARTS & set(r.split("/")):
            continue
        if any(r == ig or r.startswith(ig.rstrip("/") + "/") for ig in ignores):
            continue
        out.add(r)
    return out


def _resolve_module(root: Path, dotted: str) -> str | None:
    rel = dotted.replace(".", "/") + ".py"
    for base in IMPORT_ROOTS:
        cand = rel if base == "." else (Path(base) / rel).as_posix()
        if (root / cand).is_file():
            return cand
    return None


def parse_command(tokens: list[str], root: Path) -> tuple[set[str], set[str]]:
    """tokens start at pytest|unittest. Returns (whole_files, partial_files)."""
    tool = tokens[0]
    args = tokens[1:]
    whole: set[str] = set()
    partial: set[str] = set()
    ignores: list[str] = []
    positional: list[str] = []
    discover = False
    start_dir: str | None = None
    pattern = "test*.py"
    i = 0
    while i < len(args):
        a = args[i]
        if tool == "unittest" and a == "discover":
            discover = True
            i += 1
            continue
        if a.startswith("--ignore=") or a.startswith("--ignore-glob="):
            if a.startswith("--ignore="):
                ignores.append(a.split("=", 1)[1])
            i += 1
            continue
        if a == "--ignore" and i + 1 < len(args):
            ignores.append(args[i + 1])
            i += 2
            continue
        if discover and a in ("-s", "--start-directory") and i + 1 < len(args):
            start_dir = args[i + 1]
            i += 2
            continue
        if discover and a in ("-p", "--pattern") and i + 1 < len(args):
            pattern = args[i + 1]
            i += 2
            continue
        if a in _VALUE_OPTS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        positional.append(a)
        i += 1
    if discover:
        rel = (start_dir or ".").rstrip("/")
        if (root / rel).is_dir():
            whole |= _expand_dir(root, rel, (pattern,), ignores)
        return whole, partial
    for pos in positional:
        path, sep, _node = pos.partition("::")
        path = path.removeprefix("./")
        if (root / path).is_dir():
            whole |= _expand_dir(root, path, TEST_GLOBS, ignores)
        elif path.endswith(".py") and (root / path).is_file():
            (partial if sep else whole).add(path)
        elif tool == "unittest" and re.fullmatch(r"[A-Za-z_][\w.]*", path):
            # dotted module (optionally ending in Class.test): longest module prefix
            parts = path.split(".")
            for n in range(len(parts), 0, -1):
                mod = _resolve_module(root, ".".join(parts[:n]))
                if mod:
                    (whole if n == len(parts) else partial).add(mod)
                    break
    return whole, partial


def shard_runner_targets(root: Path) -> set[str]:
    p = root / SHARD_RUNNER
    if not p.is_file():
        return set()
    m = re.search(r"^TARGETS\s*=\s*\(([^)]*)\)", p.read_text(encoding="utf-8"), re.M | re.S)
    if not m:
        return set()
    out: set[str] = set()
    for t in re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)):
        if any(ch in t for ch in "*?["):
            out |= {q.relative_to(root).as_posix() for q in root.glob(t)}
        elif (root / t).is_dir():
            out |= _expand_dir(root, t, TEST_GLOBS, [])
        elif (root / t).is_file():
            out.add(t)
    return out


SWEEP_COMMAND = "ci_test_inventory.py run-shard"


def _sweep_declared(root: Path, sources) -> tuple[bool, list[str]]:
    """Is the sweep wired into a required workflow with every shard present?

    Returns (ok, problems). The sweep counts as collecting files only when each
    shard index 0..N-1 of `--of N` appears in a matrix of the same workflow.
    """
    for rel in sources:
        p = root / rel
        if not (rel.endswith(".yml") and p.is_file()):
            continue
        text = p.read_text(encoding="utf-8")
        if SWEEP_COMMAND not in text:
            continue
        m = re.search(r"run-shard\b[^\n]*--of\s+(\d+)", text)
        if not m or "matrix.shard" not in text:
            return False, [f"{rel}: sweep command must pass `--shard ${{{{ matrix.shard }}}} --of N`"]
        n = int(m.group(1))
        mm = re.search(r"shard:\s*\[([^\]]*)\]", text)
        shards = sorted(int(x) for x in re.findall(r"\d+", mm.group(1))) if mm else []
        if shards != list(range(n)):
            return False, [f"{rel}: sweep matrix shard list {shards} must be exactly 0..{n - 1}"]
        return True, []
    return False, []


def covered_files(root: Path = REPO_ROOT, sources=WORKFLOW_SOURCES, with_sweep: bool = True, inventory_rel: str = INVENTORY_PATH) -> dict[str, str]:
    """Map test file -> 'whole' | 'partial' | 'sweep' for what required CI collects."""
    cov = _named_files(root, sources)
    if with_sweep and _sweep_declared(root, sources)[0]:
        inv, _ = load_inventory(root, inventory_rel)
        for t in tracked_test_files(root):
            if t not in cov and t not in inv:
                cov[t] = "sweep"
    return cov


def _named_files(root: Path, sources) -> dict[str, str]:
    cov: dict[str, str] = {}
    for rel in sources:
        if not (root / rel).is_file():
            continue
        for line in _command_strings(rel, root):
            for toks in _split_commands(line):
                whole, partial = parse_command(toks, root)
                for f in whole:
                    cov[f] = "whole"
                for f in partial:
                    cov.setdefault(f, "partial")
    for f in shard_runner_targets(root):
        cov[f] = "whole"
    return cov


def load_inventory(root: Path = REPO_ROOT, rel: str = INVENTORY_PATH) -> tuple[dict[str, dict], list[str]]:
    """Return ({path: entry}, errors)."""
    errors: list[str] = []
    p = root / rel
    if not p.is_file():
        return {}, [f"{rel} is missing"]
    data = json.loads(p.read_text(encoding="utf-8"))
    entries: dict[str, dict] = {}
    for n, e in enumerate(data.get("exemptions", [])):
        paths = e.get("paths") or ([e["path"]] if e.get("path") else [])
        if not paths:
            errors.append(f"exemption #{n} lists no path")
        if not str(e.get("reason", "")).strip():
            errors.append(f"exemption #{n} ({paths[:1]}) has no reason")
        if not str(e.get("owner", "")).strip():
            errors.append(f"exemption #{n} ({paths[:1]}) has no owning task or domain")
        for path in paths:
            if path in entries:
                errors.append(f"{path} is listed twice in the inventory")
            entries[path] = e
    return entries, errors


def check(root: Path = REPO_ROOT, sources=WORKFLOW_SOURCES, inventory_rel: str = INVENTORY_PATH) -> list[str]:
    tests = tracked_test_files(root)
    cov = covered_files(root, sources, inventory_rel=inventory_rel)
    inv, errors = load_inventory(root, inventory_rel)
    ok, problems = _sweep_declared(root, sources)
    errors += problems
    for t in tests:
        if t not in cov and t not in inv:
            errors.append(
                f"{t}: not run by any required CI job and not in {inventory_rel}; "
                "add it to a required job command or list it with a reason and an owner"
            )
    known = set(tests)
    for path in sorted(inv):
        if path not in known:
            errors.append(f"{path}: listed in {inventory_rel} but is not a tracked test file; remove the entry")
        elif path in cov and cov[path] != "sweep":
            errors.append(f"{path}: listed in {inventory_rel} but a required CI job now runs it; remove the entry")
    return errors


def sweep_files(root: Path = REPO_ROOT, sources=WORKFLOW_SOURCES, inventory_rel: str = INVENTORY_PATH) -> list[str]:
    named = _named_files(root, sources)
    inv, _ = load_inventory(root, inventory_rel)
    return [t for t in tracked_test_files(root) if t not in named and t not in inv]


DEFAULT_BATCH_SIZE = 10

# Files that share process-global singletons, composed-app state, or tight
# latency assertions when batched with neighbor files in the same directory.
# Each always runs in its own isolated pytest process.
ISOLATED_STATE_FILES: frozenset[str] = frozenset({
    "services/control-plane/bff/test_mgmt_load_005_read_concurrency.py",
    "services/control-plane/bff/tests/test_bff_management_cockpit.py",
    "services/control-plane/bff/tests/test_cockpit_idle_and_routes_cpu.py",
    "services/control-plane/bff/tests/test_list_scope_classification.py",
    "services/control-plane/bff/tests/test_management_nl_assistant_provider.py",
    "services/control-plane/bff/tests/test_persona_main_residue.py",
})

# Slowest sweep files (>45s on GitHub Actions), ordered heaviest-first based on
# run 51561843227 timings so snake-sharding spreads them evenly across shards
# and scheduling runs them solo at t=0 without creating multi-file batch stragglers.
HEAVY_SOLO_ORDER: tuple[str, ...] = (
    "scripts/test_dev_acceptance_stage.py",
    "scripts/test_dev_tw_market_refresh.py",
    "services/control-plane/bff/tests/test_cockpit_tenant_read_model.py",
    "scripts/test_dev_tw_market_refresh_workflow.py",
    "scripts/test_openclaw_shared_model_pool_contract.py",
    "scripts/test_finmind_kbar_release_preflight.py",
    "services/control-plane/bff/test_bff_approvals_decide_contract.py",
    "tests/telemetry/test_ingest_load_10x.py",
    "acceptance/test_intraday_hosted_native_records.py",
    "docs/04/pantheon_full_product_operation_audit_2026-08-29/test_mutations.py",
    "services/control-plane/bff/tests/test_command_adapters_router.py",
    "services/control-plane/bff/tests/test_persona_lifecycle_forward.py",
    "scripts/test_issue_dev_paper_principals.py",
    "services/control-plane/bff/test_downstream_health_monitor.py",
    "services/control-plane/persona/test_persona_strategy_pool.py",
    ".orchestrator/rewrite/test_worker_workspace.py",
    "services/control-plane/bff/tests/test_cockpit_fanout_cpu.py",
    "services/control-plane/bff/tests/test_cockpit_idle_and_routes_cpu.py",
    "services/control-plane/bff/tests/test_bff_main_composition.py",
    "services/control-plane/bff/tests/test_ports_namespace_consolidation.py",
)
_HEAVY_SOLO_RANK: dict[str, int] = {path: idx for idx, path in enumerate(HEAVY_SOLO_ORDER)}
HEAVY_SOLO_FILES: frozenset[str] = frozenset(HEAVY_SOLO_ORDER)

# Keep the original file shard and batch position. Spread adjacent parametrized
# cases over separate processes in the shard's existing worker pool.
SWEEP_SPLITS = {
    "scripts/test_dev_tw_market_refresh.py": 3,
    ".orchestrator/rewrite/test_worker_workspace.py": 3,
}
ISOLATED_FILES: frozenset[str] = ISOLATED_STATE_FILES | HEAVY_SOLO_FILES | frozenset(SWEEP_SPLITS)


def shard_of(path: str, shards: int) -> int:
    if shards <= 0:
        raise ValueError(f"shards must be positive, got {shards}")
    rank = _HEAVY_SOLO_RANK.get(path)
    if rank is not None:
        row, col = divmod(rank, shards)
        return col if row % 2 == 0 else (shards - 1 - col)
    return zlib.crc32(path.encode()) % shards


def plan_batches(
    files: list[str],
    batch_size: int = DEFAULT_BATCH_SIZE,
    isolated: set[str] | frozenset[str] | None = None,
) -> list[list[str]]:
    """Group test files into deterministic same-directory batches.

    Grouping by parent directory guarantees every file in a batch shares the
    exact same ancestor conftest.py chain and has a unique module basename.
    Files in `isolated` always run alone in their own pytest process.
    """
    if batch_size <= 1:
        return [[f] for f in files]
    iso = ISOLATED_FILES if isolated is None else frozenset(isolated)
    solo: list[list[str]] = []
    by_dir: dict[str, list[str]] = defaultdict(list)
    for f in sorted(files):
        if f in iso:
            solo.append([f])
        else:
            by_dir[Path(f).parent.as_posix()].append(f)
    grouped: list[list[str]] = []
    for d in sorted(by_dir):
        dir_files = by_dir[d]
        for i in range(0, len(dir_files), batch_size):
            grouped.append(dir_files[i : i + batch_size])
    grouped.sort(key=lambda b: (-len(b), b[0]))
    # Schedule heavy solo files first (heaviest first), then isolated-state solo files, then largest dir batches.
    solo.sort(key=lambda b: (0 if b[0] in _HEAVY_SOLO_RANK else 1, _HEAVY_SOLO_RANK.get(b[0], 0), b[0]))
    return solo + grouped


def _parse_junit_by_file(junit_path: Path) -> tuple[dict[str, dict[str, float | int]], bool]:
    """Return ({rel_file: {tests, skipped, secs}}, has_failure_or_error)."""
    if not junit_path.is_file() or junit_path.stat().st_size == 0:
        return {}, False
    try:
        root_el = ET.parse(junit_path).getroot()
    except ET.ParseError:
        return {}, False
    by_file: dict[str, dict[str, float | int]] = {}
    has_bad = False
    for case in root_el.iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            has_bad = True
        rel = (case.get("file") or "").replace("\\", "/").removeprefix("./")
        entry = by_file.setdefault(rel, {"tests": 0, "skipped": 0, "secs": 0.0})
        entry["tests"] = int(entry["tests"]) + 1
        if case.find("skipped") is not None:
            entry["skipped"] = int(entry["skipped"]) + 1
        try:
            entry["secs"] = float(entry["secs"]) + float(case.get("time") or 0.0)
        except ValueError:
            pass
    return by_file, has_bad


def _pytest(root: Path, args: list[str], timeout: float) -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [".orchestrator", env.get("PYTHONPATH", "")]))
    try:
        p = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", "--tb=short", *args],
            cwd=root, env=env, capture_output=True, text=True, timeout=timeout,
        )
        return p.returncode, p.stdout or p.stderr
    except subprocess.TimeoutExpired:
        return -9, f"TIMEOUT after {timeout:.0f}s"


def run_one(root: Path, path: str, timeout: float, nodes: list[str] | None = None) -> dict:
    start = time.time()
    rc, out = _pytest(root, [path] if nodes is None else nodes, timeout)
    lines = out.splitlines()
    failed = [l.split(" ", 1)[1].split(" - ")[0] for l in lines if l.startswith(("FAILED ", "ERROR "))]
    # A helper file may collect nothing, but an explicit node selection must run.
    ok = rc == 0 or (rc == 5 and nodes is None)
    return {"file": path, "rc": rc, "ok": ok, "secs": round(time.time() - start, 1),
            "summary": lines[-1] if lines else "", "failed": failed, "output": out[-4000:]}


def _collect_parts(root: Path, path: str, timeout: float) -> list[list[str]]:
    rc, out = _pytest(root, ["--collect-only", "--color=no", path], timeout)
    nodes = [line for line in out.splitlines() if line.startswith(path + "::")]
    count = re.search(r"^(\d+) tests? collected\b", out, re.M)
    parts = SWEEP_SPLITS[path]
    if (rc or not count or int(count[1]) != len(nodes)
            or len(set(nodes)) != len(nodes) or len(nodes) < parts):
        raise ValueError(f"invalid collection for {path} (exit {rc}, {len(nodes)} node ids)\n{out[-4000:]}")
    return [nodes[i::parts] for i in range(parts)]


def _combine_parts(path: str, parts: list[dict]) -> dict:
    bad = [p for p in parts if not p["ok"]]
    return {
        "file": path, "rc": bad[0]["rc"] if bad else 0, "ok": not bad,
        "secs": round(sum(p["secs"] for p in parts), 1),
        "summary": " | ".join(f"part {i}: {p['secs']:.1f}s {p['summary']}" for i, p in enumerate(parts, 1)),
        "failed": [node for p in bad for node in p["failed"]],
        "output": "\n".join(p["output"] for p in bad),
    }


def run_batch(root: Path, batch: list[str], timeout: float) -> list[dict]:
    """Run a same-directory batch in one pytest process; fall back per-file on failure or timeout."""
    if len(batch) <= 1:
        return [run_one(root, batch[0], timeout)] if batch else []
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [".orchestrator", env.get("PYTHONPATH", "")]))
    start = time.time()
    fd, junit_name = tempfile.mkstemp(prefix="ci-sweep-", suffix=".xml")
    os.close(fd)
    junit_path = Path(junit_name)
    timed_out = False
    try:
        try:
            p = subprocess.run(
                [
                    sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    "-o", "junit_family=xunit1", f"--junitxml={junit_path}",
                    "-rfE", "--tb=short", *batch,
                ],
                cwd=root, env=env, capture_output=True, text=True, timeout=timeout,
            )
            rc = p.returncode
        except subprocess.TimeoutExpired:
            rc = -9
            timed_out = True
        batch_secs = round(time.time() - start, 1)
        by_file, has_bad = _parse_junit_by_file(junit_path)
    finally:
        try:
            junit_path.unlink(missing_ok=True)
        except OSError:
            pass

    if rc in (0, 5) and not has_bad:
        results: list[dict] = []
        for path in batch:
            info = by_file.get(path)
            if info:
                total = int(info["tests"])
                skipped = int(info["skipped"])
                passed = total - skipped
                parts = []
                if passed:
                    parts.append(f"{passed} passed")
                if skipped:
                    parts.append(f"{skipped} skipped")
                summary = f"{', '.join(parts) or '0 passed'} (batched/{len(batch)} in {batch_secs:.1f}s)"
                file_secs = round(float(info["secs"]), 1)
                file_rc = 0
            else:
                summary = f"0 collected (batched/{len(batch)} in {batch_secs:.1f}s)"
                file_secs = 0.0
                file_rc = 5
            results.append({
                "file": path,
                "rc": file_rc,
                "ok": True,
                "secs": file_secs,
                "summary": summary,
                "failed": [],
                "output": "",
                "batched": True,
            })
        return results

    # Any failure, collection error, or timeout falls back to per-file isolation
    # so every file runs cleanly and reports exact per-file rc/failed/TIMEOUT.
    reason = f"TIMEOUT after {timeout:.0f}s" if timed_out else f"exit {rc}"
    print(
        f"batch fallback ({reason}, {len(batch)} files in {Path(batch[0]).parent}): "
        "rerunning individually for isolation and exact reporting",
        flush=True,
    )
    isolated_results = [run_one(root, path, timeout) for path in batch]
    if not timed_out and all(r["ok"] for r in isolated_results):
        print(
            f"WARN batch-isolation fallback: batch failed ({reason}) but all "
            f"{len(batch)} files passed individually: {', '.join(batch)}",
            flush=True,
        )
    return isolated_results


def run_shard(
    shard: int,
    shards: int,
    jobs: int,
    timeout: float,
    results: str | None,
    only: list[str] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    root: Path = REPO_ROOT,
) -> int:
    files = only if only is not None else [f for f in sweep_files(root) if shard_of(f, shards) == shard]
    batches = plan_batches(files, batch_size)
    print(
        f"shard {shard}/{shards}: {len(files)} test files in {len(batches)} batches "
        f"(max_batch={batch_size}, jobs={jobs})",
        flush=True,
    )
    t0 = time.time()
    res: list[dict] = []

    def record(r: dict) -> None:
        res.append(r)
        print(f"{'ok  ' if r['ok'] else 'FAIL'} {r['secs']:6.1f}s {r['file']}  {r['summary']}", flush=True)
        if not r["ok"]:
            print(r["output"], flush=True)

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        futs = []
        split_futs = {}
        for batch in batches:
            path = batch[0]
            if path not in SWEEP_SPLITS:
                futs.append(ex.submit(run_batch, root, batch, timeout))
                continue
            # Collection occupies a worker too. Only the coordinator waits on
            # futures, so even --jobs 1 can run all parts without deadlocking.
            start = time.time()
            try:
                groups = ex.submit(_collect_parts, root, path, timeout).result()
            except ValueError as exc:
                record({"file": path, "rc": 1, "ok": False, "secs": round(time.time() - start, 1),
                        "summary": "collection failed", "failed": [], "output": str(exc)})
                continue
            split_futs[path] = [ex.submit(run_one, root, path, timeout, nodes) for nodes in groups]
        for fut in as_completed(futs):
            for r in fut.result():
                record(r)
        for path, parts in split_futs.items():
            record(_combine_parts(path, [f.result() for f in parts]))
    res.sort(key=lambda r: r["file"])
    bad = [r for r in res if not r["ok"]]
    print(
        f"shard {shard}/{shards}: {len(res) - len(bad)} passed, {len(bad)} failed, "
        f"wall {time.time() - t0:.0f}s ({len(batches)} batches)"
    )
    if results:
        Path(results).write_text(json.dumps(res, indent=1))
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("check", "report", "run-shard"))
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--of", dest="shards", type=int, default=1)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                    help="max files per same-directory pytest process (1 disables batching)")
    ap.add_argument("--timeout", type=float, default=300.0, help="seconds per test file or batch before per-file fallback")
    ap.add_argument("--results", help="write per-file results JSON here")
    ap.add_argument("--files-from", help="classification only: run exactly the files listed in this file")
    args = ap.parse_args(argv)
    if args.mode == "run-shard":
        only = None
        if args.files_from:
            only = [l.strip() for l in Path(args.files_from).read_text().splitlines() if l.strip()]
        return run_shard(args.shard, args.shards, args.jobs, args.timeout, args.results, only, batch_size=args.batch_size)
    if args.mode == "report":
        tests = tracked_test_files()
        cov = covered_files()
        print(json.dumps({
            "test_files": len(tests),
            "covered": sum(1 for t in tests if t in cov),
            "uncovered": [t for t in tests if t not in cov],
            "partial_only": [t for t in tests if cov.get(t) == "partial"],
        }, indent=1))
        return 0
    errors = check()
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    if errors:
        print(f"{len(errors)} test inventory violation(s)", file=sys.stderr)
        return 1
    print("test inventory ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
