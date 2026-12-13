"""Dev P1 observations for the six December holds. Never launch or release a hold."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import selectors
import stat
import subprocess
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from common import canonical_task_state_lock_file, config_path, load_status, utc_now, write_status
from review_independence import agent_family
from rewrite.integration_receipt import integration_receipt_consumes_candidate
from runtime_state import promotion_admission_allowed

REPO = "ajoe734/pantheon"
ROOT = Path(__file__).resolve().parents[1]
RECEIPTS = Path.home() / "pantheon-acceptance-evidence/six-hosted-20261213"
KBAR = "INTRADAY-KBAR-CONNECTOR-20261111"
DAILY = "INTRADAY-DAILY-RECONCILE-20261111"
MEMORY = "MEMORY-WRITEBACK-WIRING-20261112"
MEMBER = "MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201"
TELEMETRY = "TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202"
AGORA = "AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208"
REFRESH = "dev-tw-market-refresh.yml"
STATE = "persona-day-acceptance.yml"
VIZ = "agora-viz-v23-hosted-proof.yml"
VERIFY = "scripts/verify_telemetry_14d_keep_set.py"


@dataclass(frozen=True)
class Case:
    generation: int
    owner: str
    reviewer: str
    hold: str
    workflow: str
    upstream: str
    layer: str
    path: str


# Exact canonical hold text digests. A different operator decision is never
# interpreted as a defect, even if it still says blocked/external_wait.
CASES = {
    KBAR: Case(6, "Codex", "Codex2", "b69e0a5f4fcf0436176b0097c9d0f7daae0319797e96125a8ae1131bdf4f23e5",
               REFRESH, "", "RC2", "scripts/finmind_kbar_1m_preflight.py"),
    DAILY: Case(2, "Claude", "Codex", "ccbb17dd3a9b307ea039b7d46e7189c4afb8d777c023e873c4567f3c631def36",
                REFRESH, "", "RC2", ""),
    MEMORY: Case(11, "Antigravity", "Codex", "", "", MEMORY, "RC2", ""),
    MEMBER: Case(12, "Antigravity", "Codex", "dac2abb0d091d89809347cb55587bec6f08c00530e986062eb17d5519732a80a",
                 STATE, "DEV-STATE-PROBE-SERVED-IMPORTS-20261213", "RC2", "scripts/dev_acceptance_stage.py"),
    TELEMETRY: Case(2, "Antigravity2", "Codex2", "fd9b4aff6e4edbbe09165bc15c98d75b5342639079ef2d2bfe6f8c517a02b5ed",
                    "", TELEMETRY + "-DEV-TAIL", "RC3 WP3.2", VERIFY),
    AGORA: Case(6, "Claude", "Antigravity", "e1071eecc783430aa8b10764324a8490d75ed093ac4844141b6d0db00f0497b1",
                VIZ, AGORA + "-DEV", "RC6", "scripts/run_agora_viz_v23_hosted_proof.py"),
}


class Gap(Exception):
    """Only fixed diagnostics go to the supervisor log."""


def require(ok, reason):
    if not ok:
        raise Gap(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def oid(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value)
            and value != "0" * 40, "missing exact revision")
    return value


def instant(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp.tzinfo is not None, "missing timezone")
    return stamp.timestamp()


def fresh(value, since, now):
    require(max(since, now - 86400) <= instant(value) <= now, "stale, future or pre-repair evidence")


def decode(data):
    def unique(items):
        result = dict(items)
        require(len(result) == len(items), "duplicate evidence fields")
        return result
    doc = json.loads(data, object_pairs_hook=unique)
    require(isinstance(doc, dict), "non-object receipt")
    return doc


def bounded(argv, deadline, limit=512 * 1024):
    """Capture a fixed command without staging an artifact or buffering an unlimited pipe."""
    require(time.monotonic() < deadline, "observation budget exhausted")
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, cwd=ROOT) as child, selectors.DefaultSelector() as poll:
        try:
            poll.register(child.stdout, selectors.EVENT_READ)
            data = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                require(remaining > 0 and poll.select(remaining), "observation timeout")
                part = os.read(child.stdout.fileno(), 65536)
                if not part:
                    break
                data.extend(part)
                require(len(data) <= limit, "evidence byte cap exceeded")
            require(child.wait(timeout=max(0, deadline-time.monotonic())) == 0,
                    "GitHub read unavailable" if argv[0] == "gh" else "missing dev ancestry or Git object")
            return bytes(data)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def api(endpoint, deadline, limit=512 * 1024):
    return bounded(["gh", "api", "--hostname", "github.com", "--method", "GET",
                    f"repos/{REPO}/actions/{endpoint}"], deadline, limit)


@dataclass(frozen=True)
class Receipt:
    data: dict
    revision: str
    ref: str
    sha256: str
    at: float
    conclusion: str = ""


def positive(value):
    return type(value) is int and value > 0


def workflow(name, since, now, deadline):
    runs = decode(api(f"workflows/{name}/runs?branch=dev&per_page=1", deadline))["workflow_runs"]
    require(len(runs) == 1, "no Dev workflow run")
    run = runs[0]
    rid, attempt = run["id"], run["run_attempt"]
    head = oid(run["head_sha"])
    require(positive(rid) and positive(attempt) and run["repository"]["full_name"] == REPO
            and run["head_repository"]["full_name"] == REPO and run["head_branch"] == "dev"
            and run["path"] == ".github/workflows/" + name
            and run["event"] in ("workflow_dispatch", "schedule")
            and run["status"] == "completed" and run["conclusion"] in ("success", "failure"),
            "need completed first-party Dev run")
    fresh(run["run_started_at"], since, now)
    start = instant(run["run_started_at"])
    fresh(run["updated_at"], start, now)
    artifact, member = {
        REFRESH: ("tw-refresh-outcome", "tw-finmind-kbar-1m-refresh-outcome.json"),
        STATE: (f"acceptance-state-verdict-{rid}-{attempt}", "acceptance-state-verdict.json"),
        VIZ: (f"agora-viz-v23-hosted-proof-{rid}-{attempt}", "evidence.json"),
    }[name]
    listing = decode(api(f"runs/{rid}/artifacts?per_page=30", deadline))
    matches = [a for a in listing["artifacts"] if a["name"] == artifact]
    require(listing["total_count"] == len(listing["artifacts"]) and len(matches) == 1,
            "missing or ambiguous workflow artifact")
    item = matches[0]
    require(positive(item["id"]) and item["expired"] is False
            and item["workflow_run"]["id"] == rid and item["workflow_run"]["head_sha"] == head
            and positive(item["size_in_bytes"]) and item["size_in_bytes"] <= 2**21,
            "artifact run, expiry or size mismatch")
    fresh(item["created_at"], start, instant(run["updated_at"]))
    raw = api(f"artifacts/{item['id']}/zip", deadline, 2**21)
    require(item["digest"] == "sha256:" + digest(raw), "GitHub artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = [f for f in archive.infolist() if f.filename == member]
        require(len(entries) == 1 and 0 < entries[0].file_size <= 524288
                and entries[0].compress_type in (0, 8), "missing or unsafe artifact entry")
        blob = archive.read(entries[0])
    data = decode(blob)
    if name == STATE:
        require(data["checkoutRevision"] == head and data["evidenceRun"]["runId"] == str(rid)
                and data["evidenceRun"]["runAttempt"] == str(attempt), "state run mismatch")
    if name != REFRESH:
        fresh(data["generatedAt" if name == STATE else "generated_at"], start, instant(run["updated_at"]))
    return Receipt(data, head, f"{rid}/{attempt}/{item['id']}", digest(blob), start, run["conclusion"])


def local(hosted, kind):
    # Never discover files, follow paths from messages, or read a script field as code.
    refs = hosted["evidence"]
    require(isinstance(refs, list) and len(refs) <= 64, "invalid evidence set")
    path = next((Path(p) for p in reversed(refs) if isinstance(p, str)
                 and Path(p).parent == RECEIPTS and re.fullmatch(kind + "-[a-f0-9]{10}.json", Path(p).name)), None)
    require(path and path.resolve() == path, "missing canonical " + kind + " receipt")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 2
                and info.st_nlink == 1 and 0 < info.st_size <= 65536, "unsafe receipt file")
        blob = stream.read(65537)
    require(len(blob) == info.st_size and path.stem.endswith("-" + digest(blob)[:10]),
            "canonical receipt digest mismatch")
    return decode(blob), digest(blob)


def ancestor(repo, older, newer, deadline):
    bounded(["git", "-C", str(repo), "--no-replace-objects", "merge-base", "--is-ancestor",
             oid(older), "origin/dev" if newer == "origin/dev" else oid(newer)], deadline)


@dataclass(frozen=True)
class Finding:
    code: str
    version: str
    defect: bool = False


def classify(source, receipt):
    d = receipt.data
    if source in (KBAR, DAILY):
        require(d["connector_id"] == "tw-finmind-kbar-1m" and d["dataset"] == "tw_price_1m",
                "different connector or dataset")
        if source == DAILY:
            return Finding("need 10 real distinct sessions, official bars and decided symbol-days >=90%", receipt.revision)
        if d["status"] == "failed" and d["reason"] == "KBar preflight execution failed: ":
            return Finding("kbar-preflight-execution-failed", receipt.revision, True)
        if d["status"] == "completed":
            r = d.get("receipt", d)
            require(r.get("session_date") and positive(r.get("requests_made")),
                    "need real session and request counts")
            return Finding("refresh observed; need null-to-first nonempty and official reconciliation", receipt.revision)
        raise Gap("wait for scheduled trading day refresh; check lease, auth and quota before retry")
    if source == MEMBER:
        pair = d["servedPair"]
        revision = oid(pair["backendSha"])
        oid(pair["frontendSha"])
        require(d["schemaVersion"] == "pantheon.dev-acceptance-state-verdict.v1"
                and d["mode"] == "state" and d["pendingReason"] == "" and d["probeRevision"] == revision
                and d["probeSource"] in ("served-revision", "checkout")
                and (d["probeSource"] != "checkout" or revision == receipt.revision),
                "unstable served pair or wrong probe revision")
        ac9, = [p for p in d["probes"] if p["id"] == "probe:persona-member-book-official-open"]
        refill, = [p for p in d["probes"] if p["id"] == "probe:persona-pool-refill"]
        require(ac9["owner"] == MEMBER and type(ac9["exit_code"]) is int, "wrong AC9 owner or exit")
        if (refill["status"] == "failed" and refill["exit_code"] == 1
                and "FileNotFoundError" in refill["detail"] and "/hypothesis_card.py'" in refill["detail"]):
            return Finding("served-refill-import-missing", revision, True)
        if ac9["exit_code"] == 77:
            return Finding("AC9 skipped 77; need active members, official bars and settlement", revision)
        require(ac9["status"] == "passed" and ac9["exit_code"] == 0, "need AC9 verdict and failure diagnosis")
        detail = decode(ac9["detail"])
        require(positive(detail["books_checked"]) and detail["books_expected"] == detail["books_checked"]
                and not detail["failed"] and not detail["pending"], "empty or incomplete book set")
        return Finding("AC9 nonempty exit 0; original hosted gate remains", revision)
    if source == AGORA:
        pair, seen = d["exact_pair"], d["observed_identity"]
        revision = oid(pair["backend_sha"])
        require(d["schema_version"] == "pantheon.agora.viz-v22-hosted-evidence.v1"
                and d["generated_by"] == "AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209"
                and seen["backend_sha"] == seen["bff_version_sha"] == revision
                and oid(pair["frontend_sha"]) == seen["frontend_sha"] and seen["registry_release"]
                and not seen["identity_conflicts"] and not seen["drift"], "Agora served pair missing or changed")
        if not pair["registry_release"] and not pair["plugin_artifacts"] and receipt.conclusion == "failure":
            return Finding("agora-static-identity-absent", revision, True)
        require(pair["registry_release"] == seen["registry_release"] and pair["plugin_artifacts"]
                and pair["plugin_artifacts"] == seen["plugin_artifacts"] and len(d["areas"]) == 13
                and all(a["result"] == "passed" for a in d["areas"].values())
                and not d["unproven_keys"] and receipt.conclusion == "success",
                "need independent identity, all 13 journeys and original verifier exit 0")
        return Finding("13 journeys observed; original program acceptance required", revision)
    raise Gap("unknown workflow")
