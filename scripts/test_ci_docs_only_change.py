"""CI-DOCS-ONLY-PR-SKIP-HEAVY-20261201: markdown-only pull requests skip test jobs.

The classifier runs against throwaway git repositories whose merge commit has
the same shape as GitHub's pull request merge ref. The workflow tests read the
two workflow files and evaluate the job conditions they actually contain.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import ci_docs_only_change as docs

ROOT = Path(__file__).resolve().parents[1]
BRANCH_CI = ROOT / ".github" / "workflows" / "branch-ci.yml"
STAGE0_CI = ROOT / ".github" / "workflows" / "stage-0-ci.yml"
REQUIRED_UNGUARDED = {"trailers", "generated-files"}
TEST_JOBS_AFTER_GATES = {
    "service-suites-postgres", "service-suites-heavy", "service-suites-runtime",
    "service-suites-misc", "test-sweep", "research-suite",
}
TEST_JOBS_WITHOUT_GATES = {"packaging", "test-inventory-guard"}
# Smoke always starts (the reader guard must run on every pull request); on a
# docs-only answer only these of its steps run.
SMOKE_DOCS_ONLY_STEPS = ["actions/checkout@v6", "Prepare merged PR tree", "actions/setup-python@v6",
                         "Classify docs-only change", "Install test dependencies",
                         "Build-input reader inventory guard"]
# Gated on steps.boundary outputs, which are empty when that step is skipped.
SMOKE_BOUNDARY_STEPS = {"Run tooling smoke gate", "Run tooling integration-authority gate",
                        "Run delivery diagnostics and exit-status regressions"}
SMOKE_FALLBACK_STEP = "Run product or mixed smoke gate"
DOCS_ONLY_STEP_IF = "steps.docs_only.outputs.docs_only != 'true'"


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


def write(root: Path, rel: str, text: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path):
    git(tmp_path, "init", "-q", "-b", "dev")
    git(tmp_path, "config", "user.email", "ci@example.invalid")
    git(tmp_path, "config", "user.name", "ci")
    write(tmp_path, "docs/operations/problem-register.md", "| a | b | c |\n")
    write(tmp_path, "docs/guide.md")
    write(tmp_path, "README.md")
    write(tmp_path, "services/app.py", "print('hello')\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")

    def pull_request(change) -> tuple[str, str]:
        """Commit ``change`` on a branch, then merge it like refs/pull/N/merge."""
        git(tmp_path, "checkout", "-q", "-b", "pr")
        change(tmp_path)
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", "pr")
        head = git(tmp_path, "rev-parse", "HEAD")
        git(tmp_path, "checkout", "-q", "dev")
        write(tmp_path, "services/other.py", "print('base moved')\n")  # base advanced
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", "base moved")
        git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge", "pr")
        return git(tmp_path, "rev-parse", "HEAD"), head

    def classify(change, event: str = "pull_request") -> dict:
        merge, head = pull_request(change)
        return docs.classify(event, merge, head, tmp_path)

    return tmp_path, classify


def test_markdown_only_change_under_docs_is_docs_only(repo):
    _, classify = repo
    result = classify(lambda r: write(r, "docs/guide.md", "new text\n"))
    assert result["docs_only"] is True
    assert result["files"] == ["docs/guide.md"]  # the base commit's own change is not counted


def test_new_top_level_and_review_evidence_markdown_is_docs_only(repo):
    _, classify = repo
    result = classify(lambda r: (write(r, "NOTES.md"),
                                 write(r, ".orchestrator/review-evidence/x.md")))
    assert result["docs_only"] is True


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule", ""])
def test_only_pull_requests_qualify(repo, event):
    _, classify = repo
    assert classify(lambda r: write(r, "docs/guide.md", "y\n"), event)["docs_only"] is False


def test_merge_that_is_not_of_the_pull_request_head_is_not_docs_only(repo):
    root, _ = repo
    git(root, "checkout", "-q", "-b", "pr")
    write(root, "docs/guide.md", "y\n")
    git(root, "commit", "-qam", "pr")
    head = git(root, "rev-parse", "HEAD")
    assert docs.classify("pull_request", "HEAD", head, root)["docs_only"] is False  # not a merge
    assert docs.classify("pull_request", "HEAD", "", root)["docs_only"] is False
    git(root, "checkout", "-q", "dev")
    git(root, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    assert docs.classify("pull_request", "HEAD", "0" * 40, root)["docs_only"] is False
    assert docs.classify("pull_request", "HEAD", head, root)["docs_only"] is True


@pytest.mark.parametrize("change", [
    lambda r: write(r, "services/app.py", "print('changed')\n"),
    lambda r: (write(r, "docs/guide.md", "y\n"), write(r, "docs/data.json", "{}\n")),
    lambda r: (r / "docs/guide.md").unlink(),
    lambda r: (r / "docs/guide.md").rename(r / "docs/moved.md"),
    lambda r: write(r, "docs/research/notes/idea.md"),
    lambda r: write(r, "docs/x/fixtures/case.md"),
    lambda r: write(r, "docs/tests/case.md"),
    lambda r: write(r, "services/research/README.md"),
    lambda r: write(r, "integrations/qlib/proof.md"),
], ids=["code", "markdown-and-json", "removed", "renamed", "distiller-notes", "fixtures",
        "tests-dir", "service-readme", "outside-docs"])
def test_changes_that_a_check_may_read_are_not_docs_only(repo, change):
    _, classify = repo
    assert classify(change)["docs_only"] is False


@pytest.mark.parametrize("reader,text", [
    ("scripts/check_docs.py", "Path('docs/guide.md').read_text()"),
    ("tests/test_guide.py", "ROOT / 'docs' / 'guide.md'"),  # by file name only
    ("config/sources.json", '{"doc": "docs/guide.md"}'),
    (".github/workflows/x.yml", "run: cat docs/guide.md"),
])
def test_markdown_named_by_a_non_markdown_file_is_not_docs_only(repo, reader, text):
    root, classify = repo
    write(root, reader, text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "reader")
    result = classify(lambda r: write(r, "docs/guide.md", "y\n"))
    assert result["docs_only"] is False
    assert reader in result["reason"]


def test_mentions_in_records_and_ownership_patterns_are_not_reads(repo):
    root, classify = repo
    write(root, "docs/deployment/evidence/T-1/evidence.json", '{"changed": ["docs/guide.md"]}')
    write(root, "docs/02-architecture/component-boundary.yaml", "paths:\n  - docs/guide.md\n")
    write(root, "docs/index.md", "see docs/guide.md\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "records")
    assert classify(lambda r: write(r, "docs/guide.md", "y\n"))["docs_only"] is True


def test_reviewed_data_only_mention_applies_to_its_file_pair_only(repo):
    root, classify = repo
    write(root, "scripts/test_auto_deploy_dev_pair.py", '"docs/operations/problem-register.md"\n')
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "fixture names")
    assert classify(lambda r: write(r, "docs/operations/problem-register.md", "| d | e | f |\n"))[
        "docs_only"] is True
    git(root, "reset", "-q", "--hard", "HEAD~2")  # drop the merge and the moved base
    write(root, "scripts/register_rows.py", "open('docs/operations/problem-register.md')\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "a real reader")
    git(root, "branch", "-q", "-D", "pr")
    assert classify(lambda r: write(r, "docs/operations/problem-register.md", "| g | h | i |\n"))[
        "docs_only"] is False


def test_the_classifier_and_its_tests_do_not_count_as_readers(repo):
    """Both name the register as an example; neither opens repository files."""
    root, classify = repo
    for rel in ("scripts/ci_docs_only_change.py", "scripts/test_ci_docs_only_change.py"):
        write(root, rel, (ROOT / rel).read_text(encoding="utf-8"))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "classifier")
    assert "docs/operations/problem-register.md" in (root / "scripts/ci_docs_only_change.py").read_text()
    result = classify(lambda r: write(r, "docs/operations/problem-register.md", "| j | k | l |\n"))
    assert result["docs_only"] is True, result


def test_no_file_in_this_repository_counts_as_a_reader_of_the_problem_register():
    """Register rows are most markdown-only pull requests. On 2026-12-03 a test
    fixture quoting a handoff note named the register (71cb53161), and register
    pull requests ran the whole suite until the pair was listed as data only."""
    named_by = docs.readers("docs/operations/problem-register.md")
    assert named_by == [], (
        f"{named_by} name docs/operations/problem-register.md, so every register pull "
        "request now runs the whole suite. If the file only quotes the path (a fixture, "
        "a note or an example), add the pair to DATA_ONLY_MENTIONS in "
        "scripts/ci_docs_only_change.py with the reason. If it really reads the "
        "register, delete this test in the same pull request and say why.")


def test_more_than_the_file_limit_is_not_docs_only(repo):
    _, classify = repo
    result = classify(lambda r: [write(r, f"docs/bulk/{i}.md") for i in range(docs.MAX_FILES + 1)])
    assert result["docs_only"] is False


def test_main_appends_the_github_output(tmp_path):
    out = tmp_path / "github_output"
    out.write_text("earlier=1\n")
    assert docs.main(["--event", "push", "--github-output", str(out)]) == 0
    assert out.read_text() == "earlier=1\ndocs_only=false\n"


# ---- workflow contract -------------------------------------------------------------

def evaluate(
    expr: str,
    results: dict[str, str],
    docs_only: str,
) -> bool:
    """Evaluate the condition subset these jobs use: !cancelled(), ==, != and &&."""
    body = expr.strip()
    body = body[3:-2].strip() if body.startswith("${{") else body
    assert set(re.findall(r"[a-z]+\(\)", body)) <= {"cancelled()"}, body
    body = body.replace("!cancelled()", "True")
    body = re.sub(r"needs\.([\w-]+)\.result", lambda m: repr(results[m.group(1)]), body)
    body = body.replace("needs.docs-only.outputs.docs_only", repr(docs_only))
    assert "needs." not in body and "github." not in body and "!(" not in body, body
    assert "||" not in body, body
    return bool(eval(body.replace("&&", " and ")))  # noqa: S307 - our own workflow file


class UniqueKeyLoader(yaml.SafeLoader):
    """GitHub rejects a workflow with a duplicate key; PyYAML keeps the last one."""

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        duplicates = sorted({str(k) for k in keys if keys.count(k) > 1})
        assert not duplicates, f"duplicate keys {duplicates} at line {node.start_mark.line + 1}"
        return super().construct_mapping(node, deep=deep)


def load_workflow(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)  # noqa: S506


@pytest.fixture(scope="module")
def branch_jobs() -> dict:
    return load_workflow(BRANCH_CI)["jobs"]


def test_every_branch_ci_job_is_classified(branch_jobs):
    assert set(branch_jobs) == (REQUIRED_UNGUARDED | TEST_JOBS_AFTER_GATES | TEST_JOBS_WITHOUT_GATES
                                | {"prepare-merge", "persona-owner-contract", "docs-only", "service-suites", "smoke",
                                   "publish-dispatch-status"})


def test_required_trailer_and_mirror_checks_always_run(branch_jobs):
    pin = branch_jobs["prepare-merge"]
    assert "if" not in pin and "needs" not in pin
    for job in REQUIRED_UNGUARDED:
        assert "if" not in branch_jobs[job] and branch_jobs[job]["needs"] == ["prepare-merge"]


def test_classifier_job_runs_only_for_pull_requests(branch_jobs):
    job = branch_jobs["docs-only"]
    assert job["if"] == "github.event_name == 'pull_request' || (github.event_name == 'workflow_dispatch' && inputs.pr_number != '')"
    assert job["outputs"]["docs_only"] == "${{ steps.classify.outputs.docs_only }}"
    run = next(s for s in job["steps"] if s.get("id") == "classify")["run"]
    assert "scripts/ci_docs_only_change.py" in run and '--github-output "$GITHUB_OUTPUT"' in run
    assert 'EVENT="pull_request"' in run and 'PR_HEAD_SHA="$EXPECTED_HEAD_SHA"' in run


@pytest.mark.parametrize("job", sorted(TEST_JOBS_AFTER_GATES | TEST_JOBS_WITHOUT_GATES))
def test_test_jobs_skip_only_on_a_docs_only_answer(branch_jobs, job):
    spec = branch_jobs[job]
    assert "prepare-merge" in spec["needs"]
    assert "docs-only" in spec["needs"]
    gates = sorted(REQUIRED_UNGUARDED) if job in TEST_JOBS_AFTER_GATES else []
    assert sorted(n for n in spec["needs"] if n not in {"prepare-merge", "docs-only"}) == gates
    passed = {"prepare-merge": "success", "trailers": "success", "generated-files": "success"}
    for classifier in ("success", "skipped", "failure"):
        results = dict(passed, **{"docs-only": classifier})
        # an empty output (push, skipped or failed classifier) runs the job
        assert evaluate(spec["if"], results, "") is True
        assert evaluate(spec["if"], results, "false") is True
    assert evaluate(spec["if"], dict(passed, **{"docs-only": "success"}), "true") is False
    # Failed prepare-merge blocks downstream test jobs so mismatched trees never run.
    assert evaluate(spec["if"], dict(passed, **{"prepare-merge": "failure", "docs-only": "success"}), "false") is False
    for gate in gates:  # unchanged: a failed gate still skips the tests
        assert evaluate(spec["if"], dict(passed, **{gate: "failure", "docs-only": "success"}),
                        "false") is False


def step_name(step: dict) -> str:
    return step.get("name") or step["uses"]


def step_runs(expr: str | None, docs_only: str, boundary: dict[str, str]) -> bool:
    """Evaluate a Smoke step condition: ==, !=, &&, || and parentheses over step outputs."""
    if expr is None:
        return True
    body = expr.replace("steps.docs_only.outputs.docs_only", repr(docs_only))
    body = re.sub(r"steps\.boundary\.outputs\.(\w+)", lambda m: repr(boundary.get(m.group(1), "")), body)
    assert "steps." not in body and "${{" not in body and not re.search(r"[a-z]+\(", body), body
    return bool(eval(body.replace("&&", " and ").replace("||", " or ")))  # noqa: S307


def test_smoke_starts_on_every_pull_request_so_the_reader_guard_runs(branch_jobs):
    from scripts.test_auto_deploy_dev_pair import _reader_guard_placement_errors

    smoke = branch_jobs["smoke"]
    assert "if" not in smoke and smoke["needs"] == ["prepare-merge", "trailers", "generated-files"]
    assert _reader_guard_placement_errors(load_workflow(BRANCH_CI)) == []


def test_smoke_runs_only_the_install_and_reader_guard_on_a_docs_only_answer(branch_jobs):
    steps = branch_jobs["smoke"]["steps"]
    names = [step_name(s) for s in steps]
    classify = steps[names.index("Classify docs-only change")]
    assert classify.get("id") == "docs_only" and classify.get("continue-on-error") is True
    assert "scripts/ci_docs_only_change.py" in classify["run"]
    assert '--github-output "$GITHUB_OUTPUT"' in classify["run"]
    boundary_index = next(i for i, s in enumerate(steps) if s.get("id") == "boundary")
    for i, step in enumerate(steps):
        name = names[i]
        if name in SMOKE_DOCS_ONLY_STEPS:
            assert "if" not in step, name
            continue
        cond = step.get("if") or ""
        assert i > names.index("Classify docs-only change"), name
        if name in SMOKE_BOUNDARY_STEPS:
            assert i > boundary_index and cond.startswith("steps.boundary.outputs."), name
            assert "||" not in cond and "!=" not in cond, name
        elif name == SMOKE_FALLBACK_STEP:
            assert cond.startswith(DOCS_ONLY_STEP_IF + " && (") and cond.endswith(")"), cond
        else:
            assert cond == DOCS_ONLY_STEP_IF, name
    # docs-only: the boundary step is skipped, so its outputs are empty
    ran = [names[i] for i, s in enumerate(steps) if step_runs(s.get("if"), "true", {})]
    assert ran == SMOKE_DOCS_ONLY_STEPS
    # any other answer (push, failed or empty classifier, false) runs every step as before
    for answer in ("", "false"):
        for boundary in ({"product_touched": "true"}, {"development_tooling_touched": "true"},
                         {"delivery_touched": "true", "development_tooling_touched": "true"},
                         {"product_touched": "false", "development_tooling_touched": "false"}):
            ran = {names[i] for i, s in enumerate(steps) if step_runs(s.get("if"), answer, boundary)}
            assert set(names) - SMOKE_BOUNDARY_STEPS - {SMOKE_FALLBACK_STEP} <= ran
            fallback = (boundary.get("product_touched") == "true"
                        or (boundary.get("development_tooling_touched") != "true"
                            and boundary.get("product_touched") != "true"))
            assert (SMOKE_FALLBACK_STEP in ran) is fallback
            assert ("Run delivery diagnostics and exit-status regressions" in ran) is (
                boundary.get("delivery_touched") == "true")


def run_aggregator(branch_jobs, leg_results: str, docs_only: str) -> int:
    step = branch_jobs["service-suites"]["steps"][0]
    env = {"LEG_RESULTS": leg_results, "DOCS_ONLY": docs_only, "PATH": "/usr/bin:/bin"}
    return subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True).returncode


def test_service_suites_accepts_skipped_legs_only_for_docs_only(branch_jobs):
    spec = branch_jobs["service-suites"]
    assert spec["if"] == "${{ always() }}"
    legs = set(spec["needs"]) - {"docs-only", "prepare-merge", "persona-owner-contract"}
    leg_expr = spec["steps"][0]["env"]["LEG_RESULTS"]
    assert {f"${{{{ needs.{leg}.result }}}}" for leg in legs} <= set(re.findall(r"\$\{\{[^}]+\}\}", leg_expr))
    assert "needs.*" not in leg_expr and "docs-only.result" not in leg_expr
    success = ["success"] * len(legs)
    skipped = ["skipped"] * len(legs)
    assert run_aggregator(branch_jobs, " ".join(success), "") == 0
    assert run_aggregator(branch_jobs, " ".join(skipped), "true") == 0
    assert run_aggregator(branch_jobs, " ".join(["success", *skipped[1:]]), "true") == 0
    # Counterexample: skipped legs on a non-docs-only PR dispatch (or push) must fail.
    assert run_aggregator(branch_jobs, " ".join(skipped), "false") == 1
    assert run_aggregator(branch_jobs, " ".join(skipped), "") == 1
    for bad in ("failure", "cancelled"):
        assert run_aggregator(branch_jobs, " ".join([bad, *skipped[1:]]), "true") == 1
    for answer in ("", "false", "true"):
        assert run_aggregator(branch_jobs, " ".join(success[1:]), answer) == 1
        assert run_aggregator(branch_jobs, "", answer) == 1


@pytest.mark.parametrize("job", ["packaging", "research-suite"])
def test_dev_pull_requests_run_the_same_jobs_as_dev_pushes(branch_jobs, job):
    """CI-DEV-PR-SAME-JOB-SET-20261212: the condition reads no event or base branch."""
    condition = branch_jobs[job]["if"]
    assert "github." not in condition
    passed = {"prepare-merge": "success", "trailers": "success", "generated-files": "success", "docs-only": "success"}
    assert evaluate(condition, passed, "false") is True  # non docs-only dev pull request
    assert evaluate(condition, passed, "true") is False  # docs-only dev pull request


@pytest.mark.parametrize("leg", sorted(TEST_JOBS_AFTER_GATES | TEST_JOBS_WITHOUT_GATES))
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
@pytest.mark.parametrize("docs_only", ["", "false"])
def test_service_suites_fails_when_any_required_leg_does_not_succeed(branch_jobs, leg, result, docs_only):
    spec = branch_jobs["service-suites"]
    assert leg in spec["needs"]
    leg_expr = spec["steps"][0]["env"]["LEG_RESULTS"]
    names = re.findall(r"needs\.([\w-]+)\.result", leg_expr)
    assert sorted(names) == sorted(set(spec["needs"]) - {"docs-only", "prepare-merge", "persona-owner-contract"})
    results = " ".join(result if name == leg else "success" for name in names)
    assert run_aggregator(branch_jobs, results, docs_only) == 1
    assert run_aggregator(branch_jobs, " ".join("success" for _ in names), docs_only) == 0


def test_stage0_baseline_skips_only_on_a_docs_only_answer():
    jobs = load_workflow(STAGE0_CI)["jobs"]
    discover = jobs["discover"]
    assert discover["outputs"]["docs_only"] == "${{ steps.docs_only.outputs.docs_only }}"
    step = next(s for s in discover["steps"] if s.get("id") == "docs_only")
    assert "scripts/ci_docs_only_change.py" in step["run"]
    assert "--event \"$EVENT\"" in step["run"]
    assert jobs["baseline"]["if"].endswith("&& needs.discover.outputs.docs_only != 'true' }}")


def test_prepare_merge_failure_fails_service_suites_and_blocks_old_workflow_green(branch_jobs):
    docs_job = branch_jobs["docs-only"]
    assert "prepare-merge" in docs_job["needs"]
    assert "always()" not in docs_job.get("if", "")

    service_legs = sorted(set(branch_jobs["service-suites"]["needs"]) - {"docs-only", "prepare-merge", "persona-owner-contract"})
    assert len(service_legs) == 8
    failed_pin = {
        "prepare-merge": "failure",
        "trailers": "skipped",
        "generated-files": "skipped",
        "docs-only": "skipped",
    }
    for leg in service_legs:
        assert evaluate(branch_jobs[leg]["if"], failed_pin, "") is False, leg

    assert run_aggregator(branch_jobs, " ".join(["skipped"] * len(service_legs)), "") == 1


@pytest.mark.parametrize(
    "event_name,pr_number,prepare_result,matched,contract_result,expected_rc",
    [
        ("workflow_dispatch", "9399", "success", "true", "success", 0),
        ("workflow_dispatch", "9399", "success", "true", "failure", 1),
        ("workflow_dispatch", "9399", "success", "true", "cancelled", 1),
        ("workflow_dispatch", "9399", "success", "true", "skipped", 1),
        ("workflow_dispatch", "9399", "success", "true", "", 1),
        ("workflow_dispatch", "9399", "success", "false", "skipped", 0),
        ("workflow_dispatch", "9399", "success", "false", "success", 0),
        ("workflow_dispatch", "9399", "success", "false", "failure", 1),
        ("workflow_dispatch", "9399", "success", "", "skipped", 1),
        ("workflow_dispatch", "9399", "success", "maybe", "skipped", 1),
        ("workflow_dispatch", "9399", "failure", "false", "skipped", 1),
        ("push", "", "success", "", "skipped", 0),
        ("push", "", "success", "", "failure", 1),
        ("pull_request", "", "success", "", "skipped", 0),
        ("workflow_dispatch", "", "success", "", "skipped", 0),
    ],
)
def test_service_suites_enforces_persona_owner_contract_step_when_matched(
    branch_jobs, event_name, pr_number, prepare_result, matched, contract_result, expected_rc
):
    step = next(
        s
        for s in branch_jobs["service-suites"]["steps"]
        if s.get("name") == "Require Persona Owner Contract when path-matched"
    )
    env = {
        "EVENT_NAME": event_name,
        "PR_NUMBER": pr_number,
        "PREPARE_RESULT": prepare_result,
        "MATCHED": matched,
        "CONTRACT_RESULT": contract_result,
        "PATH": "/usr/bin:/bin",
    }
    rc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True).returncode
    assert rc == expected_rc


def test_publish_dispatch_status_job_contract_and_least_privilege(branch_jobs):
    wf = load_workflow(BRANCH_CI)
    assert wf["permissions"] == {"contents": "read"}
    job = branch_jobs["publish-dispatch-status"]
    assert job["name"] == "Publish PR full CI status"
    assert job["if"] == "${{ always() && github.event_name == 'workflow_dispatch' && inputs.pr_number != '' }}"
    assert job["permissions"] == {"statuses": "write"}
    assert job["needs"] == ["prepare-merge", "smoke", "service-suites"]
    for step in job["steps"]:
        assert "checkout" not in str(step.get("uses") or "").lower()
    assert job["timeout-minutes"] == 5


@pytest.mark.parametrize(
    "prepare_result,smoke_result,suites_result,expected_rc,expected_posts",
    [
        (
            "success",
            "success",
            "success",
            0,
            [("Smoke acceptance", "success"), ("Service suites", "success")],
        ),
        (
            "success",
            "success",
            "failure",
            0,
            [("Smoke acceptance", "success"), ("Service suites", "failure")],
        ),
        (
            "success",
            "skipped",
            "failure",
            0,
            [("Service suites", "failure")],
        ),
        ("success", "cancelled", "cancelled", 0, []),
        ("failure", "skipped", "failure", 1, []),
    ],
)
def test_publish_dispatch_status_script_posts_only_verified_results(
    branch_jobs, tmp_path, prepare_result, smoke_result, suites_result, expected_rc, expected_posts
):
    step = branch_jobs["publish-dispatch-status"]["steps"][0]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "gh_calls.log"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "{log_file}"
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    head = "a" * 40
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GH_TOKEN": "fake",
        "REPO": "ajoe734/pantheon",
        "SERVER_URL": "https://github.com",
        "RUN_ID": "52053256628",
        "HEAD_SHA": head,
        "EXPECTED_HEAD_SHA": head,
        "PR_NUMBER": "9399",
        "BASE_REF": "dev",
        "PREPARE_RESULT": prepare_result,
        "SMOKE_RESULT": smoke_result,
        "SUITES_RESULT": suites_result,
        "STATUS_RETRY_SLEEP_SECONDS": "0",
    }
    proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert proc.returncode == expected_rc, proc.stderr
    lines = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
    assert len(lines) == len(expected_posts), lines
    for line, (context, state) in zip(lines, expected_posts):
        assert f"repos/ajoe734/pantheon/statuses/{head}" in line
        assert f"context={context}" in line
        assert f"state={state}" in line
        assert "https://github.com/ajoe734/pantheon/actions/runs/52053256628" in line


@pytest.mark.parametrize(
    "overrides",
    [
        {"HEAD_SHA": "b" * 40},
        {"EXPECTED_HEAD_SHA": "bad-sha"},
        {"PR_NUMBER": "not-numeric"},
        {"BASE_REF": "master"},
    ],
)
def test_publish_dispatch_status_refuses_mismatched_inputs(branch_jobs, tmp_path, overrides):
    step = branch_jobs["publish-dispatch-status"]["steps"][0]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "gh_calls.log"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{log_file}"
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    head = "a" * 40
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GH_TOKEN": "fake",
        "REPO": "ajoe734/pantheon",
        "SERVER_URL": "https://github.com",
        "RUN_ID": "52053256628",
        "HEAD_SHA": head,
        "EXPECTED_HEAD_SHA": head,
        "PR_NUMBER": "9399",
        "BASE_REF": "dev",
        "PREPARE_RESULT": "success",
        "SMOKE_RESULT": "success",
        "SUITES_RESULT": "success",
        "STATUS_RETRY_SLEEP_SECONDS": "0",
        **overrides,
    }
    proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert proc.returncode == 1
    assert not log_file.exists()


@pytest.mark.parametrize("fail_count,expected_rc", [(1, 0), (3, 1)])
def test_publish_dispatch_status_retries_transient_errors_and_fails_loudly(
    branch_jobs, tmp_path, fail_count, expected_rc
):
    step = branch_jobs["publish-dispatch-status"]["steps"][0]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter_file = tmp_path / "attempts"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
n=0
if [[ -f "{counter_file}" ]]; then n="$(cat "{counter_file}")"; fi
n=$(( n + 1 ))
echo "$n" > "{counter_file}"
if (( n <= {fail_count} )); then
  echo "HTTP 502 Bad Gateway" >&2
  exit 1
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    head = "a" * 40
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GH_TOKEN": "fake",
        "REPO": "ajoe734/pantheon",
        "SERVER_URL": "https://github.com",
        "RUN_ID": "52053256628",
        "HEAD_SHA": head,
        "EXPECTED_HEAD_SHA": head,
        "PR_NUMBER": "9399",
        "BASE_REF": "dev",
        "PREPARE_RESULT": "success",
        "SMOKE_RESULT": "success",
        "SUITES_RESULT": "success",
        "STATUS_RETRY_SLEEP_SECONDS": "0",
    }
    proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert proc.returncode == expected_rc, proc.stderr
    attempts = int(counter_file.read_text(encoding="utf-8").strip())
    if fail_count == 1:
        assert attempts == 3  # 2 for Smoke (1 fail + 1 pass) + 1 for Service suites
    else:
        assert attempts == 3  # 3 failed attempts on Smoke -> abort non-zero
