"""Tests for the CI test inventory guard (scripts/ci_test_inventory.py)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_test_inventory as inv  # noqa: E402

SWEEP_STEP = """
  test-sweep:
    strategy:
      matrix:
        shard: [0, 1]
    steps:
      - run: python3 scripts/ci_test_inventory.py run-shard --shard ${{ matrix.shard }} --of 2
"""


def make_repo(tmp_path: Path, files: dict[str, str], workflow: str, exemptions=None) -> Path:
    files = dict(files)
    files[".github/workflows/branch-ci.yml"] = textwrap.dedent(workflow)
    files[inv.INVENTORY_PATH] = json.dumps({"schema_version": 1, "exemptions": exemptions or []})
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def run_check(root: Path) -> list[str]:
    return inv.check(root, sources=(".github/workflows/branch-ci.yml",))


CMD_WORKFLOW = """
    jobs:
      a:
        steps:
          - run: |
              python3 -m pytest -q \\
                scripts/test_one.py \\
                svc/tests
"""


def test_new_unrun_test_file_fails(tmp_path):
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "svc/tests/test_x.py": "", "scripts/test_new.py": ""}, CMD_WORKFLOW)
    errors = run_check(root)
    assert len(errors) == 1 and "scripts/test_new.py" in errors[0]


def test_star_test_suffix_files_are_test_files(tmp_path):
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "pkg/thing_test.py": "", "pkg/helper.py": ""}, CMD_WORKFLOW)
    errors = run_check(root)
    assert len(errors) == 1 and "pkg/thing_test.py" in errors[0]


def test_vendored_test_files_are_ignored(tmp_path):
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "vendor/lib/test_v.py": "", "node_modules/x/test_y.py": ""}, CMD_WORKFLOW)
    assert run_check(root) == []


def test_listed_file_with_reason_and_owner_passes(tmp_path):
    ex = [{"path": "scripts/test_new.py", "reason": "needs postgres", "owner": "domain:x"}]
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "scripts/test_new.py": ""}, CMD_WORKFLOW, ex)
    assert run_check(root) == []


@pytest.mark.parametrize("entry, needle", [
    ({"path": "scripts/test_new.py", "reason": "", "owner": "domain:x"}, "no reason"),
    ({"path": "scripts/test_new.py", "reason": "r", "owner": " "}, "no owning"),
])
def test_exemption_without_reason_or_owner_fails(tmp_path, entry, needle):
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "scripts/test_new.py": ""}, CMD_WORKFLOW, [entry])
    assert any(needle in e for e in run_check(root))


def test_stale_inventory_entries_fail(tmp_path):
    ex = [
        {"path": "scripts/test_one.py", "reason": "r", "owner": "o"},   # now run by CI
        {"path": "scripts/test_gone.py", "reason": "r", "owner": "o"},  # deleted
    ]
    root = make_repo(tmp_path, {"scripts/test_one.py": ""}, CMD_WORKFLOW, ex)
    errors = run_check(root)
    assert any("test_one.py" in e and "now runs it" in e for e in errors)
    assert any("test_gone.py" in e and "not a tracked test file" in e for e in errors)


def test_whole_directory_pytest_counts_as_run(tmp_path):
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "svc/tests/test_x.py": "", "svc/tests/deep/test_y.py": ""}, CMD_WORKFLOW)
    cov = inv.covered_files(root, sources=(".github/workflows/branch-ci.yml",))
    assert cov["svc/tests/deep/test_y.py"] == "whole"
    assert run_check(root) == []


def test_unittest_discover_counts_as_run(tmp_path):
    wf = """
    jobs:
      a:
        steps:
          - run: python3 -m unittest discover -s svc/tests -p 'test_*.py'
    """
    root = make_repo(tmp_path, {"svc/tests/test_x.py": "", "svc/tests/check_y.py": "", "other/test_z.py": ""}, wf)
    cov = inv.covered_files(root, sources=(".github/workflows/branch-ci.yml",))
    assert "svc/tests/test_x.py" in cov and "other/test_z.py" not in cov


def test_unittest_dotted_modules_and_pythonpath_root(tmp_path):
    wf = """
    jobs:
      a:
        steps:
          - run: |
              PYTHONPATH=.orchestrator python3 -m unittest \\
                test_pi rewrite.test_task scripts.test_s
    """
    files = {".orchestrator/test_pi.py": "", ".orchestrator/rewrite/test_task.py": "", "scripts/test_s.py": ""}
    root = make_repo(tmp_path, files, wf)
    assert run_check(root) == []


def test_node_selection_is_partial_but_collected(tmp_path):
    wf = """
    jobs:
      a:
        steps:
          - run: python3 -m pytest -q scripts/test_one.py::test_a
    """
    root = make_repo(tmp_path, {"scripts/test_one.py": ""}, wf)
    assert inv.covered_files(root, sources=(".github/workflows/branch-ci.yml",)) == {"scripts/test_one.py": "partial"}


def test_ignore_option_excludes_files(tmp_path):
    wf = """
    jobs:
      a:
        steps:
          - run: python3 -m pytest -q svc --ignore=svc/skip
    """
    root = make_repo(tmp_path, {"svc/test_a.py": "", "svc/skip/test_b.py": ""}, wf)
    errors = run_check(root)
    assert len(errors) == 1 and "svc/skip/test_b.py" in errors[0]


def test_stage0_matrix_json_commands_are_read(tmp_path):
    root = make_repo(tmp_path, {"scripts/test_m.py": ""}, "jobs: {}")
    (root / ".github/pantheon-stage0-matrix.json").write_text(
        json.dumps({"baseline": {"commands": ["python3 -m pytest -q scripts/test_m.py"]}})
    )
    cov = inv.covered_files(root, sources=(".github/pantheon-stage0-matrix.json",))
    assert cov == {"scripts/test_m.py": "whole"}


def test_stage0_only_commands_are_not_counted_as_required_coverage(tmp_path):
    assert ".github/workflows/stage-0-ci.yml" not in inv.WORKFLOW_SOURCES
    assert ".github/pantheon-stage0-matrix.json" not in inv.WORKFLOW_SOURCES

    stage0_wf = textwrap.dedent("""
        jobs:
          stage0:
            steps:
              - run: python3 -m pytest -q scripts/test_stage0_wf_only.py
    """)
    stage0_matrix = json.dumps({
        "baseline": {"commands": ["python3 -m pytest -q scripts/test_stage0_matrix_only.py"]},
    })
    files = {
        "scripts/test_one.py": "",
        "scripts/test_stage0_wf_only.py": "",
        "scripts/test_stage0_matrix_only.py": "",
        ".github/workflows/stage-0-ci.yml": stage0_wf,
        ".github/pantheon-stage0-matrix.json": stage0_matrix,
    }
    root = make_repo(tmp_path, files, CMD_WORKFLOW)
    cov = inv.covered_files(root)
    assert "scripts/test_one.py" in cov
    assert "scripts/test_stage0_wf_only.py" not in cov
    assert "scripts/test_stage0_matrix_only.py" not in cov
    errors = inv.check(root)
    assert any("scripts/test_stage0_wf_only.py" in e for e in errors)
    assert any("scripts/test_stage0_matrix_only.py" in e for e in errors)

    # When the default sweep is wired in branch-ci.yml, stage-0-only files enter the sweep.
    root_sweep = make_repo(tmp_path / "with_sweep", files, CMD_WORKFLOW + SWEEP_STEP)
    swept = inv.sweep_files(root_sweep)
    assert "scripts/test_stage0_wf_only.py" in swept
    assert "scripts/test_stage0_matrix_only.py" in swept
    cov_sweep = inv.covered_files(root_sweep)
    assert cov_sweep["scripts/test_stage0_wf_only.py"] == "sweep"
    assert cov_sweep["scripts/test_stage0_matrix_only.py"] == "sweep"
    assert inv.check(root_sweep) == []


def test_sweep_runs_everything_not_exempt_by_default(tmp_path):
    wf = CMD_WORKFLOW + SWEEP_STEP
    files = {"scripts/test_one.py": "", "scripts/test_new.py": "", "scripts/test_red.py": ""}
    ex = [{"path": "scripts/test_red.py", "reason": "fails", "owner": "o"}]
    root = make_repo(tmp_path, files, wf, ex)
    assert run_check(root) == []
    cov = inv.covered_files(root, sources=(".github/workflows/branch-ci.yml",))
    assert cov["scripts/test_new.py"] == "sweep" and "scripts/test_red.py" not in cov
    assert inv.sweep_files(root, sources=(".github/workflows/branch-ci.yml",)) == ["scripts/test_new.py"]


def test_sweep_with_missing_shard_does_not_count(tmp_path):
    wf = CMD_WORKFLOW + SWEEP_STEP.replace("[0, 1]", "[0]")
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "scripts/test_new.py": ""}, wf)
    errors = run_check(root)
    assert any("must be exactly 0..1" in e for e in errors)
    assert any("scripts/test_new.py" in e for e in errors)


def test_shards_partition_every_file_exactly_once():
    files = [f"a/test_{i}.py" for i in range(200)]
    seen = [f for s in range(12) for f in files if inv.shard_of(f, 12) == s]
    assert sorted(seen) == sorted(files)


def test_real_repository_passes_guard():
    assert inv.check() == []


def test_real_workflow_sweep_is_wired():
    ok, problems = inv._sweep_declared(inv.REPO_ROOT, inv.WORKFLOW_SOURCES)
    assert ok, problems


def test_real_persona_strategy_discovery_runs_in_named_vectorbt_job():
    target = "services/control-plane/persona/test_persona_strategy_discovery.py"
    named = inv.covered_files(inv.REPO_ROOT, with_sweep=False)
    assert named.get(target) == "whole"
    assert target not in inv.sweep_files(inv.REPO_ROOT)


@pytest.mark.parametrize("of,shards_str,ok", [
    (3, "[0, 1, 2]", True),
    (3, "[0, 1]", False),
    (3, "[0, 2]", False),
    (3, "[0, 1, 2, 3]", False),
    (2, "[0, 1, 2]", False),
])
def test_sweep_three_shards_matrix_coverage_and_mismatch_detection(tmp_path, of, shards_str, ok):
    sweep = (
        SWEEP_STEP
        .replace("[0, 1]", shards_str)
        .replace("--of 2", f"--of {of}")
    )
    wf = CMD_WORKFLOW + sweep
    root = make_repo(tmp_path, {"scripts/test_one.py": "", "scripts/test_new.py": ""}, wf)
    errors = run_check(root)
    if ok:
        assert errors == []
    else:
        assert any(f"must be exactly 0..{of - 1}" in e for e in errors)
        assert any("scripts/test_new.py" in e for e in errors)


def _workflow_job_block(workflow_text: str, job_id: str) -> str:
    m = re.search(rf"(?m)^  {re.escape(job_id)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\s*$|\Z)", workflow_text, re.S)
    assert m, f"job {job_id!r} not found in branch-ci.yml"
    return m.group(1)


def _workflow_step_block(job_block: str, step_name: str) -> str:
    m = re.search(
        rf"(?m)^      - name: {re.escape(step_name)}\n(.*?)(?=^      - (?:name|uses): |\Z)",
        job_block,
        re.S,
    )
    assert m, f"step {step_name!r} not found in job block"
    return m.group(1)


def test_real_workflow_test_sweep_three_shards_and_bounds():
    wf_text = (inv.REPO_ROOT / ".github/workflows/branch-ci.yml").read_text(encoding="utf-8")
    sweep = _workflow_job_block(wf_text, "test-sweep")
    assert re.search(r"(?m)^    timeout-minutes:\s*30\s*$", sweep)
    assert re.search(r"(?m)^      fail-fast:\s*false\s*$", sweep)
    assert re.search(r"(?m)^        shard:\s*\[0,\s*1,\s*2\]\s*$", sweep)

    install_step = _workflow_step_block(sweep, "Install test dependencies")
    assert re.search(r"(?m)^        timeout-minutes:\s*10\s*$", install_step)

    run_step = _workflow_step_block(sweep, "Run sweep shard")
    assert re.search(r"(?m)^        timeout-minutes:\s*25\s*$", run_step)
    m_run = re.search(r"(?m)^        run: \|\n((?:          .*\n?)+)", run_step)
    assert m_run, "Run sweep shard script block missing"
    run_cmd = [
        line.strip()
        for line in textwrap.dedent(m_run.group(1)).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert run_cmd == [
        "python3 scripts/ci_test_inventory.py run-shard --shard ${{ matrix.shard }} --of 3 --jobs 4 --batch-size 10 --timeout 600"
    ]

    agg = _workflow_job_block(wf_text, "service-suites")
    assert re.search(r"(?m)^    name:\s*Service suites\s*$", agg)
    m_needs = re.search(r"(?m)^    needs:\n((?:      - .+\n)+)", agg)
    assert m_needs, "service-suites needs block missing"
    needs = re.findall(r"(?m)^      - ([\w-]+)\s*$", m_needs.group(1))
    assert "test-sweep" in needs
    assert "test-inventory-guard" in needs

    m_leg = re.search(r"(?m)^          LEG_RESULTS:\s*>-\n((?:            .+\n)+)", agg)
    assert m_leg, "service-suites LEG_RESULTS block missing"
    legs = re.findall(r"needs\.([\w-]+)\.result", m_leg.group(1))
    assert "test-sweep" in legs
    assert "test-inventory-guard" in legs


def test_service_suites_aggregator_rejects_sweep_or_guard_non_success():
    wf_text = (inv.REPO_ROOT / ".github/workflows/branch-ci.yml").read_text(encoding="utf-8")
    agg = _workflow_job_block(wf_text, "service-suites")
    m_leg = re.search(r"(?m)^          LEG_RESULTS:\s*>-\n((?:            .+\n)+)", agg)
    assert m_leg, "service-suites LEG_RESULTS block missing"
    legs = re.findall(r"needs\.([\w-]+)\.result", m_leg.group(1))
    assert "test-sweep" in legs and "test-inventory-guard" in legs

    m_run = re.search(r"(?m)^        run: \|\n((?:          .*\n?)+)", agg)
    assert m_run, "service-suites run script block missing"
    run_script = textwrap.dedent(m_run.group(1))

    for docs_only in ("", "false"):
        all_ok = " ".join("success" for _ in legs)
        rc_ok = subprocess.run(
            ["bash", "-c", run_script],
            env={"LEG_RESULTS": all_ok, "DOCS_ONLY": docs_only, "PATH": "/usr/bin:/bin"},
            capture_output=True,
        ).returncode
        assert rc_ok == 0

        for target in ("test-sweep", "test-inventory-guard"):
            for bad in ("failure", "cancelled", "skipped"):
                results = " ".join(bad if name == target else "success" for name in legs)
                rc = subprocess.run(
                    ["bash", "-c", run_script],
                    env={"LEG_RESULTS": results, "DOCS_ONLY": docs_only, "PATH": "/usr/bin:/bin"},
                    capture_output=True,
                ).returncode
                assert rc == 1, f"expected failure for {target}={bad} (docs_only={docs_only!r})"


def test_real_sweep_three_shards_partition_matches_total_file_count():
    all_files = inv.sweep_files(inv.REPO_ROOT)
    assert all_files

    split_2 = [[f for f in all_files if inv.shard_of(f, 2) == s] for s in range(2)]
    split_3 = [[f for f in all_files if inv.shard_of(f, 3) == s] for s in range(3)]

    flat_2 = [f for bucket in split_2 for f in bucket]
    flat_3 = [f for bucket in split_3 for f in bucket]

    assert sorted(flat_2) == sorted(all_files)
    assert sorted(flat_3) == sorted(all_files)
    assert len(flat_3) == len(set(flat_3))
    assert len(flat_3) == len(flat_2) == len(all_files)
    assert all(bucket for bucket in split_3)


def test_heavy_solo_order_spreads_across_shards_and_schedules_first():
    assert len(inv.HEAVY_SOLO_ORDER) == len(inv.HEAVY_SOLO_FILES)
    for path in inv.HEAVY_SOLO_ORDER:
        assert (inv.REPO_ROOT / path).is_file(), f"missing heavy solo file: {path}"

    assert {inv.shard_of(p, 3) for p in inv.HEAVY_SOLO_ORDER[:3]} == {0, 1, 2}

    for shards in (1, 2, 3, 4):
        counts = [sum(1 for p in inv.HEAVY_SOLO_ORDER if inv.shard_of(p, shards) == s) for s in range(shards)]
        assert max(counts) - min(counts) <= 1, f"unbalanced heavy counts for shards={shards}: {counts}"

    for bad in (0, -1):
        with pytest.raises(ValueError):
            inv.shard_of("scripts/test_one.py", bad)

    sample = [
        "pkg/test_regular.py",
        inv.HEAVY_SOLO_ORDER[4],
        inv.HEAVY_SOLO_ORDER[0],
        inv.HEAVY_SOLO_ORDER[2],
    ]
    planned = inv.plan_batches(sample, batch_size=10)
    assert planned == [
        [inv.HEAVY_SOLO_ORDER[0]],
        [inv.HEAVY_SOLO_ORDER[2]],
        [inv.HEAVY_SOLO_ORDER[4]],
        ["pkg/test_regular.py"],
    ]


TW_REFRESH = "scripts/test_dev_tw_market_refresh.py"
WORKER_WORKSPACE = ".orchestrator/rewrite/test_worker_workspace.py"


def test_workspace_split_covers_real_dispatch_tests_once(monkeypatch):
    assert inv.shard_of(WORKER_WORKSPACE, 3) == 2
    assert inv.plan_batches([WORKER_WORKSPACE, "scripts/test_other.py"]) == [
        [WORKER_WORKSPACE], ["scripts/test_other.py"],
    ]
    collected = []
    real_pytest = inv._pytest

    def observe(root, args, timeout):
        rc, out = real_pytest(root, args, timeout)
        collected.extend(line for line in out.splitlines() if line.startswith(WORKER_WORKSPACE + "::"))
        return rc, out

    monkeypatch.setattr(inv, "_pytest", observe)
    parts = inv._collect_parts(inv.REPO_ROOT, WORKER_WORKSPACE, 600)
    assert len(parts) == 3 and all(parts)
    nodes = [node for part in parts for node in part]
    assert sorted(nodes) == sorted(collected)
    assert len(nodes) == len(set(nodes))


def test_refresh_split_runs_every_collected_node_once(tmp_path, monkeypatch):
    # Exercise real pytest collection and selection, including spaces in IDs
    # and a new test that leaves the three groups uneven.
    source = """
        import pytest

        @pytest.mark.parametrize("value", range(6), ids=lambda v: f"case {v}")
        def test_refresh(value):
            assert value >= 0

        def test_new():
            pass
    """
    neighbors = ["scripts/test_a.py", "scripts/test_b.py"]
    files = {path: "def test_ok(): pass" for path in neighbors}
    files[TW_REFRESH] = textwrap.dedent(source)
    root = make_repo(tmp_path, files, SWEEP_STEP)
    assert inv.shard_of(TW_REFRESH, 3) == 1
    assert inv.plan_batches(list(files)) == [[TW_REFRESH], neighbors]

    collected = []
    selections = []
    real_pytest = inv._pytest

    def observe(root, args, timeout):
        assert timeout == 600
        rc, out = real_pytest(root, args, timeout)
        if "--collect-only" in args:
            collected.extend(line for line in out.splitlines() if line.startswith(TW_REFRESH + "::"))
        else:
            selections.append(args)
        return rc, out

    monkeypatch.setattr(inv, "_pytest", observe)
    results = tmp_path / "results.json"
    assert inv.run_shard(1, 3, 2, 600, str(results), only=list(files), root=root) == 0
    assert len(collected) == len(set(collected)) == 7
    assert sorted(selections) == sorted(collected[i::3] for i in range(3))
    rows = json.loads(results.read_text())
    assert [r["file"] for r in rows] == sorted(files)
    assert all(r["ok"] for r in rows)
    assert all(r["batched"] for r in rows if r["file"] in neighbors)
    refresh = next(r for r in rows if r["file"] == TW_REFRESH)
    assert len(re.findall(r"part [123]: [\d.]+s \d+ passed", refresh["summary"])) == 3


@pytest.mark.parametrize("index,rc", [(0, 1), (1, 5), (2, -9)])
def test_refresh_any_failed_empty_or_timed_out_part_fails_file(tmp_path, monkeypatch, index, rc):
    nodes = [f"{TW_REFRESH}::test_{i}" for i in range(3)]
    calls = []

    def fake_pytest(root, args, timeout):
        assert timeout == 600
        if "--collect-only" in args:
            return 0, "\n".join(nodes + ["3 tests collected in 0.1s"])
        calls.extend(args)
        if args == [nodes[index]]:
            return rc, {1: f"FAILED {nodes[index]} - boom", 5: "no tests ran", -9: "TIMEOUT after 600s"}[rc]
        return 0, "1 passed"

    monkeypatch.setattr(inv, "_pytest", fake_pytest)
    results = tmp_path / "results.json"
    assert inv.run_shard(1, 3, 1, 600, str(results), only=[TW_REFRESH], root=tmp_path) == 1
    assert calls == nodes
    row, = json.loads(results.read_text())
    assert row["file"] == TW_REFRESH and not row["ok"] and row["rc"] == rc
    assert row["failed"] == ([nodes[index]] if rc == 1 else [])
    assert row["output"] in row["summary"]


@pytest.mark.parametrize("rc,ids,count", [(5, "", 0), (2, "abc", 3), (0, "ab", 2), (0, "abb", 3), (0, "abc", 4)])
def test_refresh_invalid_collection_fails_without_running_parts(tmp_path, monkeypatch, rc, ids, count):
    def collect(root, args, timeout):
        assert "--collect-only" in args
        nodes = [f"{TW_REFRESH}::test_{i}" for i in ids]
        return rc, "\n".join(nodes + [f"{count} tests collected in 0.1s"])

    monkeypatch.setattr(inv, "_pytest", collect)
    results = tmp_path / "results.json"
    assert inv.run_shard(1, 3, 4, 600, str(results), only=[TW_REFRESH], root=tmp_path) == 1
    row, = json.loads(results.read_text())
    assert row["file"] == TW_REFRESH and not row["ok"]
    assert row["summary"] == "collection failed"
