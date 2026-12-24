"""One fresh interpreter per regime classifier fit. Only JSON summaries and payloads cross back."""
from __future__ import annotations

import json
import os
from pathlib import Path
import resource
import sys
import tempfile
from typing import Any, Mapping

from services.research import template_search_process as _launcher

TIMEOUT_SECONDS: float | None = None


def child_peak_rss_bytes() -> int | None:
    """Peak resident set size of this child process in bytes."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmHWM:"):
                kb = int(line.split()[1])
                return kb * 1024 if kb > 0 else None
    except (OSError, ValueError, IndexError):
        pass
    try:
        # On Linux ru_maxrss is in KiB.
        kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return kb * 1024 if kb > 0 else None
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def run_fit_body(request: Mapping[str, Any]) -> dict[str, Any]:
    """Child only: load governed observations, fit and validate regime models, return JSON payload."""
    from services.research.regime.features import load_governed_observations
    from services.research.regime.registration import fit_and_prepare_regime_research

    store_root = Path(str(request["store_root"]))
    if not store_root.is_dir():
        return {
            "status": "unavailable",
            "reason": "governed_regime_data_missing:store_root_not_found",
            "child_peak_rss_bytes": child_peak_rss_bytes(),
        }
    observations, notes = load_governed_observations(store_root)
    summary, prepared = fit_and_prepare_regime_research(
        observations,
        decision_time=request["decision_time"],
        market=str(request.get("market") or "TW"),
        source_run_id=str(request.get("run_id") or "") or None,
    )
    return {
        "status": "ok",
        "summary": summary,
        "prepared": prepared,
        "data_notes": notes,
        "child_peak_rss_bytes": child_peak_rss_bytes(),
    }


def _valid_result(payload: Any) -> bool:
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        return False
    if payload["status"] == "ok":
        summary = payload.get("summary")
        if not isinstance(summary, dict) or not isinstance(summary.get("axes"), list):
            return False
        if not isinstance(payload.get("prepared", []), list):
            return False
        if not isinstance(payload.get("data_notes", {}), dict):
            return False
    return True


def launch(request: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Run one regime fit in a disposable child process via the shared launcher."""
    with tempfile.TemporaryDirectory(prefix="regime-fit-child-") as tmpdir:
        result_path = Path(tmpdir) / "result.json"
        child_request = {**dict(request), "result_path": str(result_path)}
        failure = _launcher.launch_module(
            "services.research.regime.fit_process",
            child_request,
            timeout=TIMEOUT_SECONDS,
        )
        if failure is not None:
            return None, failure
        if not result_path.is_file():
            return None, "child_result_missing"
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, "child_result_invalid"
        if not _valid_result(payload):
            return None, "child_result_invalid"
        return payload, None


def main() -> None:
    request = json.load(sys.stdin)
    result_path = Path(str(request["result_path"]))
    try:
        payload = run_fit_body(request)
    except Exception as exc:  # noqa: BLE001 - report a bounded failure reason to the parent
        payload = {
            "status": "error",
            "reason": f"{type(exc).__name__}:{str(exc)[:300]}",
            "child_peak_rss_bytes": child_peak_rss_bytes(),
        }
    _write_json_atomic(result_path, payload)


if __name__ == "__main__":
    main()
