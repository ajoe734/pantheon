"""Served-probe ancestry from the actual depth-one Dev checkout (DEV-STATE-PROBE-SHALLOW-ANCESTRY-20261213).

Real local Git only: a bare ``file://`` origin (so the transport is the real fetch protocol, not the local-clone
shortcut) and a consumer fetched ``--depth=1`` exactly like ``actions/checkout`` with ``fetch-depth: 1``.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_acceptance_stage as stage  # noqa: E402

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t", "GIT_TERMINAL_PROMPT": "0"}
AFTER_SERVED = 6  # commits after the served revision, as in the hosted failure (first-parent distance six)


def git(repo, *argv, check=True):
    done = subprocess.run(["git", "-C", str(repo), *argv], env=ENV, capture_output=True, text=True)
    if check and done.returncode:
        raise AssertionError(done.stderr)
    return done


def commit(work, name, content):
    """A PR-style merge onto dev (real dev is a first-parent line of merge commits), returning the merge."""
    git(work, "checkout", "-q", "-b", f"pr-{name}")
    (work / name).write_text(content)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", f"pr {name}")
    git(work, "checkout", "-q", "dev")
    git(work, "merge", "-q", "--no-ff", "-m", f"Merge {name}", f"pr-{name}")
    return git(work, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def world(tmp_path):
    work = tmp_path / "work"
    (work / "acceptance" / "probes").mkdir(parents=True)
    git(work, "init", "-q", "-b", "dev")
    probe = work / "acceptance" / "probes" / "st"
    probe.write_text("#!/bin/sh\n# acceptance-owner: OWN-ST\nexit 0\n")
    probe.chmod(0o755)
    (work / "acceptance" / "helper.py").write_text("VALUE = 1\n")
    (work / "acceptance" / "state_probes.json").write_text(json.dumps(
        {"schemaVersion": stage.STATE_PROBES_SCHEMA, "probes": [{"id": "st", "owner": "OWN-ST", "reason": "r"}]}))
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "base")
    served = commit(work, "served.txt", "served\n")
    for i in range(AFTER_SERVED - 1):
        commit(work, f"c{i}.txt", "x\n")
    tip = commit(work, "tip.txt", "tip\n")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=ENV, check=True)
    git(work, "push", "-q", f"file://{origin}", "dev:dev")
    return {"tmp": tmp_path, "work": work, "origin": origin, "served": served, "tip": tip}


def shallow_checkout(world, name="checkout"):
    """The daily workflow's checkout: depth-one fetch of the commit, detached at it."""
    repo = world["tmp"] / name
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", f"file://{world['origin']}")
    git(repo, "fetch", "-q", "--no-tags", "--depth=1", "origin", "+refs/heads/dev:refs/remotes/origin/dev")
    git(repo, "checkout", "-q", "--force", "refs/remotes/origin/dev")
    assert git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    assert git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"
    return repo


class Counting:
    """Real runner that records every git fetch so round trips and depth stay bounded."""
    def __init__(self):
        self.fetches = []
        self.fetch_codes = []

    def __call__(self, argv, env, timeout):
        code, out = stage._run(argv, env, timeout)
        if "fetch" in argv:
            self.fetches.append(argv)
            self.fetch_codes.append(code)
        return code, out


def test_unchanged_tip_shallow_checkout_supplies_served_probes(world):
    repo, runner = shallow_checkout(world), Counting()
    probes, state, info = stage.load_served_probes(world["served"], repo=repo, dest=world["tmp"] / "w", runner=runner)
    assert info == {"probeRevision": world["served"], "probeSource": "served-revision"}
    assert [p["name"] if "name" in p else Path(p["path"]).name for p in probes] == ["st"]
    assert set(state) == {"st"}
    tree = world["tmp"] / "w" / "tree"
    assert (tree / "acceptance" / "helper.py").is_file()  # acceptance imports ride along
    assert (tree / stage.STATE_PROBES_PATH).is_file()  # manifest of the served revision
    assert len(runner.fetches) == 1  # one bounded round trip
    fetch = runner.fetches[0]
    assert f"--depth={stage.PROBE_SOURCE_FETCH_DEPTH}" in fetch and stage.PROBE_SOURCE_FETCH_DEPTH <= 1000
    assert world["served"] not in fetch  # no arbitrary raw-SHA want next to the dev line
    assert "--unshallow" not in fetch and not any(a.startswith("--deepen") for a in fetch)


