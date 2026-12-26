"""Offline judge of source-ingest cold starts (SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225).

Read-only over one directory of de-identified receipts. No network, no docker, no service start, no writes.
Exit 0 only for ``passed``; ``failed`` is an observed violation, ``unproven`` is missing or ambiguous evidence.

    python3 -I acceptance/source_ingest_cold_start.py RECEIPTS --image-id sha256:... [--revision SHA]

Receipt directory, one sub-directory per container start (two or more of the judged image; starts of other
images, such as the image before the change, are listed beside them and not judged):

* ``<start>/identity.json``  exactly these non-secret values, never the whole ``docker inspect`` output
  (it holds credentials): ``container_id``, ``started_at`` (``.State.StartedAt``), ``image_id`` (``.Image``)
  and ``revision`` (the deployed git sha from the deployment record; the image carries none)::

      docker inspect -f '{"container_id":"{{.Id}}","started_at":"{{.State.StartedAt}}","image_id":"{{.Image}}",'\\
      '"revision":"<deployed sha>"}' CONTAINER

* ``<start>/startup.log``  that start's startup lines, with docker timestamps, taken before the next start::

      docker logs --timestamps --since <started_at> CONTAINER 2>&1 | grep source_ingest_startup_

One process start writes BOTH a ``runtime`` and an ``app_ready`` total: they are one start, not two.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path

SCHEMA = "source_ingest_cold_start_acceptance.v1"
REQUIRED_STARTS = 2
MAX_APP_READY_S = 90.0
MAX_RSS_MB = 3200.0  # the mother task's "about 3.2 GB" baseline, in the log's rss_mb unit
# Each total's log timestamp minus its process_age_s must be the container's StartedAt.
START_BINDING_TOLERANCE_S = 10.0
STAGE_EVENT, TOTAL_EVENT = "source_ingest_startup_stage", "source_ingest_startup_total"
# The three measured stages and the cost fields each must carry, besides elapsed_s, rss_before_mb and rss_mb.
COST_FIELDS = {
    "schedule_store": ("bytes", "runs", "receipts"),
    "warm_latest_record": ("connectors", "source_records_scanned"),
    "warm_instrument_authority": (
        "tickers", "date_dirs", "summary_hit_dates", "files_read", "bytes_read", "hashed_files", "hashed_bytes"),
}
REQUIRED_STAGES = ("module_import", *COST_FIELDS, "warm_controller_readback")
SCOPES = ("runtime", "app_ready")  # the two clocks of one start
CHECKS = ("app_ready_time", "startup_rss", "stage_errors", "unchanged_data_rehash")


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value and (isinstance(value, int) or math.isfinite(value)))


def _time(text) -> float | None:
    """Epoch seconds of a docker RFC 3339 timestamp (nanoseconds allowed), or None without a zone."""
    if not isinstance(text, str):
        return None
    try:
        parsed = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def _startup_lines(text: str, problems: list[str]) -> list[tuple[float | None, dict]]:
    lines = []
    for raw in text.splitlines():
        if "source_ingest_startup_" not in raw:
            continue
        brace = raw.find("{")
        try:
            payload = json.loads(raw[brace:]) if brace >= 0 else None
        except (ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict) or payload.get("event") not in (STAGE_EVENT, TOTAL_EVENT):
            problems.append("malformed_startup_line")
            continue
        lines.append((_time(raw[:brace].strip()), payload))
    return lines


def _one_boot(lines, problems: list[str]) -> tuple[dict, dict, dict]:
    """(stages, totals, total log times) of the single boot in ``lines``."""
    stages: dict[str, dict] = {}
    totals: dict[str, dict] = {}
    total_times: dict[str, float | None] = {}
    for at, line in lines:
        is_total = line["event"] == TOTAL_EVENT
        kind = "total" if is_total else "stage"
        key = line.get("scope" if is_total else "stage")
        if not isinstance(key, str) or not key.strip() or (is_total and key not in SCOPES):
            problems.append(f"invalid_{'scope' if is_total else 'stage_name'}")
            continue
        target = totals if is_total else stages
        if key in target:
            problems.append(f"repeated_{kind}:{key}")
            continue
        if not is_total:
            if totals or (key == "module_import") != (not stages):
                problems.append("lines_out_of_order")
        elif key == "app_ready" and "runtime" not in totals:
            problems.append("lines_out_of_order")
        target[key] = line
        if is_total:
            total_times[key] = at
    for name in REQUIRED_STAGES:
        if name not in stages:
            problems.append(f"missing_stage:{name}")
    for scope in SCOPES:
        if scope not in totals:
            problems.append(f"missing_total:{scope}")
    return stages, totals, total_times


def _check_numbers(stages: dict, totals: dict, problems: list[str]) -> None:
    # Every stage, not only the required ones: any of them can hold the start's time or memory peak.
    for name, line in stages.items():
        for field in ("elapsed_s", "rss_mb", *(("rss_before_mb",) if name != "module_import" else ())):
            if not _is_number(line.get(field)):
                problems.append(f"invalid_or_missing:{name}.{field}")
        for field in COST_FIELDS.get(name, ()):
            if not (isinstance(line.get(field), int) and _is_number(line[field])):
                problems.append(f"invalid_or_missing:{name}.{field}")
    authority = stages.get("warm_instrument_authority", {})
    hits, dates = authority.get("summary_hit_dates"), authority.get("date_dirs")
    if _is_number(hits) and _is_number(dates) and hits > dates:
        problems.append("more_summary_hits_than_date_dirs")
    for scope, line in totals.items():
        for field in ("total_s", "rss_mb", "process_age_s"):
            if not _is_number(line.get(field)):
                problems.append(f"invalid_or_missing:{scope}.{field}")
    # Each total repeats the elapsed seconds of its own clock's stages; a lost or foreign line shows here.
    runtime_stages = {name: line.get("elapsed_s") for name, line in stages.items() if name != "module_import"}
    expected = {"runtime": runtime_stages,
                "app_ready": {name: line.get("elapsed_s") for name, line in stages.items() if name == "module_import"}}
    for scope, line in totals.items():
        if line.get("stages_s") != expected[scope]:
            problems.append(f"total_does_not_match_stages:{scope}")


def _check_binding(lines, totals: dict, total_times: dict, started: float | None, problems: list[str]) -> None:
    """Both totals, and every startup line's docker timestamp, must belong to the start in identity.json."""
    stamps = [at for at, _ in lines]
    if totals and (started is None or None in stamps):
        problems.append("log_not_bound_to_start")
    ready = total_times.get("app_ready")
    if started is not None and any(
            at is not None and (at < started - START_BINDING_TOLERANCE_S
                                or (ready is not None and at > ready + START_BINDING_TOLERANCE_S))
            for at in stamps):
        problems.append("line_outside_the_start")
    for scope, line in totals.items():
        logged, age = total_times.get(scope), line.get("process_age_s")
        if not _is_number(age):
            problems.append("log_not_bound_to_start")
        elif logged is not None and started is not None and abs(logged - age - started) > START_BINDING_TOLERANCE_S:
            problems.append("log_is_from_another_start")
    runtime, app = totals.get("runtime", {}), totals.get("app_ready", {})
    for field, problem in (("total_s", "app_ready_shorter_than_runtime"),
                           ("process_age_s", "app_ready_younger_than_runtime")):
        if _is_number(runtime.get(field)) and _is_number(app.get(field)) and app[field] < runtime[field]:
            problems.append(problem)


