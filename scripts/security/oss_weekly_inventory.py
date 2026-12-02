#!/usr/bin/env python3
"""Weekly OSS inventory (PERSONA-TOOL-OSS-A-20261201).

Recomputes, from the current checkout, what is declared/locked/built (Python
constraints + locks, Dockerfile/compose images, GitHub Actions) and optionally
resolves the official latest stable release from allowlisted registries.
Unknown states are separate fields, never blank success. Output is a single
bounded JSON artifact (default cap 10 MiB) keyed by ISO week so same-week
reruns supersede; a staleness check marks missing/old reports explicitly.
Read-only: never bumps pins, deploys, or approves anything.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

MAX_BYTES = 10 * 1024 * 1024
STALE_AFTER_DAYS = 8
ALLOWED_HOSTS = {"pypi.org", "registry.npmjs.org"}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
PIN_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)(?:\[[^]]+\])?\s*==\s*([^\s;#\\]+)")
FROM_RE = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.IGNORECASE)
IMAGE_RE = re.compile(r"^\s*image:\s*(\S+)")
USES_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}

Fetcher = Callable[[str], dict[str, Any]]


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def iso_week(day: dt.date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_pins(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = PIN_RE.match(line)
        if m:
            pins[norm(m.group(1))] = m.group(2)
    return pins


def scan_python(root: Path) -> tuple[list[dict], list[dict]]:
    """Return (lock_files, components). Components are per (lock, package)."""
    files, comps = [], []
    rels = [p.relative_to(root) for p in
            [*(root / "dependencies").glob("constraints-*.txt"),
             *(root / "dependencies/locks").glob("*.txt")]]
    for rel in sorted(rels, key=str):
        path = root / rel
        if not path.is_file():
            continue
        pins = parse_pins(path)
        files.append({"path": str(rel), "sha256": sha256_file(path), "pins": len(pins)})
        kind = "constraint" if rel.name.startswith("constraints-") else "lock"
        for pkg, ver in sorted(pins.items()):
            comps.append(
                {"ecosystem": "pypi", "name": pkg, "source": str(rel), "source_kind": kind,
                 "locked_version": ver}
            )
    return files, comps


def iter_files(root: Path, pattern: str):
    for path in sorted(root.rglob(pattern)):
        if not SKIP_DIRS.intersection(path.relative_to(root).parts):
            yield path


def scan_images(root: Path) -> list[dict]:
    out = []
    for path in iter_files(root, "Dockerfile*"):
        if not path.is_file():
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            m = FROM_RE.match(line)
            if m and m.group(1).lower() != "scratch" and "$" not in m.group(1):
                out.append(image_record(m.group(1), f"{path.relative_to(root)}:{n}"))
    for path in iter_files(root, "docker-compose*.yml"):
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            m = IMAGE_RE.match(line)
            if m and "$" not in m.group(1):
                out.append(image_record(m.group(1), f"{path.relative_to(root)}:{n}"))
    return out


def image_record(ref: str, source: str) -> dict:
    digest = ref.split("@", 1)[1] if "@" in ref else None
    base = ref.split("@", 1)[0]
    name, _, tag = base.rpartition(":") if ":" in base.rsplit("/", 1)[-1] else (base, "", "")
    return {"ecosystem": "image", "name": name, "tag": tag or None, "digest_pinned": digest is not None,
            "digest": digest, "source": source,
            "deployed_readback": "unavailable_from_checkout"}


def scan_actions(root: Path) -> list[dict]:
    seen: dict[tuple[str, str], int] = {}
    wf = root / ".github" / "workflows"
    for path in sorted(wf.glob("*.y*ml")) if wf.is_dir() else []:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = USES_RE.match(line)
            if m and "@" in m.group(1) and not m.group(1).startswith("./"):
                action, ref = m.group(1).split("@", 1)
                seen[(action, ref)] = seen.get((action, ref), 0) + 1
    return [{"ecosystem": "github-action", "name": a, "ref": r,
             "sha_pinned": bool(re.fullmatch(r"[0-9a-f]{40}", r)), "uses": c}
            for (a, r), c in sorted(seen.items())]


def http_json(url: str, timeout: float = 10.0, retries: int = 2) -> dict[str, Any]:
    host = re.match(r"https://([^/]+)/", url)
    if not host or host.group(1) not in ALLOWED_HOSTS:
        raise ValueError("host_not_allowlisted")
    last: Exception | None = None
    for _ in range(retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 allowlisted
                body = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("response_too_large")
            return json.loads(body)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            last = exc
    raise RuntimeError(type(last).__name__ if last else "unknown")


STABLE_RE = re.compile(r"^\d+(\.\d+)*$")


def latest_pypi(name: str, fetch: Fetcher) -> dict:
    try:
        data = fetch(f"https://pypi.org/pypi/{name}/json")
    except Exception as exc:  # noqa: BLE001 - recorded as source_unreachable
        return {"latest_status": "source_unreachable", "error": str(exc)[:80]}
    releases = data.get("releases", {})
    stable = [v for v, files in releases.items()
              if STABLE_RE.match(v) and files and not all(f.get("yanked") for f in files)]
    if not stable:
        return {"latest_status": "no_stable_release"}
    key = lambda v: tuple(int(p) for p in v.split("."))  # noqa: E731
    best = max(stable, key=key)
    upload = min((f.get("upload_time_iso_8601", "") for f in releases[best]), default="")
    return {"latest_status": "ok", "latest_stable": best, "released": upload[:10] or None}


def decide(comp: dict) -> str:
    st = comp.get("latest_status")
    if st != "ok":
        return "unknown_source"
    if comp["locked_version"] == comp["latest_stable"]:
        return "keep"
    cur, new = comp["locked_version"], comp["latest_stable"]
    try:
        a = tuple(int(p) for p in cur.split("."))
        b = tuple(int(p) for p in new.split("."))
    except ValueError:
        return "test_candidate"
    return "test_candidate_major" if b[0] > a[0] else "test_candidate"


def build_report(root: Path, today: dt.date, fetch: Fetcher | None, head_sha: str,
                 max_lookups: int, owners_hint: str = "see OSS_INTEGRATION_CHECKLIST.md",
                 receipt: Path | None = None) -> dict:
    files, comps = scan_python(root)
    images, actions = scan_images(root), scan_actions(root)
    # one lookup per distinct package; constraints are the shared baseline
    lookups: dict[str, dict] = {}
    if fetch is None:
        for c in comps:
            c.update({"latest_status": "not_queried"})
    else:
        for c in comps:
            if c["source_kind"] != "constraint":
                c.update({"latest_status": "not_queried_lock_transitive"})
                continue
            if c["name"] not in lookups:
                lookups[c["name"]] = (latest_pypi(c["name"], fetch)
                                      if len(lookups) < max_lookups
                                      else {"latest_status": "lookup_budget_exhausted"})
            c.update(lookups[c["name"]])
    for c in comps:
        c["disposition"] = decide(c) if "latest_status" in c else "unknown_source"
        c["owner"] = owners_hint
    for coll in (images, actions):
        for c in coll:
            c["disposition"] = ("keep" if c.get("digest_pinned") or c.get("sha_pinned")
                                else "review_pin")
            c["latest_status"] = "not_queried"
    report = {
        "schema": "oss-weekly-inventory/v1",
        "week": iso_week(today),
        "generated_on": today.isoformat(),
        "head_sha": head_sha,
        "supersedes": "same-week reruns replace earlier reports (same artifact name)",
        "next_check": (today + dt.timedelta(days=7)).isoformat(),
        "lock_files": files,
        "counts": {"python_components": len(comps), "images": len(images),
                   "actions": len(actions), "lock_files": len(files)},
        "unavailable": ["frontend npm lock (execute-plans repo owner)",
                        "inline pip installs not enumerated"],
        "deployed": deployed_readback(receipt, root, today),
        "truncated": False,
        "components": comps, "images": images, "actions": actions,
    }
    return enforce_cap(report)


RECEIPT_KEYS = ("pantheon_sha", "deployment_id", "gateway_image_id", "adapter_image_id",
                "gateway_openclaw_version", "adapter_openclaw_cli_version",
                "gateway_upstream_commit_label", "gateway_config_image")


def deployed_readback(receipt: Path | None, root: Path, today: dt.date) -> dict:
    """Receipt-derived deployed runner/digest readback (P0-A live probe summary).

    This is a committed receipt, not a live query: age is reported and anything
    older than the staleness window is marked stale rather than trusted.
    """
    if receipt is None:
        return {"status": "unavailable", "reason": "no_receipt_given"}
    path = receipt if receipt.is_absolute() else root / receipt
    if not path.is_file():
        return {"status": "unavailable", "reason": "receipt_missing", "source": str(receipt)}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        dv = data["deployed_versions"]
        observed = dt.datetime.fromisoformat(data["observed_at"]).date()
    except (ValueError, KeyError, TypeError) as exc:
        return {"status": "unavailable", "reason": f"receipt_unparseable:{type(exc).__name__}",
                "source": str(receipt)}
    age = (today - observed).days
    out = {"status": "stale" if age > STALE_AFTER_DAYS else "receipt_derived",
           "source": str(receipt), "schema": data.get("schema_version"),
           "observed_at": data["observed_at"], "age_days": age,
           "probe_status": data.get("probe_status"),
           "pin_checks": data.get("pin_checks", {})}
    out.update({k: dv.get(k) for k in RECEIPT_KEYS})
    return out


def enforce_cap(report: dict, cap: int = MAX_BYTES) -> dict:
    """Drop lock-transitive rows first, mark truncation explicitly."""
    def size() -> int:
        return len(json.dumps(report, sort_keys=True).encode())
    if size() <= cap:
        return report
    report["truncated"] = True
    report["incomplete"] = True  # truncated report cannot be judged complete
    comps = report["components"]
    while comps and size() > cap:
        comps.pop()
    report["truncated_note"] = "components truncated to fit size cap"
    return report


def staleness(report_path: Path | None, today: dt.date) -> dict:
    if report_path is None or not report_path.is_file():
        return {"status": "missing"}
    data = json.loads(report_path.read_text(encoding="utf-8"))
    gen = dt.date.fromisoformat(data["generated_on"])
    age = (today - gen).days
    return {"status": "stale" if age > STALE_AFTER_DAYS else "fresh", "age_days": age,
            "week": data.get("week"), "complete": not data.get("incomplete", False)}


def to_markdown(report: dict) -> str:
    c = report["counts"]
    disp: dict[str, int] = {}
    for row in report["components"] + report["images"] + report["actions"]:
        disp[row["disposition"]] = disp.get(row["disposition"], 0) + 1
    lines = [f"## OSS weekly inventory {report['week']}", "",
             f"- head `{report['head_sha'][:12]}` · generated {report['generated_on']} · next {report['next_check']}",
             f"- python rows {c['python_components']} · images {c['images']} · actions {c['actions']} · locks {c['lock_files']}",
             f"- truncated: {report['truncated']}",
             "- dispositions: " + ", ".join(f"{k}={v}" for k, v in sorted(disp.items())),
             "- unavailable: " + "; ".join(report["unavailable"])]
    d = report.get("deployed", {})
    lines.append(f"- deployed readback: {d.get('status')} "
                 + (f"(sha `{str(d.get('pantheon_sha'))[:12]}`, gateway {d.get('gateway_openclaw_version')}, "
                    f"age {d.get('age_days')}d, source {d.get('source')})" if d.get("source") and "age_days" in d
                    else f"({d.get('reason')})"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo-root", type=Path, default=Path.cwd())
    p.add_argument("--head-sha", default="unknown")
    p.add_argument("--today", default=None)
    p.add_argument("--online", action="store_true", help="query allowlisted registries")
    p.add_argument("--max-lookups", type=int, default=400)
    p.add_argument("--json-output", type=Path)
    p.add_argument("--deployed-receipt", type=Path,
                   help="P0-A live_probe_summary.json (repo-relative) for deployed runner/digest readback")
    p.add_argument("--check-staleness", type=Path, help="previous report path; exit 3 if missing/stale")
    a = p.parse_args(argv)
    today = dt.date.fromisoformat(a.today) if a.today else dt.datetime.now(dt.timezone.utc).date()
    if a.check_staleness is not None:
        s = staleness(a.check_staleness, today)
        print(json.dumps(s))
        return 0 if s["status"] == "fresh" else 3
    report = build_report(a.repo_root.resolve(), today, http_json if a.online else None,
                          a.head_sha, a.max_lookups, receipt=a.deployed_receipt)
    print(to_markdown(report))
    if a.json_output:
        a.json_output.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
