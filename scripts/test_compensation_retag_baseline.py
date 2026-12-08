"""Compensation points every steady Compose image tag back to its baseline image.

Root 47959867093: the guard ended the deploy during the image build after Compose
tagged candidate images; the external compensation restored the BFF but left
pantheon-<svc>:latest on candidate images no container used.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

DEPLOY_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy_nonprod_vm.sh"
OLD = {"a": "sha256:" + "a" * 64, "b": "sha256:" + "b" * 64, "p": "sha256:" + "d" * 64}
CAND = {"a": "sha256:" + "1" * 64, "b": "sha256:" + "2" * 64, "p": "sha256:" + "3" * 64}


def _function(name: str) -> str:
    source = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    start = source.index(f"{name}() {{")
    following = re.search(r"\n[A-Za-z_][A-Za-z_0-9]*\(\) \{", source[start:])
    chunk = source[start: start + following.start()] if following else source[start:]
    return chunk[: chunk.rindex("\n}\n") + 3]


def _env(tmp_path: Path, tags: dict, retained: list[str], protect: dict | None = None):
    state = tmp_path / "tags.json"
    state.write_text(json.dumps({"tags": tags, "retained": retained, "protect": protect or {}}))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
p = Path({str(state)!r}); d = json.loads(p.read_text()); a = sys.argv[1:]
if a[:2] == ["image", "inspect"]:
    ref = a[-1]
    if "--format" in a:
        if ref in d["tags"]: print(d["tags"][ref]); sys.exit(0)
        sys.exit(1)
    sys.exit(0 if ref in d["retained"] else 1)
elif a[:2] == ["image", "ls"]:
    for k, v in d["protect"].items():
        if k in " ".join(a): print(v)
elif a[0] == "tag":
    if a[2].endswith("unwritable"): sys.exit(1)
    d["tags"][a[2]] = a[1]; p.write_text(json.dumps(d))
elif a[0] == "compose" and "config" in a:
    print(json.dumps({{"services": {{"svc-a": {{"image": "pantheon-svc-a:latest"}}, "svc-b": {{}},
        "svc-p": {{"image": "pantheon-gw:2026.7.1"}}}}}}))
""")
    stub.chmod(0o755)
    root = tmp_path / "artifacts"
    (root / "baseline-1-1-c").mkdir(parents=True, mode=0o700)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PANTHEON_DEV_ARTIFACT_ROOT": str(root),
            "PANTHEON_DEV_ARTIFACT_RUN_ID": "1", "PANTHEON_DEV_ARTIFACT_ATTEMPT": "1",
            "PANTHEON_DEV_ARTIFACT_CANDIDATE_ID": "c"}, root / "baseline-1-1-c" / "compose-image-refs.txt", state


def _sh(env, body: str):
    prelude = 'set -euo pipefail\ninfo() { echo "[info] $*"; }\n' + _function("dev_compose_image_refs_file") \
        + _function("record_dev_compose_image_refs") + _function("repoint_dev_compose_image_refs")
    return subprocess.run(["bash", "-c", prelude + body], env=env, capture_output=True, text=True, timeout=60)


def _baseline(tmp_path, rows):
    f = tmp_path / "baseline.txt"
    f.write_text("".join(f"{s}|{i}\n" for s, i in rows))
    return f


def test_interrupted_build_repoints_candidate_tags_and_records_reference_without_container(tmp_path):
    env, refs, state = _env(tmp_path, {"pantheon-svc-a:latest": OLD["a"], "pantheon-svc-b:latest": OLD["b"],
                                       "pantheon-gw:2026.7.1": OLD["p"]},
                            list(OLD.values()), protect={"svc-p": "dddddddddddd"})
    # svc-p has no running container (empty baseline image): recorded via its pantheon-protect tag.
    d = json.loads(state.read_text()); d["tags"]["dddddddddddd"] = OLD["p"]; state.write_text(json.dumps(d))
    baseline = _baseline(tmp_path, [("svc-a", OLD["a"]), ("svc-b", OLD["b"]), ("svc-p", "")])
    res = _sh(env, f'record_dev_compose_image_refs {baseline}')
    assert res.returncode == 0, res.stdout + res.stderr
    assert refs.read_text().splitlines() == [
        f"svc-a|pantheon-svc-a:latest|{OLD['a']}", f"svc-b|pantheon-svc-b:latest|{OLD['b']}",
        f"svc-p|pantheon-gw:2026.7.1|{OLD['p']}"]
    assert oct(refs.stat().st_mode & 0o777) == "0o600"
    # The compose build tagged candidates; the external compensation (new process) re-points them.
    d = json.loads(state.read_text())
    d["tags"].update({"pantheon-svc-a:latest": CAND["a"], "pantheon-svc-b:latest": CAND["b"],
                      "pantheon-gw:2026.7.1": CAND["p"]})
    d["retained"] += list(CAND.values()); state.write_text(json.dumps(d))
    res = _sh(env, "repoint_dev_compose_image_refs")
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    tags = json.loads(state.read_text())["tags"]
    assert tags["pantheon-svc-a:latest"] == OLD["a"] and tags["pantheon-gw:2026.7.1"] == OLD["p"]
    assert f"re-pointed pantheon-svc-a:latest from {CAND['a'][7:19]} to {OLD['a'][7:19]}" in out
    assert "sha256" not in out and "services" not in out


def test_partial_switch_only_moves_mismatched_tags(tmp_path):
    env, refs, state = _env(tmp_path, {"pantheon-svc-a:latest": OLD["a"], "pantheon-svc-b:latest": CAND["b"]},
                            list(OLD.values()) + list(CAND.values()))
    refs.write_text(f"svc-a|pantheon-svc-a:latest|{OLD['a']}\nsvc-b|pantheon-svc-b:latest|{OLD['b']}\n")
    res = _sh(env, "repoint_dev_compose_image_refs")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "re-pointed 1 compose image references" in res.stdout
    assert json.loads(state.read_text())["tags"]["pantheon-svc-b:latest"] == OLD["b"]


def test_unrecoverable_reference_is_named(tmp_path):
    env, refs, _state = _env(tmp_path, {"pantheon-svc-a:latest": CAND["a"]}, [CAND["a"]])
    refs.write_text(f"svc-a|pantheon-svc-a:latest|{OLD['a']}\n")
    res = _sh(env, "repoint_dev_compose_image_refs")
    assert res.returncode != 0
    assert "compose_image_retag_incomplete: svc-a|pantheon-svc-a:latest|recorded image" in res.stdout + res.stderr


def test_no_map_is_a_noop(tmp_path):
    env, _refs, _s = _env(tmp_path, {}, [])
    res = _sh(env, "repoint_dev_compose_image_refs")
    assert res.returncode == 0 and "tags not re-pointed" in res.stdout


def test_every_compensation_path_repoints_and_record_precedes_build():
    source = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "repoint_dev_compose_image_refs || true" in _function("rollback_dev_bff_on_failure")
    external = source[source.index("artifact_rc=0"): source.index("component bff exact artifact")]
    assert "repoint_dev_compose_image_refs" in external and "PANTHEON_DEV_ARTIFACT_TARGET" in external
    root = source[source.index("DEV_STEADY_SERVICE_BASELINE_FILE=\"$(mktemp)\""):]
    assert root.index("record_dev_compose_image_refs") < root.index("docker compose -p pantheon -f docker-compose.yml build")
