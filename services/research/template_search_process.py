"""One fresh interpreter per template search. Only demand receipts cross back."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


TIMEOUT_SECONDS = 1200


def launch(request: dict) -> str | None:
    """Return a bounded failure code. Never forward arbitrary owner output."""
    try:
        # run() kills and waits for the child on timeout. Inherit mounted
        # credentials as usual, without copying any of them to the protocol.
        child = subprocess.run(
            [sys.executable, "-B", "-m", "services.research.template_search_process"],
            input=json.dumps(request).encode(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        return "child_timeout"
    except OSError:
        return "child_start_failed"
    if child.returncode < 0:
        return f"child_signal:{-child.returncode}"
    if child.returncode:
        return f"child_exit:{child.returncode}"
    return None


def main() -> None:
    # Import the service's owner clients and dataset loader without running
    # ASGI lifespan hooks or bootstrapping its optional Postgres event store.
    os.environ["RESEARCH_ORCHESTRATOR_EVENT_STORE_BOOTSTRAP"] = "0"
    from services.research.main import _run_template_search_body

    request = json.load(sys.stdin)
    _run_template_search_body(request, service_statm_path=Path(f"/proc/{os.getppid()}/statm"))


if __name__ == "__main__":
    main()
