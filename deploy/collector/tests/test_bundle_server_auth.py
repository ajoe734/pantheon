"""Run the real repository Caddyfile in a caddy container: token check before file serving, and packed raw files
served through the real bundle-reader command exactly like the loose files they replace."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from collector_stack.bundle import (  # noqa: E402
    RAW_ARCHIVE_NAME, BundleWriter, CollectedItem, compute_bundle_sha256, is_packed, pack_bundle)
from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config  # noqa: E402
from scripts.disposable_container import label_args  # noqa: E402

COLLECTOR_DIR = Path(__file__).resolve().parent.parent
IMAGE = "caddy:2.8-alpine"
# Base image of the worker (Dockerfile FROM); the reader needs nothing outside the standard library.
PYTHON_IMAGE = "python:3.11-slim"
TOKEN = "test-token-0123456789"


def _docker_ok(image: str = IMAGE) -> bool:
    if not shutil.which("docker"):
        return False
    r = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _docker_ok(), reason=f"docker with {IMAGE} unavailable")


_CONTAINER: list[str] = []


def _req(path: str, token: str | None = None, method: str = "GET") -> tuple[int, str]:
    """Request from inside the container (busybox wget) so the suite's host network guard stays intact."""
    cmd = ["docker", "exec", _CONTAINER[0], "wget", "-q", "-S", "-O", "-", "-T", "5"]
    if token is not None:
        cmd += ["--header", f"Authorization: Bearer {token}"]
    if method == "POST":
        cmd += ["--post-data", ""]
    cmd.append(f"http://127.0.0.1:8080{path}")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    m = re.search(r"HTTP/1\.\d (\d{3})", r.stderr)
    if not m:
        raise OSError(r.stderr)
    return int(m.group(1)), r.stdout


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    data = tmp_path_factory.mktemp("srv")
    (data / "status.json").write_text('{"ok":true}')
    (data / "bundles").mkdir()
    (data / "bundles" / "b1.json").write_text('{"bundle":1}')
    (data / "secret.txt").write_text("nope")
    for p in [data, data / "bundles", *data.rglob("*")]:
        p.chmod(0o755 if p.is_dir() else 0o644)
    name = f"caddy-auth-test-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", *label_args("caddy-auth-test"), "--name", name,
            "-e", "COLLECTOR_DOMAIN=http://:8080",
            "-e", f"COLLECTOR_BUNDLE_TOKEN={TOKEN}",
            "-v", f"{COLLECTOR_DIR / 'Caddyfile'}:/etc/caddy/Caddyfile:ro",
            "-v", f"{data}:/srv/collector:ro",
            IMAGE,
        ],
        check=True, capture_output=True,
    )
    _CONTAINER[:] = [name]
    try:
        for _ in range(100):
            try:
                _req("/nothing")
                break
            except OSError:
                continue
        yield
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


@pytest.mark.parametrize("path", ["/status.json", "/bundles/b1.json"])
def test_token_enforced_before_file_server(server, path):
    assert _req(path)[0] == 401
    assert _req(path, "wrong")[0] == 401
    status, body = _req(path, TOKEN)
    assert status == 200 and body.startswith("{")


def test_unauthenticated_never_leaks_content(server):
    status, body = _req("/status.json")
    assert status == 401 and "ok" not in body


def test_other_paths_404_and_writes_405(server):
    assert _req("/secret.txt", TOKEN)[0] == 404
    assert _req("/", TOKEN)[0] == 404
    assert _req("/status.json", TOKEN, "POST")[0] == 405


# ---- packed raw files: the real Caddyfile in front of the compose file's own bundle-reader command ----

SOURCE = "collector-tw-twse-price-history"


def _docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True, capture_output=True)


def _readable(root: Path) -> None:
    for p in [root, *root.rglob("*")]:
        p.chmod(0o755 if p.is_dir() else 0o644)


