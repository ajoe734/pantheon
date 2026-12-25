"""Throwaway container labels, the hourly reaper, and the guard against unlabelled starts."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import disposable_container as dc  # noqa: E402

REAPER = ROOT / "deploy/dev-host/reap_disposable_containers.sh"


def _labels(args: list[str]) -> dict[str, str]:
    assert args[::2] == ["--label"] * (len(args) // 2)
    return dict(value.split("=", 1) for value in args[1::2])


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


# --- labels and command line -------------------------------------------------


def test_label_args_default_to_six_hours(monkeypatch):
    monkeypatch.setattr(dc.time, "time", lambda: 1_000_000.0)
    assert _labels(dc.label_args("unit")) == {
        dc.PURPOSE_LABEL: "unit",
        dc.EXPIRES_LABEL: str(1_000_000 + 6 * 3600),
    }
    assert _labels(dc.label_args("unit", 72))[dc.EXPIRES_LABEL] == str(1_000_000 + 72 * 3600)


@pytest.mark.parametrize("hours", [72.01, 1000, 0, -1, float("nan"), float("inf")])
def test_label_args_refuse_hours_outside_range(hours):
    with pytest.raises(ValueError):
        dc.label_args("unit", hours)


def _cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    _write_executable(tmp_path / "docker", '#!/bin/sh\nprintf "%s\\n" "$@"\n')
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/disposable_container.py"), *args],
        capture_output=True, text=True, env=env,
    )


def test_command_line_runs_docker_with_labels_and_passes_arguments_through(tmp_path):
    result = _cli(tmp_path, "by-hand", "2", "-d", "-e", "A=b c", "postgres:16-alpine")
    assert result.returncode == 0, result.stderr
    argv = result.stdout.splitlines()
    assert argv[:3] == ["run", "--label", f"{dc.PURPOSE_LABEL}=by-hand"]
    assert argv[4].startswith(f"{dc.EXPIRES_LABEL}=")
    assert argv[5:] == ["-d", "-e", "A=b c", "postgres:16-alpine"]


@pytest.mark.parametrize("args", [("by-hand", "73", "img"), ("by-hand", "soon", "img"), ("by-hand", "2"), ()])
def test_command_line_refuses_bad_input_without_starting_anything(tmp_path, args):
    result = _cli(tmp_path, *args)
    assert result.returncode == 2
    assert result.stdout == ""


# --- reaper rules, against a recording docker double -------------------------

FAKE_DOCKER = """#!{python}
import json, sys
from pathlib import Path
state = json.loads(Path({state!r}).read_text())
args = sys.argv[1:]
with open({log!r}, "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "ps":
    print("\\n".join(state["containers"]))
elif args[0] == "inspect":
    value = state["containers"][args[-1]]
    if value == "GONE":
        sys.exit(1)
    print(value)
elif args[0] == "rm" and args[-1] in state["fail_rm"]:
    sys.exit(1)
"""


def _reap(tmp_path: Path, containers: dict[str, str], fail_rm: tuple[str, ...] = ()):
    state, log = tmp_path / "state.json", tmp_path / "calls.jsonl"
    state.write_text(json.dumps({"containers": containers, "fail_rm": list(fail_rm)}))
    _write_executable(tmp_path / "docker", FAKE_DOCKER.format(python=sys.executable, state=str(state), log=str(log)))
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(REAPER)], capture_output=True, text=True, env=env, timeout=60)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    return result, calls


def _removed(calls: list[list[str]]) -> list[str]:
    removals = [c for c in calls if c[0] == "rm"]
    assert all(c[:-1] == ["rm", "--force", "--volumes"] for c in removals), removals
    return [c[-1] for c in removals]


def test_reaper_only_lists_labelled_containers_and_removes_expired_ones_with_volumes(tmp_path):
    result, calls = _reap(tmp_path, {"expired": "1000"})
    assert result.returncode == 0, result.stderr
    assert calls[0] == ["ps", "--all", "--quiet", "--no-trunc", "--filter", f"label={dc.EXPIRES_LABEL}"]
    assert _removed(calls) == ["expired"]


@pytest.mark.parametrize(
    "value",
    ["", "<no value>", "soon", "-5", "1000.5", "1000 ", "0x10", "now", "a[0]", "9999999999999999999999"],
)
def test_reaper_keeps_containers_with_missing_or_unreadable_expiry(tmp_path, value):
    result, calls = _reap(tmp_path, {"kept": value})
    assert result.returncode == 0, result.stderr
    assert _removed(calls) == []


def test_reaper_keeps_containers_that_have_not_expired(tmp_path):
    result, calls = _reap(tmp_path, {"future": str(int(time.time()) + 3600)})
    assert result.returncode == 0, result.stderr
    assert _removed(calls) == []


def test_reaper_never_removes_named_volumes(tmp_path):
    _, calls = _reap(tmp_path, {"expired": "1000"})
    # Plain `volume prune` is anonymous-only; --all or `volume rm` would reach named ones.
    assert [c for c in calls if c[0] == "volume"] == [["volume", "prune", "--force"]]
    assert calls[-1] == ["volume", "prune", "--force"]


def test_one_failed_removal_does_not_stop_the_rest(tmp_path):
    result, calls = _reap(
        tmp_path, {"stuck": "1000", "vanished": "GONE", "expired": "1000"}, fail_rm=("stuck",)
    )
    assert result.returncode == 1
    assert _removed(calls) == ["stuck", "expired"]
    assert calls[-1] == ["volume", "prune", "--force"]


# --- image pull with registry fallback, against a fake docker ----------------

PUBLIC, MIRROR = dc.library_image("redis:7-alpine")
DATA_LIMIT = "Error response from daemon: toomanyrequests: Data limit exceeded"
RATE_EXCEEDED = "Error response from daemon: toomanyrequests: Rate exceeded"


def _fake_pulls(monkeypatch, *answers: str, local: tuple[str, ...] = ()):
    """Each pull takes the next answer: empty is success, anything else is the daemon error."""
    pulls: list[str] = []
    sleeps: list[float] = []
    remaining = list(answers)

    def run(cmd, **kwargs):
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0 if cmd[3] in local else 1, "", "")
        assert cmd[:2] == ["docker", "pull"], cmd
        pulls.append(cmd[2])
        error = remaining.pop(0)
        return subprocess.CompletedProcess(cmd, 1 if error else 0, "", error)

    monkeypatch.setattr(dc.subprocess, "run", run)
    monkeypatch.setattr(dc.time, "sleep", sleeps.append)
    return pulls, sleeps


@pytest.mark.parametrize("local", [PUBLIC, MIRROR])
def test_available_image_uses_a_local_copy_without_pulling(monkeypatch, local):
    pulls, _ = _fake_pulls(monkeypatch, local=(local,))
    assert dc.available_image((PUBLIC, MIRROR)) == local
    assert pulls == []


@pytest.mark.parametrize(
    "answers, expected, pulled, waited",
    [
        (("",), PUBLIC, [PUBLIC], []),
        ((DATA_LIMIT, ""), PUBLIC, [PUBLIC, PUBLIC], [3.0]),
        ((RATE_EXCEEDED, DATA_LIMIT, ""), MIRROR, [PUBLIC, PUBLIC, MIRROR], [3.0]),
    ],
    ids=["first-pull", "refused-once", "refused-by-first-registry"],
)
def test_available_image_retries_then_falls_back(monkeypatch, answers, expected, pulled, waited):
    pulls, sleeps = _fake_pulls(monkeypatch, *answers)
    assert dc.available_image((PUBLIC, MIRROR)) == expected
    assert pulls == pulled
    assert sleeps == waited


def test_available_image_fails_when_both_registries_refuse(monkeypatch):
    pulls, sleeps = _fake_pulls(monkeypatch, DATA_LIMIT, DATA_LIMIT, RATE_EXCEEDED, RATE_EXCEEDED)
    # RuntimeError, not a skip: pytest.skip raises outside the Exception hierarchy.
    with pytest.raises(RuntimeError) as failure:
        dc.available_image((PUBLIC, MIRROR))
    assert pulls == [PUBLIC, PUBLIC, MIRROR, MIRROR]
    assert sleeps == [3.0, 3.0]
    for text in (PUBLIC, MIRROR, DATA_LIMIT, RATE_EXCEEDED):
        assert text in str(failure.value)


def test_available_image_fails_at_once_on_an_unrelated_error(monkeypatch):
    error = "Error response from daemon: manifest for redis:7-alpine not found: manifest unknown"
    pulls, sleeps = _fake_pulls(monkeypatch, error)
    with pytest.raises(RuntimeError) as failure:
        dc.available_image((PUBLIC, MIRROR))
    assert pulls == [PUBLIC]
    assert sleeps == []
    assert PUBLIC in str(failure.value) and error in str(failure.value)


# --- real Docker daemon -------------------------------------------------------

# Same index digest on both registries and as docker.io/library/redis:7-alpine.
IMAGES = dc.library_image("redis:7-alpine")

OWNER = """
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from scripts.disposable_container import label_args
started = subprocess.run(
    ["docker", "run", "--rm", "-d", *label_args("reaper-test", 2 / 3600), *sys.argv[2:]],
    check=True, capture_output=True, text=True,
)
print(started.stdout.strip(), flush=True)
time.sleep(600)
"""


def _docker(*args: str, check: bool = True) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=240)
    if check:
        assert result.returncode == 0, f"docker {args}: {result.stderr}"
    return result.stdout.strip()


def _daemon_reachable() -> bool:
    return shutil.which("docker") is not None and subprocess.run(
        ["docker", "info"], capture_output=True, timeout=60
    ).returncode == 0


@pytest.mark.skipif(not _daemon_reachable(), reason="no Docker daemon is reachable")
def test_real_daemon_reaps_a_killed_owners_container_and_volume_only(tmp_path):
    scope = f"pantheon.reaper-test={uuid.uuid4().hex}"
    named = f"reaper-test-named-{uuid.uuid4().hex[:10]}"
    # Anonymous volume that carries this test's label, so cleanup can be scoped to it.
    anonymous = f"type=volume,dst=/data,volume-label={scope}"
    own = ["--label", scope, "--mount", anonymous, dc.available_image(IMAGES), "sleep", "600"]

    def volume_of(container: str) -> str:
        return _docker(
            "inspect", "--format", '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}', container
        )

    def containers() -> set[str]:
        return set(_docker("ps", "--all", "--quiet", "--no-trunc", "--filter", f"label={scope}").split())

    def volumes() -> set[str]:
        return set(_docker("volume", "ls", "--quiet", "--filter", f"label={scope}").split())

    owner = None
    try:
        _docker("volume", "create", "--label", scope, named)
        unlabelled = _docker("run", "-d", "--mount", f"type=volume,src={named},dst=/named", *own)
        unexpired = _docker("run", "-d", *dc.label_args("reaper-test"), *own)
        orphaned = _docker("run", "-d", *own)
        orphan_volume = volume_of(orphaned)
        _docker("rm", "--force", orphaned)  # without -v: the leak this cleanup repairs

        owner = subprocess.Popen(
            [sys.executable, "-c", OWNER, str(ROOT), *own], stdout=subprocess.PIPE, text=True
        )
        abandoned = owner.stdout.readline().strip()
        assert abandoned, "owner process did not start its container"
        owner.send_signal(signal.SIGKILL)
        assert owner.wait(timeout=30) == -signal.SIGKILL
        assert abandoned in containers(), "the container must outlive its killed owner"
        abandoned_volume = volume_of(abandoned)
        kept_volumes = {named, volume_of(unlabelled), volume_of(unexpired)}
        assert volumes() == kept_volumes | {abandoned_volume, orphan_volume}

        expiry = int(_docker("inspect", "--format", f'{{{{index .Config.Labels "{dc.EXPIRES_LABEL}"}}}}', abandoned))
        while int(time.time()) <= expiry:
            time.sleep(0.2)

        # The real script, with `ps` and `volume prune` narrowed to this test's objects.
        _write_executable(
            tmp_path / "docker",
            "#!/bin/sh\n"
            f'case "$1 $2" in "ps "*|"volume prune") exec {shutil.which("docker")} "$@" --filter label={scope};; esac\n'
            f'exec {shutil.which("docker")} "$@"\n',
        )
        env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
        started = time.monotonic()
        reaped = subprocess.run(["bash", str(REAPER)], capture_output=True, text=True, env=env, timeout=240)
        print(f"reaper took {time.monotonic() - started:.2f}s\n{reaped.stdout}")
        assert reaped.returncode == 0, reaped.stderr

        assert containers() == {unlabelled, unexpired}
        assert volumes() == kept_volumes
    finally:
        if owner is not None and owner.poll() is None:
            owner.kill()
            owner.wait(timeout=30)
        for container in containers():
            _docker("rm", "--force", "--volumes", container, check=False)
        _docker("volume", "prune", "--force", "--filter", f"label={scope}", check=False)
        _docker("volume", "rm", named, check=False)


# --- guard: test files must label every detached container --------------------

DETACH_FLAG = re.compile(r"^(--detach|-[it]*d[it]*)$")


def unlabelled_detached_starts(source: str) -> list[int]:
    """Line numbers of detached ``docker run`` argument lists without ``*label_args(...)``.

    Recognises ``["docker", "run", ...]``, ``helper("docker", "run", ...)``,
    ``docker("run", ...)`` and a ``["run", "-..."]`` list that is extended later.
    The detach flag may be added anywhere in the same function.
    """

    def name_of(node: ast.expr) -> str:
        return getattr(node, "id", getattr(node, "attr", ""))

    tree = ast.parse(source)
    found: set[int] = set()
    scopes = [tree, *(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))]
    for scope in scopes:
        nodes, pending = [], list(ast.iter_child_nodes(scope))
        while pending:
            node = pending.pop()
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                nodes.append(node)
                pending.extend(ast.iter_child_nodes(node))
        detaches = any(
            isinstance(n, ast.Constant) and isinstance(n.value, str) and DETACH_FLAG.match(n.value) for n in nodes
        )
        if not detaches:
            continue
        for node in nodes:
            if isinstance(node, (ast.List, ast.Tuple)):
                items, helper = node.elts, ""
            elif isinstance(node, ast.Call):
                items, helper = node.args, name_of(node.func)
            else:
                continue
            words = [i.value if isinstance(i, ast.Constant) else None for i in items]
            starts = ("docker", "run") in zip(words, words[1:])
            starts |= helper == "docker" and words[:1] == ["run"]
            starts |= not isinstance(node, ast.Call) and words[:1] == ["run"] and str(words[1:2]).startswith("['-")
            labelled = any(
                isinstance(i, ast.Starred) and isinstance(i.value, ast.Call) and name_of(i.value.func) == "label_args"
                for i in items
            )
            if starts and not labelled:
                found.add(node.lineno)
    return sorted(found)


def _test_files() -> list[Path]:
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.split("\0")
    files = []
    for name in filter(None, tracked):
        path = ROOT / name
        parts = Path(name).parts
        is_test = path.name.startswith("test_") or path.name.endswith("_test.py") or "tests" in parts
        # This file starts an unlabelled container on purpose, as the survivor.
        if is_test and parts[0] != "lean" and path.is_file() and path != Path(__file__).resolve():
            files.append(path)
    return files


def test_every_detached_container_in_a_test_file_is_labelled():
    offenders = []
    for path in _test_files():
        source = path.read_text(encoding="utf-8", errors="replace")
        if "docker" not in source:
            continue
        offenders += [f"{path.relative_to(ROOT)}:{line}" for line in unlabelled_detached_starts(source)]
    assert not offenders, (
        "start detached test containers with *label_args(...) from scripts/disposable_container.py: "
        + ", ".join(offenders)
    )


@pytest.mark.parametrize(
    "sample",
    [
        'def f():\n    subprocess.run(["docker", "run", "--rm", "-d", "--name", n, "postgres:16-alpine"])\n',
        'def f():\n    sh("docker", "run", "-d", "--name", n, image)\n',
        'def f():\n    docker("run", "--detach", "--name", n, image)\n',
        'def f(d):\n    args = ["run", "-v", v]\n    args += ["--rm"] if not d else ["-d", "--name", d]\n    docker(*args)\n',
        'subprocess.Popen(["docker", "run", "-itd", image])\n',
    ],
)
def test_guard_fails_on_an_unlabelled_detached_start(sample):
    assert unlabelled_detached_starts(sample)


@pytest.mark.parametrize(
    "sample",
    [
        'def f():\n    subprocess.run(["docker", "run", "-d", *label_args("x"), image])\n',
        'def f():\n    docker("run", "-d", *dc.label_args("x"), image)\n',
        'def f():\n    subprocess.run(["docker", "run", "--rm", image, "true"])\n',
        'def f():\n    assert calls == [["docker", "rm", "-f", "-v", name]]\n',
    ],
)
def test_guard_accepts_labelled_and_foreground_starts(sample):
    assert unlabelled_detached_starts(sample) == []
