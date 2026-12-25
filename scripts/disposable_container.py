#!/usr/bin/env python3
"""Label throwaway containers so the hourly dev-host cleanup can remove them.

Every throwaway container carries a purpose label and an expiry label (epoch
seconds). ``deploy/dev-host/reap_disposable_containers.sh`` removes a container
and its anonymous volumes once the expiry has passed; containers without the
expiry label are never touched.

By hand (the remaining arguments go to ``docker run`` unchanged)::

    python3 scripts/disposable_container.py <purpose> <hours> -d -e POSTGRES_PASSWORD=x postgres:16-alpine

Tests use ``label_args(purpose)``, or ``postgres_container(name_prefix, connect)``.
``available_image(library_image("redis:7-alpine"))`` pulls a test image with a
mirror fallback for registry rate limits.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from typing import Callable, Iterator, Sequence

PURPOSE_LABEL = "pantheon.disposable.purpose"
EXPIRES_LABEL = "pantheon.disposable.expires-at"
TEST_HOURS = 6
MAX_HOURS = 72
# One retry per registry, so at most 3 s of waiting per registry (6 s for two).
PULL_RETRY_DELAYS = (3.0,)
PULL_TIMEOUT_SECONDS = 240


def label_args(purpose: str, hours: float = TEST_HOURS) -> list[str]:
    """``docker run`` arguments that mark a container as disposable."""
    if not purpose.strip():
        raise ValueError("a disposable container needs a purpose")
    if not 0 < hours <= MAX_HOURS:
        raise ValueError(f"hours must be above 0 and at most {MAX_HOURS}, got {hours}")
    expires_at = int(time.time() + hours * 3600)
    return ["--label", f"{PURPOSE_LABEL}={purpose}", "--label", f"{EXPIRES_LABEL}={expires_at}"]


def library_image(name: str) -> tuple[str, str]:
    """References for a Docker official image: public ECR first, then Google's mirror."""
    return (f"public.ecr.aws/docker/library/{name}", f"mirror.gcr.io/library/{name}")


def is_registry_rate_limit(detail: str) -> bool:
    lower = detail.lower()
    return any(token in lower for token in ("toomanyrequests", "rate exceeded", "too many requests"))


def available_image(images: Sequence[str]) -> str:
    """Return the first of ``images`` (the same image on several registries) available locally.

    A local copy is used as is. Otherwise each reference is pulled in order, with
    one delayed retry, moving on only when the registry refuses for rate limiting.
    Any other error, or a refusal by every registry, raises ``RuntimeError``.
    """
    for image in images:
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True, check=False).returncode == 0:
            return image
    failures: list[str] = []
    for image in images:
        for delay in (*PULL_RETRY_DELAYS, None):
            pulled = subprocess.run(
                ["docker", "pull", image],
                capture_output=True, text=True, check=False, timeout=PULL_TIMEOUT_SECONDS,
            )
            if pulled.returncode == 0:
                return image
            detail = (pulled.stderr or pulled.stdout or "").strip() or "no stderr captured"
            failures.append(f"{image} (exit {pulled.returncode}): {detail}")
            if not is_registry_rate_limit(detail):
                raise RuntimeError(f"Failed to pull test image {failures[-1]}")
            if delay is not None:
                time.sleep(delay)
    raise RuntimeError(f"Failed to pull test image after rate-limit retries: {'; '.join(failures)}")


class PostgresUnavailable(Exception):
    """No throwaway PostgreSQL can be provided here; callers skip."""


@contextlib.contextmanager
def postgres_container(name_prefix: str, connect: Callable[[str], object]) -> Iterator[str]:
    """Yield the DSN of a throwaway PostgreSQL 16; remove it and its volume on exit.

    ``connect(dsn)`` must raise until the server accepts connections.
    """
    if shutil.which("docker") is None:
        raise PostgresUnavailable("Docker not available for live PostgreSQL tests")
    if subprocess.run(["docker", "info"], capture_output=True, check=False).returncode != 0:
        raise PostgresUnavailable("Docker daemon not reachable for live PostgreSQL tests")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    name = f"{name_prefix}-{uuid.uuid4().hex[:10]}"
    started = subprocess.run(
        [
            "docker", "run", "--rm", "-d", *label_args(name_prefix), "--name", name,
            "-e", "POSTGRES_PASSWORD=postgres",
            "-e", "POSTGRES_USER=postgres",
            "-e", "POSTGRES_DB=postgres",
            "-p", f"127.0.0.1:{port}:5432",
            "postgres:16-alpine",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        raise PostgresUnavailable(f"Failed to start PostgreSQL container: {started.stderr}")
    try:
        dsn = f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres"
        deadline = time.monotonic() + 15
        while True:
            try:
                connect(dsn)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise PostgresUnavailable("PostgreSQL container did not become healthy in time")
                time.sleep(0.2)
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def main(argv: list[str]) -> int:
    usage = f"usage: disposable_container.py <purpose> <hours (max {MAX_HOURS})> <docker run arguments...>"
    if len(argv) < 3 or argv[0].startswith("-"):
        print(usage, file=sys.stderr)
        return 2
    try:
        labels = label_args(argv[0], float(argv[1]))
    except ValueError as exc:
        print(f"{exc}\n{usage}", file=sys.stderr)
        return 2
    os.execvp("docker", ["docker", "run", *labels, *argv[2:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