class _Stack:
    def __init__(self, data: Path, caddy: str, reader: str) -> None:
        self.data, self.caddy, self.reader = data, caddy, reader

    def get(self, path: str, token: str | None = TOKEN, *extra: str) -> tuple[int, dict[str, str], bytes]:
        cmd = ["docker", "exec", self.caddy, "wget", "-q", "-S", "-O", "-", "-T", "5", *extra]
        if token is not None:
            cmd += ["--header", f"Authorization: Bearer {token}"]
        r = subprocess.run([*cmd, f"http://127.0.0.1:8080/{path.lstrip('/')}"], capture_output=True, timeout=30)
        lines = [line.strip() for line in r.stderr.decode().splitlines()]
        status = next((line for line in lines if line.startswith("HTTP/")), None)
        if status is None:
            raise OSError(r.stderr)
        headers: dict[str, str] = {}
        for line in lines:
            name, sep, value = line.partition(": ")
            if sep and re.fullmatch(r"[A-Za-z-]+", name):
                assert name not in headers, f"header sent twice: {name}"
                headers[name] = value
        return int(status.split()[1]), headers, r.stdout


@pytest.fixture()
def stack(tmp_path):
    if not _docker_ok(PYTHON_IMAGE):
        pytest.skip(f"docker with {PYTHON_IMAGE} unavailable")
    data = tmp_path / "srv"
    (data / "bundles").mkdir(parents=True)
    _readable(data)
    compose = (COLLECTOR_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    service = compose.split("\n  bundle-reader:\n", 1)[1].split("\n  bundle-server:\n", 1)[0]
    command = json.loads(re.search(r"^    command: (\[.*\])$", service, flags=re.MULTILINE).group(1))
    run_id = uuid.uuid4().hex[:8]
    network, caddy, reader = (f"{kind}-pack-test-{run_id}" for kind in ("net", "caddy", "reader"))
    labels = label_args("caddy-pack-test")
    _docker("network", "create", "--internal", *labels, network)
    try:
        _docker("run", "-d", *labels, "--name", reader, "--network", network, "--network-alias", "bundle-reader",
                "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "10001",
                "-e", f"COLLECTOR_BUNDLE_TOKEN={TOKEN}", "-e", "PYTHONDONTWRITEBYTECODE=1", "-w", "/app",
                "-v", f"{COLLECTOR_DIR / 'collector_stack'}:/app/collector_stack:ro",
                "-v", f"{DEFAULT_POLICY_PATH}:/app/fetch-policy.json:ro",
                "-v", f"{COLLECTOR_DIR / 'query_vocabulary.json'}:/app/query_vocabulary.json:ro",
                "-v", f"{data / 'bundles'}:/srv/collector/bundles:ro",
                PYTHON_IMAGE, "python3", "-m", "collector_stack.cli", *command)
        _docker("run", "-d", *labels, "--name", caddy, "--network", network,
                "-e", "COLLECTOR_DOMAIN=http://:8080", "-e", f"COLLECTOR_BUNDLE_TOKEN={TOKEN}",
                "-v", f"{COLLECTOR_DIR / 'Caddyfile'}:/etc/caddy/Caddyfile:ro", "-v", f"{data}:/srv/collector:ro", IMAGE)
        running = _Stack(data, caddy, reader)
        for _ in range(100):
            try:
                # 404 comes from the reader: both containers answer.
                if running.get(f"bundles/{SOURCE}/2026-01-01/none/raw/none.json")[0] == 404:
                    break
            except OSError:
                pass
        else:
            pytest.fail(subprocess.run(["docker", "logs", reader], capture_output=True, text=True).stderr)
        yield running
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", caddy, reader], capture_output=True)
        subprocess.run(["docker", "network", "rm", network], capture_output=True)


def _bundle(data: Path, run_id: str) -> Path:
    rows = {"json": b'{"close": "10.5"}', "xml": "<a>\u53f0</a>".encode(), "html": b"<p>x</p>",
            "tsv": b"a\tb\n", "txt": "\u6307\u6578".encode("big5"), "zip": bytes(range(256)) * 2000}
    bundle_dir = BundleWriter(data).write_bundle(
        policy=load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(SOURCE), run_id=run_id,
        run_date="2026-10-01", started_at="2026-10-01T08:00:00Z", finished_at="2026-10-01T08:01:00Z",
        items=[CollectedItem(
            item_id=f"row-{ext}", url="https://example.invalid/x", fetched_at="2026-10-01T08:00:00Z", published_at=None,
            text=None, lang="zh-TW", hashed_author=None, raw_extension=ext, raw_bytes=body,
        ) for ext, body in rows.items()],
    ).bundle_dir
    _readable(data)
    return bundle_dir


def test_packed_bundle_is_served_like_the_loose_one_and_verifies_in_the_dev_intake(stack) -> None:
    from services.source_ingestion.connectors.collector_bundle import BundleTransport, verify_bundle

    class Http(BundleTransport):
        def read(self, relative_path: str, *, max_bytes: int) -> bytes:
            status, _, body = stack.get(relative_path)
            assert status == 200 and len(body) <= max_bytes
            return body

    bundle_dir = _bundle(stack.data, "run-1")
    base = f"bundles/{SOURCE}/2026-10-01/run-1"
    raw = {f"{base}/raw/{p.name}": p.read_bytes() for p in (bundle_dir / "raw").iterdir()}
    paths = [*raw, f"{base}/manifest.json", f"{base}/items.jsonl", "bundles/index.json", "status.json"]
    entry = json.loads((stack.data / "bundles" / "index.json").read_text())["bundles"][0]

    def intake():
        return verify_bundle(Http(), expected_source_id=SOURCE, entry=entry)

    # File-serving extras that need the original file's own metadata; the dev intake uses none of them.
    extras = {"Etag", "Last-Modified", "Accept-Ranges", "Vary", "Date"}

    def answers() -> dict:
        found = {}
        for path in paths:
            status, headers, body = stack.get(path)
            found[path] = status, {k: v for k, v in headers.items() if k not in extras}, body
        return found

    loose, loose_intake = answers(), intake()
    assert {path: loose[path][2] for path in raw} == raw

    pack_bundle(bundle_dir)
    assert is_packed(bundle_dir)
    assert answers() == loose
    assert intake() == loose_intake
    assert set(loose_intake.raw_bytes) == {hashlib.sha256(body).hexdigest() for body in raw.values()}
    assert compute_bundle_sha256(list(loose_intake.raw_bytes)) == entry["bundle_sha256"]


def test_packed_raw_files_stay_behind_the_method_and_token_gates(stack) -> None:
    bundle_dir = _bundle(stack.data, "run-1")
    name = next((bundle_dir / "raw").glob("*.json")).name
    pack_bundle(bundle_dir)
    base = f"bundles/{SOURCE}/2026-10-01/run-1"
    path = f"{base}/raw/{name}"
    assert stack.get(path)[0] == 200
    assert stack.get(path, None)[0] == stack.get(path, "wrong")[0] == 401
    assert stack.get(path, TOKEN, "--post-data", "")[0] == 405
    for missing in (path + "x", f"{base}/raw", f"{base}/raw/", f"{base}/raw/.hidden", f"{base}/raw/a/b", f"{base}/nope",
                    "bundles/nope", f"{base}/.raw.zip.partial", "state/collector-state.json"):
        assert stack.get(missing)[0] == 404, missing

    # A damaged archive and a stopped reader are errors, never "not found", and loose files do not depend on either.
    loose_dir = _bundle(stack.data, "run-2")
    loose = f"bundles/{SOURCE}/2026-10-01/run-2/raw/{next((loose_dir / 'raw').glob('*.json')).name}"
    junk = stack.data / "junk"
    junk.write_bytes(b"junk")
    junk.chmod(0o644)
    junk.replace(bundle_dir / RAW_ARCHIVE_NAME)
    assert stack.get(path)[0] == 500
    _docker("stop", "-t", "1", stack.reader)
    assert stack.get(path)[0] == 502
    assert stack.get(loose)[0] == 200