def _read_start(directory: Path) -> dict:
    problems: list[str] = []
    start = {"name": directory.name, "problems": problems}
    try:
        identity = json.loads((directory / "identity.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        identity = None
    identity = identity if isinstance(identity, dict) else {}
    for field in ("container_id", "started_at", "image_id", "revision"):
        value = identity.get(field)
        start[field] = (value.strip() or None) if isinstance(value, str) else None
        if start[field] is None:
            problems.append(f"missing_identity:{field}")
    started = start["started_epoch"] = _time(start["started_at"])
    if start["started_at"] is not None and started is None:
        problems.append("invalid_identity:started_at")
    try:
        text = (directory / "startup.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        problems.append("missing_startup_log")
        return start
    lines = _startup_lines(text, problems)
    boots = sum(1 for _, line in lines if line["event"] == STAGE_EVENT and line.get("stage") == "module_import")
    if boots > 1:
        # Which values belong to this start cannot be told: take none of them.
        problems.append("more_than_one_boot_in_log")
        return start
    stages, totals, total_times = _one_boot(lines, problems)
    _check_numbers(stages, totals, problems)
    _check_binding(lines, totals, total_times, started, problems)

    authority = stages.get("warm_instrument_authority")
    start["stages"] = {name: {k: v for k, v in line.items() if k not in ("event", "stage")}
                       for name, line in stages.items()}
    start["totals"] = {scope: {k: line.get(k) for k in ("total_s", "process_age_s", "rss_mb")}
                       for scope, line in totals.items()}
    rss = [line[key] for line in (*stages.values(), *totals.values())
           for key in ("rss_mb", "rss_before_mb") if _is_number(line.get(key))]
    start["max_rss_mb"] = max(rss, default=None)
    start["stage_errors"] = sorted(name for name, line in stages.items() if "error" in line)
    if authority is not None:
        summary = start["summary"] = {key: authority.get(key) for key in (
            "summary", "date_dirs", "summary_hit_dates", "files_read", "bytes_read", "hashed_files", "hashed_bytes",
            "summary_write_error")}
        summary["full_hit"] = (summary["summary"] == "loaded" and _is_number(summary["date_dirs"])
                               and summary["summary_hit_dates"] == summary["date_dirs"])
    return start


def _verdict(failed: bool, unproven: bool) -> str:
    return "failed" if failed else "unproven" if unproven else "passed"


def _checks(judged: list[dict], incomplete: bool) -> dict[str, str]:
    app = [s.get("totals", {}).get("app_ready", {}).get("total_s") for s in judged]
    rss = [s.get("max_rss_mb") for s in judged]
    checks = {
        "app_ready_time": _verdict(any(_is_number(v) and v > MAX_APP_READY_S for v in app), incomplete),
        "startup_rss": _verdict(any(_is_number(v) and v > MAX_RSS_MB for v in rss), incomplete),
        "stage_errors": _verdict(any(s.get("stage_errors") for s in judged), incomplete),
    }
    # The first start may hash every file once (summary upgrade or copied volume); a later one must not.
    failed, unknown = False, incomplete
    for start in judged[1:]:
        summary = start.get("summary") or {}
        values = [summary.get(key) for key in (
            "hashed_bytes", "hashed_files", "files_read", "date_dirs", "summary_hit_dates")]
        if summary.get("summary") != "loaded" or not all(_is_number(v) for v in values):
            unknown = True
            continue
        hashed_bytes, hashed_files, read, dates, hits = values
        if dates == 0 or hits == 0:
            unknown = True  # no stored data, or an empty summary: nothing shows unchanged data being skipped
        if hashed_bytes > 0 or hashed_files > 0:
            if read == 0:
                failed = True  # everything hashed matched: unchanged data was hashed again
            else:
                unknown = True  # some files changed: the log cannot separate them from unchanged ones
    checks["unchanged_data_rehash"] = _verdict(failed, unknown)
    return checks


def evaluate(receipts: str | Path, *, image_id: str, revision: str | None = None) -> dict:
    root = Path(receipts)
    starts = [_read_start(d) for d in sorted(root.iterdir()) if d.is_dir()] if root.is_dir() else []
    starts.sort(key=lambda s: (s.get("started_epoch") is None, s.get("started_epoch") or 0, s["name"]))
    reasons: list[str] = []
    for start in starts:
        # A start of unknown image cannot be set aside as "another version".
        start["judged"] = start.get("image_id") in (image_id, None)
    judged = [s for s in starts if s["judged"]]

    identities = [(s.get("container_id"), s.get("started_epoch")) for s in judged]
    if len(set(identities)) != len(identities):
        reasons.append("same_start_given_twice")
    if len(set(identities)) < REQUIRED_STARTS:
        reasons.append("fewer_than_two_distinct_starts")
    revisions = {s.get("revision") for s in judged}
    if len(revisions) > 1:
        reasons.append("mixed_revisions")
    if revision is not None and revisions - {revision}:
        reasons.append("unexpected_revision")
    reasons += [f"{s['name']}:{problem}" for s in judged for problem in s["problems"]]

    checks = _checks(judged, incomplete=bool(reasons))
    status = _verdict("failed" in checks.values(), bool(reasons) or set(checks.values()) != {"passed"})
    versions: dict[tuple, list[str]] = {}
    for start in starts:
        versions.setdefault((start.get("image_id"), start.get("revision")), []).append(start["name"])
        start.pop("started_epoch", None)
    return {
        "schema_version": SCHEMA,
        "status": status,
        "exit_code": 0 if status == "passed" else 1,
        "reasons": reasons,
        "checks": {name: checks[name] for name in CHECKS},
        "thresholds": {"app_ready_total_s": MAX_APP_READY_S, "rss_mb": MAX_RSS_MB},
        "denominator": {
            "starts_given": len(starts), "starts_judged": len(judged), "starts_required": REQUIRED_STARTS,
            "judged_without_problems": sum(1 for s in judged if not s["problems"]),
        },
        "versions": [{"image_id": image, "revision": rev, "starts": names, "judged": image in (image_id, None)}
                     for (image, rev), names in versions.items()],
        "starts": starts,
        "not_proven_by_this_check": [
            "/readyz answering 200 or snapshot lookups working after app_ready",
            "peak RSS between the stage-boundary samples",
            "that no start of this image was left out of the receipts",
        ],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("receipts")
    parser.add_argument("--image-id", required=True, help="image whose starts are judged (docker inspect .Image)")
    parser.add_argument("--revision", help="expected deployed git sha")
    args = parser.parse_args(argv)
    report = evaluate(args.receipts, image_id=args.image_id, revision=args.revision)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