def test_old_request_shape_is_the_false_negative(world):
    """Causality: dev refspec plus the raw served SHA in one depth fetch returns 0 but does not deepen."""
    repo = shallow_checkout(world)
    git(repo, "fetch", "-q", "--no-tags", "--depth=1000", "origin", "+refs/heads/dev:refs/remotes/origin/dev",
        world["served"])
    ancestor = git(repo, "merge-base", "--is-ancestor", world["served"], "refs/remotes/origin/dev", check=False)
    assert ancestor.returncode == 1  # the served commit really is an ancestor of origin/dev, yet unseen
    full = git(world["work"], "merge-base", "--is-ancestor", world["served"], world["tip"], check=False)
    assert full.returncode == 0


def test_different_tip_shallow_checkout_supplies_served_probes(world):
    repo = shallow_checkout(world)  # checkout at the older tip; dev has since advanced
    work = world["work"]
    newer = commit(work, "newer.txt", "n\n")
    git(work, "push", "-q", f"file://{world['origin']}", "dev:dev")
    assert git(repo, "rev-parse", "HEAD").stdout.strip() != newer
    source = stage.materialize_probe_source(world["served"], repo=repo, dest=world["tmp"] / "w", runner=Counting())
    assert source["source"] == "served-revision" and Path(source["state_probes"]).is_file()


def test_served_equal_checkout_still_uses_the_checkout_without_network(world):
    repo, runner = shallow_checkout(world), Counting()
    source = stage.materialize_probe_source(world["tip"], repo=repo, dest=world["tmp"] / "w", runner=runner)
    assert source["source"] == "checkout" and runner.fetches == []


def test_off_line_commit_present_locally_is_rejected(world):
    repo = shallow_checkout(world)
    git(world["work"], "checkout", "-q", "-b", "side", world["served"])
    (world["work"] / "side.txt").write_text("side\n")
    git(world["work"], "add", "-A")
    git(world["work"], "commit", "-q", "-m", "side")
    side = git(world["work"], "rev-parse", "HEAD").stdout.strip()
    git(world["work"], "checkout", "-q", "dev")
    git(world["work"], "push", "-q", f"file://{world['origin']}", "side:refs/heads/side")
    git(repo, "fetch", "-q", "--no-tags", "--depth=1", "origin", "refs/heads/side:refs/remotes/origin/side")
    assert git(repo, "cat-file", "-e", f"{side}^{{commit}}", check=False).returncode == 0  # present locally
    with pytest.raises(stage.ProbeSourceUnavailable, match="not on the repository dev line"):
        stage.materialize_probe_source(side, repo=repo, dest=world["tmp"] / "w", runner=Counting())
    assert not (world["tmp"] / "w" / "tree").exists()  # nothing extracted


def test_unknown_commit_is_rejected(world):
    repo = shallow_checkout(world)
    with pytest.raises(stage.ProbeSourceUnavailable):
        stage.materialize_probe_source("1" * 40, repo=repo, dest=world["tmp"] / "w", runner=Counting())


def test_invalid_identity_fails_closed_before_any_git(world):
    repo, runner = shallow_checkout(world), Counting()
    for bad in ("", "abc", "g" * 40, world["served"][:12], world["served"].upper() + "0"):
        with pytest.raises(stage.ProbeSourceUnavailable, match="40-hex"):
            stage.materialize_probe_source(bad, repo=repo, dest=world["tmp"] / "w", runner=runner)
    assert runner.fetches == []


def test_unreachable_origin_is_inconclusive_not_a_pass(world):
    repo, runner = shallow_checkout(world), Counting()
    git(repo, "remote", "set-url", "origin", f"file://{world['tmp']}/missing.git")
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=lambda url: ({"bffCommit": world["served"], "frontendSha": "f" * 40}
                           if url.endswith("deployment.json") else {"source_commit_sha": world["served"]}),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=world["tmp"] / "w", runner=runner))
    assert len(runner.fetches) == 1 and runner.fetch_codes[0] != 0  # one real fetch, and it failed
    assert outcome["status"] == "pending" and outcome["reason"] == "probe_source_unavailable"
    assert outcome["results"] == []


def test_served_beyond_the_bounded_depth_is_unavailable_not_unbounded(world, monkeypatch):
    monkeypatch.setattr(stage, "PROBE_SOURCE_FETCH_DEPTH", 2)  # served is six commits back
    repo, runner = shallow_checkout(world), Counting()
    with pytest.raises(stage.ProbeSourceUnavailable):
        stage.materialize_probe_source(world["served"], repo=repo, dest=world["tmp"] / "w", runner=runner)
    assert len(runner.fetches) == 1
