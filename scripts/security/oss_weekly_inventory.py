#!/usr/bin/env python3
"""Weekly OSS inventory (PERSONA-TOOL-OSS-A-20261201).

Recomputes, from the current checkout, what is declared/locked/built (Python
constraints + locks, Dockerfile/compose images, GitHub Actions) and optionally
resolves the official latest stable release from allowlisted registries.
Unknown states are separate fields, never blank success. Output is a single
bounded JSON artifact (cap 10 MiB on the exact written bytes) named by ISO
week; plan_artifacts() selects the previous week's report and the same-week /
over-count artifacts the workflow deletes, and staleness() marks a missing,
unreadable or old previous report explicitly.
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

from packaging.version import InvalidVersion, Version

MAX_BYTES = 10 * 1024 * 1024
STALE_AFTER_DAYS = 8
ARTIFACT_PREFIX = "oss-weekly-inventory-"
MAX_LIVE_WEEKS = 5  # 30-day retention spans at most 5 ISO weeks
REPORT_BRANCH = "dev"
ALLOWED_HOSTS = {"pypi.org", "registry.npmjs.org"}
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # real PyPI JSON for numpy/boto3 is 3-4 MB; transient memory bound only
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


HEADER_PY_RE = re.compile(r"--python-version\s+(\d+\.\d+)")
COPY_DEP_RE = re.compile(r"^\s*COPY\s+(?:--\S+\s+)*(dependencies/\S+\.txt)\s", re.IGNORECASE)
PY_BASE_RE = re.compile(r"(?:^|/)python:(\d+\.\d+)")


def dockerfile_runners(root: Path) -> dict[str, list[dict]]:
    """Map a dependency file to the repo Dockerfiles that install it and their base Python.

    This is the checkout's runner declaration, not a deployed readback: a lock that no
    Dockerfile copies has no runner here and its candidates are not runner candidates.
    """
    out: dict[str, list[dict]] = {}
    for path in iter_files(root, "Dockerfile*"):
        if not path.is_file():
            continue
        py, deps = None, []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = FROM_RE.match(line)
            if m and py is None:
                b = PY_BASE_RE.search(m.group(1))
                py = b.group(1) if b else None
            c = COPY_DEP_RE.match(line + " ")
            if c:
                deps.append(c.group(1))
        for dep in deps:
            out.setdefault(dep, []).append(
                {"dockerfile": str(path.relative_to(root)), "python": py})
    return out


def runner_python(record: dict) -> str | None:
    """Python the components of a dependency file actually run on, else the compile target."""
    pys = {r["python"] for r in record["runners"] if r["python"]}
    if len(pys) == 1:
        return pys.pop()
    return None if pys else record.get("target_python")


def scan_python(root: Path) -> tuple[list[dict], list[dict]]:
    """Return (lock_files, components). Components are per (lock, package)."""
    files, comps = [], []
    runners = dockerfile_runners(root)
    rels = [p.relative_to(root) for p in
            [*(root / "dependencies").glob("constraints-*.txt"),
             *(root / "dependencies/locks").glob("*.txt")]]
    for rel in sorted(rels, key=str):
        path = root / rel
        if not path.is_file():
            continue
        pins = parse_pins(path)
        head = "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[:5])
        tp = HEADER_PY_RE.search(head)
        rec = {"path": str(rel), "sha256": sha256_file(path), "pins": len(pins),
               "target_python": tp.group(1) if tp else None,
               "runners": runners.get(str(rel), [])}
        rec["runner_status"] = "repo_image" if rec["runners"] else "no_repo_image"
        rec["python"] = runner_python(rec)
        files.append(rec)
        kind = "constraint" if rel.name.startswith("constraints-") else "lock"
        for pkg, ver in sorted(pins.items()):
            comps.append(
                {"ecosystem": "pypi", "name": pkg, "source": str(rel), "source_kind": kind,
                 "locked_version": ver, "python": rec["python"],
                 "runner_status": rec["runner_status"]}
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


def pep440(v: str | None) -> Version | None:
    """PEP 440 parse; None for anything unparsable (never guessed)."""
    try:
        return Version(v) if v else None
    except InvalidVersion:
        return None


def is_stable(v: str) -> bool:
    """Final or post release with no local segment; pre/dev releases excluded."""
    pv = pep440(v)
    return pv is not None and not pv.is_prerelease and not pv.is_devrelease and pv.local is None


def latest_pypi(name: str, fetch: Fetcher) -> dict:
    try:
        data = fetch(f"https://pypi.org/pypi/{name}/json")
    except Exception as exc:  # noqa: BLE001 - recorded as source_unreachable
        return {"latest_status": "source_unreachable", "error": str(exc)[:80]}
    releases = data.get("releases", {})
    stable = [v for v, files in releases.items()
              if is_stable(v) and files and not all(f.get("yanked") for f in files)]
    if not stable:
        return {"latest_status": "no_stable_release"}
    stable.sort(key=Version, reverse=True)
    best = stable[0]
    upload = min((f.get("upload_time_iso_8601", "") for f in releases[best]), default="")
    rp = {v: next((f.get("requires_python") for f in releases[v] if f.get("requires_python")), None)
          for v in stable}
    return {"latest_status": "ok", "latest_stable": best, "released": upload[:10] or None,
            "latest_requires_python": rp[best], "_stable_desc": [(v, rp[v]) for v in stable]}


def _vtuple(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", v))


def python_allows(spec: str | None, py: str) -> bool | None:
    """Evaluate a Requires-Python spec for an X.Y runner; None when not evaluable."""
    if not spec:
        return True
    target = _vtuple(py)
    for clause in (c.strip() for c in spec.split(",") if c.strip()):
        m = re.fullmatch(r"(~=|==|!=|>=|<=|>|<)\s*([0-9][0-9.]*)(\.\*)?", clause)
        if not m:
            return None
        op, ver, star = m.group(1), _vtuple(m.group(2)), bool(m.group(3))
        width = len(ver) if star else max(len(ver), len(target))
        t = (target + (0,) * width)[:width]
        v = (ver + (0,) * width)[:width]
        cmp = (t > v) - (t < v)
        keep = max(len(ver) - 1, 1)
        ok = {"==": cmp == 0, "!=": cmp != 0, ">=": cmp >= 0, "<=": cmp <= 0, ">": cmp > 0,
              "<": cmp < 0, "~=": cmp >= 0 and target[:keep] == ver[:keep]}[op]
        if not ok:
            return False
    return True


def apply_runner_python(comp: dict, stable_desc: list[tuple[str, str | None]]) -> None:
    """Keep latest_stable as the upstream fact; add the newest release this runner can install."""
    py = comp.get("python")
    if not py:
        comp["runner_python_check"] = "no_runner_python"
        return
    verdict = python_allows(comp.get("latest_requires_python"), py)
    if verdict is True:
        comp["runner_python_check"] = "ok"
        return
    if verdict is None:
        comp["runner_python_check"] = "unparsed_requires_python"
        return
    comp["runner_python_check"] = "latest_requires_newer_python"
    comp["latest_for_runner"] = next(
        (v for v, rp in stable_desc if python_allows(rp, py) is True), None)


def decide(comp: dict) -> str:
    """PEP 440 comparison of the row's locked version with the newest usable release.

    Never proposes a downgrade: a locked version equal to or newer than the target
    (including post/local builds of it) is ``keep`` / ``keep_locked_newer``.
    """
    st = comp.get("latest_status")
    if st != "ok":
        return "unknown_source"
    cur = pep440(comp["locked_version"])
    if comp.get("runner_python_check") == "latest_requires_newer_python":
        best = pep440(comp.get("latest_for_runner"))
        if best is None or (cur is not None and best <= cur):
            return "blocked_requires_python"
        comp = {**comp, "latest_stable": comp["latest_for_runner"]}
    new = pep440(comp["latest_stable"])
    if cur is None or new is None:
        return "keep" if comp["locked_version"] == comp["latest_stable"] else "unparsed_version"
    if cur == new or Version(cur.public) == new:
        return "keep"
    if cur > new:
        return "keep_locked_newer"
    return "test_candidate_major" if new.major > cur.major else "test_candidate"


def lookup_order(comps: list[dict]) -> list[str]:
    """Distinct package names, most important first, so a budget cut is predictable.

    Packages installed by a repo image (actual runner rows) come first, then packages
    of any other row with a known Python, then the rest; alphabetical within a tier.
    """
    tier: dict[str, int] = {}
    for c in comps:
        t = 0 if c.get("runner_status") == "repo_image" else 1 if c.get("python") else 2
        tier[c["name"]] = min(t, tier.get(c["name"], 2))
    return sorted(tier, key=lambda n: (tier[n], n))


def resolve_latest(comps: list[dict], fetch: Fetcher | None, max_lookups: int) -> dict:
    """One bounded release lookup per distinct package, applied to every lock/runner row.

    Each row keeps its own ``locked_version`` and ``python``: the cached release list is
    evaluated per row, so the same package can be ``keep`` on one runner and
    ``blocked_requires_python`` on another. Budget and source failures stay explicit.
    """
    if fetch is None:
        for c in comps:
            c["latest_status"] = "not_queried"
        return {"status": "offline", "budget": max_lookups, "distinct_packages":
                len({c["name"] for c in comps}), "queried": 0, "budget_exhausted": 0}
    order = lookup_order(comps)
    lookups: dict[str, dict] = {}
    for i, name in enumerate(order):
        lookups[name] = (latest_pypi(name, fetch) if i < max_lookups
                         else {"latest_status": "lookup_budget_exhausted"})
    for c in comps:
        found = lookups[c["name"]]
        c.update({k: v for k, v in found.items() if not k.startswith("_")})
        if found.get("latest_status") == "ok":
            apply_runner_python(c, found["_stable_desc"])
    statuses: dict[str, int] = {}
    for found in lookups.values():
        statuses[found["latest_status"]] = statuses.get(found["latest_status"], 0) + 1
    return {"status": "online", "budget": max_lookups, "distinct_packages": len(order),
            "queried": min(len(order), max_lookups),
            "budget_exhausted": statuses.get("lookup_budget_exhausted", 0),
            "package_status_counts": dict(sorted(statuses.items()))}


def build_report(root: Path, today: dt.date, fetch: Fetcher | None, head_sha: str,
                 max_lookups: int, owners_hint: str = "see OSS_INTEGRATION_CHECKLIST.md",
                 receipt: Path | None = None, previous: Path | None = None,
                 environment: str = "unknown") -> dict:
    files, comps = scan_python(root)
    images, actions = scan_images(root), scan_actions(root)
    lookup_summary = resolve_latest(comps, fetch, max_lookups)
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
        "artifact_name": artifact_name(today),
        "environment": environment,
        "supersedes": "same-week reruns replace earlier reports: the workflow deletes older "
                      "artifacts with the same week name (plan_artifacts)",
        "previous": staleness(previous, today),
        "next_check": (today + dt.timedelta(days=7)).isoformat(),
        "lock_files": files,
        "counts": {"python_components": len(comps), "images": len(images),
                   "actions": len(actions), "lock_files": len(files)},
        "unavailable": ["frontend npm lock (execute-plans repo owner)",
                        "inline pip installs not enumerated"],
        "deployed": deployed_readback(receipt, root, today),
        "lookups": lookup_summary,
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


def serialize(report: dict) -> bytes:
    """The exact bytes the CLI writes; the size cap is measured on these."""
    return (json.dumps(report, indent=1, sort_keys=True) + "\n").encode()


TRUNCATABLE = ("components", "images", "actions", "lock_files")


def enforce_cap(report: dict, cap: int | None = None) -> dict:
    """Bound the final serialized bytes (metadata included) to ``cap``.

    Rows are dropped from the tail of each collection in TRUNCATABLE order
    (lock-transitive Python rows first); truncation is explicit and marks the
    report incomplete. Raises ValueError if metadata alone exceeds the cap.
    """
    cap = MAX_BYTES if cap is None else cap
    if len(serialize(report)) <= cap:
        return report
    report["truncated"] = True
    report["incomplete"] = True  # truncated report cannot be judged complete
    report["truncated_note"] = "rows dropped from the tail to fit the size cap"
    report["truncated_counts"] = {k: len(report.get(k, [])) for k in TRUNCATABLE}
    for key in TRUNCATABLE:
        rows = report.get(key, [])
        if len(serialize(report)) <= cap:
            break
        full = list(rows)
        lo, hi = 0, len(full)  # largest prefix that fits (binary search)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            report[key] = full[:mid]
            if len(serialize(report)) <= cap:
                lo = mid
            else:
                hi = mid - 1
        report[key] = full[:lo]
    report["kept_counts"] = {k: len(report.get(k, [])) for k in TRUNCATABLE}
    if len(serialize(report)) > cap:
        # kept_counts added a few bytes; trim one more row at a time if needed
        for key in reversed(TRUNCATABLE):
            while report.get(key) and len(serialize(report)) > cap:
                report[key].pop()
                report["kept_counts"][key] = len(report[key])
    if len(serialize(report)) > cap:
        raise ValueError("report metadata alone exceeds size cap")
    return report


def staleness(report_path: Path | None, today: dt.date) -> dict:
    if report_path is None or not report_path.is_file():
        return {"status": "missing"}
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
        gen = dt.date.fromisoformat(data["generated_on"])
    except (ValueError, KeyError, TypeError) as exc:
        return {"status": "unreadable", "reason": type(exc).__name__}
    age = (today - gen).days
    return {"status": "stale" if age > STALE_AFTER_DAYS else "fresh", "age_days": age,
            "week": data.get("week"), "head_sha": data.get("head_sha"),
            "complete": not data.get("incomplete", False)}


def artifact_name(day: dt.date) -> str:
    return ARTIFACT_PREFIX + iso_week(day)


def window_names(today: dt.date, weeks: int = MAX_LIVE_WEEKS + 1) -> list[str]:
    """Artifact names for this ISO week and the previous ``weeks - 1`` weeks.

    The workflow queries the artifacts API once per name (exact ``name=``
    filter), so the reader never pages through repository-wide artifacts.
    """
    return [artifact_name(today - dt.timedelta(weeks=i)) for i in range(weeks)]


def plan_artifacts(listing: list[dict], today: dt.date, current_run_id: int | None = None,
                   max_live: int = MAX_LIVE_WEEKS, branch: str = REPORT_BRANCH) -> dict:
    """Select the previous report and the artifacts to delete.

    * environment: only artifacts written by runs on ``branch`` are kept;
    * same week: newest wins (the current run's artifact when given);
    * count: at most ``max_live`` weeks stay live, older ones are deleted.
    ``previous`` is the newest kept artifact not written by the current run,
    from any week: a mid-week rerun compares against this week's scheduled
    report, while a skipped schedule leaves an older (stale) previous.
    """
    current = artifact_name(today)

    def mine(a: dict) -> bool:
        return current_run_id is not None and (a.get("workflow_run") or {}).get("id") == current_run_id

    seen: set[int] = set()
    rows = []
    for art in listing:
        if not isinstance(art, dict) or art.get("expired") or art.get("id") in seen:
            continue
        if not str(art.get("name", "")).startswith(ARTIFACT_PREFIX):
            continue
        seen.add(art["id"])
        rows.append(art)
    delete = [a for a in rows if (a.get("workflow_run") or {}).get("head_branch") != branch]
    rows = [a for a in rows if a not in delete]
    by_week: dict[str, list[dict]] = {}
    for art in rows:
        by_week.setdefault(art["name"], []).append(art)
    kept: dict[str, dict] = {}
    for name, arts in by_week.items():
        arts.sort(key=lambda a: (mine(a), a.get("created_at", ""), a["id"]), reverse=True)
        kept[name] = arts[0]
        delete.extend(arts[1:])
    weeks = sorted(kept, reverse=True)  # names embed YYYY-Www, so lexical == chronological
    for name in weeks[max_live:]:
        delete.append(kept.pop(name))
    others = [a for a in kept.values() if not mine(a)]
    prev = max(others, key=lambda a: (a.get("created_at", ""), a["id"])) if others else None
    brief = lambda a: {"id": a["id"], "name": a["name"], "created_at": a.get("created_at"),  # noqa: E731
                       "run_id": (a.get("workflow_run") or {}).get("id"),
                       "head_sha": (a.get("workflow_run") or {}).get("head_sha")}
    return {"current_name": current,
            "previous": brief(prev) if prev else None,
            "keep": [brief(kept[n]) for n in sorted(kept, reverse=True)],
            "delete": [brief(a) for a in delete]}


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
    pv = report.get("previous", {})
    lines.append(f"- previous report: {pv.get('status')}"
                 + (f" (week {pv.get('week')}, age {pv.get('age_days')}d)" if "age_days" in pv else ""))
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
    p.add_argument("--previous-report", type=Path, help="previous week's report, embedded as `previous`")
    p.add_argument("--environment", default="unknown", help="e.g. github-hosted/ubuntu-latest/refs/heads/dev")
    p.add_argument("--window-names", action="store_true", help="print artifact names to query, one per line")
    p.add_argument("--plan-artifacts", type=Path,
                   help="JSON list of artifact objects (or of {artifacts:[...]} pages); prints the plan")
    p.add_argument("--current-run-id", type=int)
    a = p.parse_args(argv)
    today = dt.date.fromisoformat(a.today) if a.today else dt.datetime.now(dt.timezone.utc).date()
    if a.window_names:
        print("\n".join(window_names(today)))
        return 0
    if a.plan_artifacts is not None:
        raw = json.loads(a.plan_artifacts.read_text(encoding="utf-8") or "[]")
        listing = []
        for item in raw if isinstance(raw, list) else [raw]:
            listing.extend(item["artifacts"] if isinstance(item, dict) and "artifacts" in item else [item])
        print(json.dumps(plan_artifacts(listing, today, a.current_run_id), sort_keys=True))
        return 0
    if a.check_staleness is not None:
        s = staleness(a.check_staleness, today)
        print(json.dumps(s))
        return 0 if s["status"] == "fresh" else 3
    report = build_report(a.repo_root.resolve(), today, http_json if a.online else None,
                          a.head_sha, a.max_lookups, receipt=a.deployed_receipt,
                          previous=a.previous_report, environment=a.environment)
    print(to_markdown(report))
    if a.json_output:
        a.json_output.write_bytes(serialize(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
