#!/usr/bin/env python3
"""Protected caller for the Trading Pulse page read-only browser acceptance.

Runs as a supplementary, non-gating dev release QA check and drives the
frontend CLI (``accept-persona-strategy-hosted-readonly.mjs --mode
trading-pulse``) on the exact served FE/BFF pair with the VIEWER profile only.

Contract with the CLI: one JSON document on stdin
(``profile``, ``expected``, ``sources``, ``history``), ``--mode trading-pulse``
and ``--out-dir`` as the only arguments; exit 0 accepted, 1 measured failure,
2 invalid input/runtime.  The caller maps those codes to its own exit code and
to ``pass``/``failed``/``unproven`` without rewriting them.

``sources`` is an independent same-tenant witness built HERE from direct reads
of the registry (personas, runtime bindings) and the ledger (per-runtime
telemetry summary) with a real viewer dev-login; it is never copied from the
trading-pulse endpoints under test.  ``history`` is read from the immutable
journey event named by ``--history-journey-id/--history-event-id`` (the 2317
refusal), never from current rows.

The viewer secret is read from the process environment supplied by the
protected workflow step, kept in RAM, and written only to the CLI's stdin.  It
never enters argv, logs or evidence.  Evidence: one sanitized summary plus at
most two masked screenshots, <= 5 MiB in total, uploaded with the release
evidence; nothing is retained after a release (daily growth 0).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from acceptance.trading_pulse_facts import (  # noqa: E402
    capital_return, carried_stale_cohorts, fill_rate_facts, ledger_currency, ledger_pnl_facts,
    pnl_definition, pnl_groups, raw_binding_matches, source_stale, ambiguous_registry_identity,
    served_trade_count, same_personas, same_runtime_bindings,
)

CLI_RELATIVE = "scripts/accept-persona-strategy-hosted-readonly.mjs"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
HOST_SUFFIX = ".mvl-cap.tw"
READY_TIMEOUT_SECONDS = 120
READY_SCRIPT = (
    "for (const p of ['playwright','@playwright/test']) {"
    " try { const m = await import(p);"
    " if (m.chromium && require_fs(m.chromium.executablePath())) process.exit(0); } catch {} }"
    " process.exit(3);"
).replace("require_fs(", "(await import('node:fs')).existsSync(")
CLI_TIMEOUT_SECONDS = 3600

Http = Callable[[str, str, Mapping[str, str], "bytes | None", float], "tuple[int, Any]"]
CliRunner = Callable[..., "tuple[int, str, str]"]  # (argv, stdin, timeout, cwd=None)


class Unproven(Exception):
    """The measurement could not be performed; never convertible to PASS."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _check_origin(label: str, url: str, canonical: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(HOST_SUFFIX)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.port not in (None, 443)
    ):
        raise Unproven("wrong_origin", f"{label} is not a canonical https {HOST_SUFFIX} origin")
    origin = f"https://{parsed.hostname}"
    if canonical and origin != canonical.rstrip("/"):
        raise Unproven("wrong_origin", f"{label} differs from the canonical origin")
    return origin


def default_http(
    url: str, method: str, headers: Mapping[str, str], body: "bytes | None", timeout: float
) -> "tuple[int, Any]":
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        response = urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 (https checked)
        status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        return status, {}


def default_cli_runner(
    argv: Sequence[str], stdin: bytes, timeout: float, cwd: "str | None" = None
) -> "tuple[int, str, str]":
    # Minimal environment: nothing from the workflow (secrets included) leaks.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}
    try:
        proc = subprocess.run(  # noqa: S603
            list(argv), input=stdin, capture_output=True, timeout=timeout, env=env, check=False, cwd=cwd
        )
    except subprocess.TimeoutExpired:
        return 124, "", "cli timed out"
    except OSError as exc:
        return 127, "", f"cli could not be started: {type(exc).__name__}"
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


SCHEMA = "pantheon.dev-trading-pulse-readonly-qa-caller.v1"
MODE = "trading-pulse"
VIEWER = "VIEWER"
MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
MAX_RUNTIMES = 200
MAX_IMAGES = 2
SUMMARY_SCHEMA = "trading-pulse-browser-readonly.v1"
STAGES = ("paper", "canary", "live", "broker_sandbox")
# Canonical labels the existing Journey page renders for the wire reason code.
REASON_TEXT = {"insufficient_cash": {"zh-TW": "現金不足", "en-US": "Not enough cash"}}
EXIT_BY_OUTCOME = {"pass": 0, "failed": 1, "unproven": 2}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _number(value: Any) -> "float | None":
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _pnl_period(raw: Mapping[str, Any]) -> "str | None":
    """Period basis the frontend CLI compares: pnl_period, else pnl_period_label, else pnl_period_start_at.

    Never a composed start/end string; a missing fact stays None (unproven group).
    """
    value = raw.get("pnl_period")
    if isinstance(value, Mapping):
        value = value.get("start_at")
    for candidate in (value, raw.get("pnl_period_label"), raw.get("pnl_period_start_at")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    return None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _is_probe(persona: Mapping[str, Any]) -> bool:
    """Same exclusion rule the BFF read model and the stage probe use."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from services.control_plane.persona.persona_policy_resolver import non_trading_identity_source  # noqa: PLC0415
    from services.control_plane.bff.persona_paper_enrollment import is_probe_or_test_persona  # noqa: PLC0415
    return bool(non_trading_identity_source(persona) or is_probe_or_test_persona(persona))


Probe = Callable[[Mapping[str, Any]], bool]


class Caller:
    def __init__(
        self,
        args: argparse.Namespace,
        environ: Mapping[str, str],
        *,
        http: Http = default_http,
        cli_runner: CliRunner = default_cli_runner,
        probe: Probe = _is_probe,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.args, self.environ = args, environ
        self.http, self.cli_runner, self.probe, self.now = http, cli_runner, probe, now
        self.secrets: list[str] = []
        self.token = ""

    def _redact(self, text: str) -> str:
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return text

    # -- reads -----------------------------------------------------------
    def _get(self, bff: str, path: str, bare: bool = False) -> Any:
        status, doc = self.http(bff + path, "GET", {"Authorization": f"Bearer {self.token}",
                                                    "Accept": "application/json"}, None, 30)
        if status != 200 or not isinstance(doc, dict):
            raise Unproven("source_unavailable", f"independent read {path.split('?')[0]} returned HTTP {status}")
        meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
        bad = {"unavailable", "degraded"}
        if meta.get("status") in bad or meta.get("read_state") == "unavailable" or any(
                isinstance(s, dict) and s.get("status") in bad for s in (meta.get("surfaces") or {}).values()):
            raise Unproven("source_unavailable", f"independent read {path.split('?')[0]} is degraded")
        if bare and "data" not in doc:
            # The strategy-spec owner read sends the document at top level (no data envelope).
            return {k: v for k, v in doc.items() if k != "meta"}
        return doc.get("data")

    def _login(self, bff: str) -> None:
        status, login = self.http(
            f"{bff}/bff/auth/dev-login", "POST", {"Content-Type": "application/json", "Accept": "application/json"},
            json.dumps({"grant_type": "client_credentials", "client_id": self.profile["client_id"],
                        "client_secret": self.profile["client_secret"]}).encode(), 30)
        token = login.get("access_token") if isinstance(login, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            raise Unproven("viewer_auth_unavailable", "viewer dev-login for the independent witness failed")
        self.token = token
        self.secrets.append(token)
        status, me = self.http(f"{bff}/bff/me", "GET", {"Authorization": f"Bearer {token}",
                                                         "Accept": "application/json"}, None, 30)
        data = me.get("data") if isinstance(me, dict) else None
        if status != 200 or not isinstance(data, dict) or data.get("tenant_id") != self.args.tenant_id:
            raise Unproven("viewer_tenant_mismatch", "authenticated viewer is not in the tested tenant")

    def _identity(self, fe: str, bff: str) -> dict:
        status, manifest = self.http(f"{fe}/deployment.json", "GET", {"Accept": "application/json"}, None, 30)
        if status != 200 or not isinstance(manifest, dict):
            raise Unproven("identity_unreachable", "FE deployment identity unavailable")
        status, version = self.http(f"{bff}/bff/version", "GET", {"Accept": "application/json"}, None, 30)
        if status != 200 or not isinstance(version, dict):
            raise Unproven("identity_unreachable", "BFF version identity unavailable")
        live_fe = str(manifest.get("frontendSha") or manifest.get("commit") or "")
        live_bff = str(version.get("source_commit_sha") or version.get("commit") or "")
        posture = version.get("config_posture") if isinstance(version.get("config_posture"), dict) else {}
        if live_fe != self.args.fe_sha or live_bff != self.args.bff_sha:
            raise Unproven("pair_mismatch", "served FE/BFF differs from the accepted pair")
        if posture.get("auth_mode") != "strict" or posture.get("auth_stub") is True:
            raise Unproven("auth_posture", "BFF auth posture is not strict")
        return {"fe": live_fe, "bff": live_bff, "auth_mode": "strict"}

    def _roster(self, bff: str) -> "tuple[list, list]":
        people = self._get(bff, "/api/v1/personas")
        bindings = self._get(bff, "/api/v1/runtime-bindings")
        if not isinstance(people, list) or not isinstance(bindings, list):
            raise Unproven("source_shape", "registry roster is malformed")
        return people, bindings

    def _strategy_symbol(self, bff: str, b: dict, meta: dict, cache: dict) -> "tuple[str, str]":
        """Underlying symbol from the strategy-spec owner read (never the pulse endpoint or telemetry).

        Returns (symbol, "") or ("", missing-fact reason). One symbol only: an ambiguous scope is no source.
        """
        sid = str(b.get("strategy_id") or meta.get("strategy_id") or "")
        if not sid:
            return "", "binding has no strategy_id to resolve the symbol"
        if sid not in cache:
            try:
                cache[sid] = self._get(bff, f"/api/v1/knowledge/strategy-specs/{quote(sid, safe='')}",
                                    bare=True)
            except Unproven:
                cache[sid] = None
        doc = cache[sid]
        if not isinstance(doc, dict):
            return "", "strategy-spec owner read is unavailable"
        owner = doc.get("owner_tenant") or doc.get("tenant_id")
        if owner not in (None, "") and owner != self.args.tenant_id:
            return "", "strategy-spec belongs to another tenant"
        found = doc.get("strategy_id") or doc.get("id")
        if found not in (None, "") and str(found) != sid:
            return "", "strategy-spec owner read answered for a different strategy"
        md = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        spec = next((c for c in (md.get("strategy_spec"), doc.get("strategy_spec"), doc.get("spec"), doc)
                     if isinstance(c, dict)), {})
        scope = next((c for c in (spec.get("market_scope"), doc.get("market_scope")) if isinstance(c, dict)), {})
        symbols = {str(x).strip() for x in (scope.get("symbols") or []) if str(x).strip()}
        if len(symbols) != 1:
            return "", "strategy-spec names no single underlying symbol"
        return symbols.pop(), ""

    def build_sources(self, bff: str) -> dict:
        """Independent same-tenant registry + ledger witness (never the pulse endpoint)."""
        tenant = self.args.tenant_id
        people, bindings = self._roster(bff)
        directory = {str(p.get("persona_id") or p.get("id")): p for p in people
                     if isinstance(p, dict) and p.get("tenant_id") == tenant}
        scoped: list[tuple[dict, str, str]] = []
        for b in bindings:
            if not isinstance(b, dict):
                raise Unproven("source_shape", "runtime binding is not an object")
            if str(b.get("status") or "").strip().lower() in {"retired", "failed"} or b.get("retired_at"):
                continue
            stage = b.get("deployment_stage") or b.get("deployment_mode")
            if stage not in STAGES:
                continue
            meta = b.get("metadata") if isinstance(b.get("metadata"), dict) else {}
            claims = {v for v in (b.get("tenant_id"), meta.get("tenant_id")) if v not in (None, "")}
            if claims and tenant not in claims:
                continue
            if claims != {tenant}:
                raise Unproven("binding_tenant_unverified", "runtime binding tenant claim is missing")
            pid = str(b.get("persona_id") or "")
            if pid not in directory:
                raise Unproven("identity_missing", "runtime binding persona is not in the tenant directory")
            scoped.append((b, pid, stage))
        if len(scoped) > MAX_RUNTIMES:
            raise Unproven("runtime_count_cap_exceeded", "too many runtimes for the bounded witness")
        if ambiguous_registry_identity(list(filter(lambda p: isinstance(p, dict) and p.get("tenant_id") == tenant, people)),
                                       [b for b, _, _ in scoped]):
            raise Unproven("identity_ambiguous", "registry repeats or conflicts on a persona, runtime or binding")
        rows: list[dict] = []
        excluded: list[dict] = []
        ledger: dict[str, Any] = {}
        pnl_ledger: dict[str, Any] = {}
        bindings_by_runtime: dict[str, dict] = {}
        spec_cache: dict[str, Any] = {}
        for b, pid, stage in scoped:
            person = directory[pid]
            runtime = str(b.get("runtime_id") or "")
            bid = str(b.get("runtime_binding_id") or b.get("binding_id") or b.get("id") or "")
            if self.probe(person):
                excluded.append({"persona_id": pid, "persona_name": str(person.get("name") or ""),
                                 "runtime_id": runtime})
                continue
            raw = self._get(bff, f"/api/v1/telemetry/{quote(runtime, safe='')}/summary")
            if not isinstance(raw, dict) or raw.get("tenant_id") != tenant or not raw_binding_matches(raw, bid) or (
                    raw.get("runtime_id") not in (None, "") and raw.get("runtime_id") != runtime):
                raise Unproven("telemetry_scope", "ledger telemetry is not scoped to the tested binding")
            ledger[runtime] = raw
            raw = ledger_pnl_facts(raw, bid, binding=b)
            pnl_ledger[runtime] = raw
            bindings_by_runtime[runtime] = b
            meta = b.get("metadata") if isinstance(b.get("metadata"), dict) else {}
            symbol, missing = self._strategy_symbol(bff, b, meta, spec_cache)
            fills = served_trade_count(raw)
            period = _pnl_period(raw)
            currency, conflict = ledger_currency(raw, bid)
            if conflict:
                raise Unproven("raw_pnl_currency_ledger_mismatch", "raw PnL currency contradicts independent ledger facts")
            row = {
                "persona_id": pid, "persona_name": str(person.get("name") or ""), "runtime_id": runtime,
                "binding_id": bid, "underlying_symbol": str(symbol or ""), "stage": stage,
                "ledger_fill_count": _number(fills), "pnl": _number(raw.get("pnl")),
                "return_on_capital": _number(capital_return(raw, stage, bid, binding=b)),
                "pnl_currency": currency,
                "pnl_period": period,
                "pnl_period_start_at": raw.get("pnl_period_start_at"),
                "pnl_period_end_at": raw.get("pnl_at"), "pnl_definition": pnl_definition(raw),
                "source_status": "stale" if source_stale(raw, binding_id=bid, binding=b) else "available",
                **fill_rate_facts(raw, symbol, binding=b),
            }
            if not row["persona_name"]:
                raise Unproven("identity_missing", f"persona name is missing for operator row {runtime}")
            if not row["underlying_symbol"]:
                raise Unproven("identity_missing", f"underlying symbol has no independent source for operator row "
                               f"{row['persona_name']} ({runtime}): {missing}")
            rows.append(row)
        if not rows:
            raise Unproven("empty_roster", "independent operator roster is empty")
        people_after, bindings_after = self._roster(bff)
        if not (same_personas(people, people_after) and same_runtime_bindings(bindings, bindings_after)):
            raise Unproven("roster_changed_during_read", "registry roster changed while the witness was read")
        facts = [{**r, "raw": pnl_ledger[r["runtime_id"]], "binding": bindings_by_runtime[r["runtime_id"]]}
                 for r in rows]
        carried = carried_stale_cohorts(facts)
        for row in rows:
            if (row["stage"], row["pnl_currency"], row["pnl_definition"]) in carried and row["source_status"] != "stale":
                raw = pnl_ledger[row["runtime_id"]]
                binding = bindings_by_runtime[row["runtime_id"]]
                if source_stale(raw, binding_id=row["binding_id"], binding=binding, degraded_is_stale=True):
                    row["source_status"] = "stale"
                    row["return_on_capital"] = None
                    row.update(fill_rate_facts(raw, row["underlying_symbol"], binding=binding, degraded_is_stale=True))
        groups = pnl_groups(facts, include_members=True)
        return {
            "tenant_id": tenant, "captured_at": self.now().isoformat(),
            "provenance": [
                {"source": "registry:/api/v1/personas+/api/v1/runtime-bindings", "sha256": _digest([people, bindings])},
                {"source": "ledger:/api/v1/telemetry/{runtime}/summary", "sha256": _digest(ledger)},
                {"source": "strategy:/api/v1/knowledge/strategy-specs/{strategy_id}", "sha256": _digest(spec_cache)},
            ],
            "rows": rows, "excluded": excluded, "pnl_groups": groups,
        }

    def build_history(self, bff: str, sources: dict) -> dict:
        a = self.args
        if not (a.history_journey_id and a.history_event_id):
            raise Unproven("missing_history", "immutable history event identity is required")
        env = a.history_environment
        qs = "?" + urlencode({"tenant_id": a.tenant_id, "environment": env})
        base_path = f"/bff/management/trade-journeys/{quote(a.history_journey_id, safe='')}"
        detail = self._get(bff, base_path + qs)
        timeline = self._get(bff, base_path + "/timeline" + qs)
        row = (detail or {}).get("row") or (detail or {}).get("journey") or detail
        events = (timeline or {}).get("items") or (timeline or {}).get("events") if isinstance(timeline, dict) else None
        if not isinstance(row, dict) or not isinstance(events, list):
            raise Unproven("history_unavailable", "immutable journey detail/timeline is unavailable")
        event = next((e for e in events if isinstance(e, dict)
                      and a.history_event_id in (e.get("source_event_id"), e.get("event_id"))), None)
        if event is None:
            raise Unproven("history_unavailable", "immutable history event is not in the journey timeline")
        outcome = row.get("outcome") if isinstance(row.get("outcome"), dict) else {}
        cause = event if event.get("reason_code") else outcome
        detail_src = cause.get("reason_detail") if isinstance(cause.get("reason_detail"), dict) else cause
        code = str(cause.get("reason_code") or "")
        text = REASON_TEXT.get(code)
        pid = str(row.get("persona_id") or "")
        name = next((r["persona_name"] for r in sources["rows"] if r["persona_id"] == pid), None) or str(
            row.get("persona_name") or "")
        if text is None or not (pid and name):
            raise Unproven("history_unavailable", "historical refusal reason or persona is not resolvable")
        return {
            "journey_id": a.history_journey_id, "event_id": a.history_event_id, "persona_id": pid,
            "persona_name": name, "tenant_id": a.tenant_id, "environment": env,
            "symbol": str(row.get("symbol") or row.get("underlying_symbol") or ""), "reason_code": code,
            "reason_text": text, "required": _number(detail_src.get("required")),
            "available": _number(detail_src.get("available")),
            "requested_quantity": _number(detail_src.get("requested_quantity")),
            "submitted_to_broker": cause.get("submitted_to_broker"),
            "occurred_at": str(event.get("occurred_at") or ""),
        }

    # -- evidence --------------------------------------------------------
    def _collect(self, out_dir: Path, evidence_dir: Path, evidence: dict) -> "dict | None":
        dirs = sorted((d for d in out_dir.glob("trading-pulse-*") if d.is_dir() and not d.is_symlink()),
                      key=lambda d: d.stat().st_mtime)
        if not dirs:
            return None
        d = dirs[-1]
        summary = d / "summary.json"
        if not summary.is_file() or summary.is_symlink():
            return None
        images = sorted(p for p in d.glob("*.png") if p.is_file() and not p.is_symlink())
        total = summary.stat().st_size + sum(p.stat().st_size for p in images)
        if len(images) > MAX_IMAGES or total > MAX_EVIDENCE_BYTES:
            raise Unproven("evidence_budget", "CLI evidence exceeds two screenshots or 5 MiB")
        text = self._redact(summary.read_text("utf-8", "replace"))
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / "trading-pulse-summary.json").write_text(text)
        names = []
        for p in images:
            shutil.copyfile(p, evidence_dir / f"trading-pulse-{p.name}")
            names.append(f"trading-pulse-{p.name}")
        evidence["evidence_files"] = ["trading-pulse-summary.json", *names]
        evidence["evidence_bytes"] = total
        try:
            doc = json.loads(text)
        except ValueError:
            return {"parse_error": True}
        return doc if isinstance(doc, dict) else {"parse_error": True}

    # -- main ------------------------------------------------------------
    def run(self) -> dict:
        a = self.args
        evidence: dict[str, Any] = {
            "schema_version": SCHEMA, "started_at": _now(), "supplementary_not_a_release_gate": True,
            "mode": MODE, "run": {"root": a.root_run_id, "attempt": a.run_attempt, "fe": a.fe_sha, "bff": a.bff_sha},
            "outcome": "unproven",
        }
        tmp = Path(tempfile.mkdtemp(prefix="pantheon-pulse-qa-"))
        os.chmod(tmp, 0o700)
        try:
            self._run(evidence)
        except Unproven as exc:
            evidence.update(outcome="unproven", reason_code=exc.code, reason=self._redact(str(exc)))
        except Exception as exc:  # noqa: BLE001 - any runtime failure stays an honest unproven record
            evidence.update(outcome="unproven", reason_code="runtime_error",
                            reason=self._redact(f"{type(exc).__name__}: {exc}")[:500])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        evidence["finished_at"] = _now()
        return evidence

    def _run(self, evidence: dict) -> None:
        a = self.args
        for label in ("fe_sha", "bff_sha"):
            if not SHA40.match(getattr(a, label) or ""):
                raise Unproven("bad_pair", f"{label} is not an exact 40-hex SHA")
        if not (a.root_run_id and a.tenant_id):
            raise Unproven("missing_input", "root run and tenant identity are required")
        if a.history_environment not in ("paper", "canary", "live"):
            raise Unproven("missing_input", "history environment is invalid")
        fe = _check_origin("DEV_FE_URL", a.fe_url, "https://app.dev.mvl-cap.tw")
        bff = _check_origin("DEV_BFF_URL", a.bff_url, "https://api.dev.mvl-cap.tw")
        cid = self.environ.get(f"DEV_BFF_DEV_LOGIN_{VIEWER}_CLIENT_ID", "")
        secret = self.environ.get(f"DEV_BFF_DEV_LOGIN_{VIEWER}_CLIENT_SECRET", "")
        if not cid or not secret:
            raise Unproven("missing_profile", "viewer credentials are not configured")
        self.secrets.append(secret)
        self.profile = {"client_id": cid, "client_secret": secret}

        cli = Path(a.frontend_checkout) / CLI_RELATIVE
        if not cli.is_file() or cli.is_symlink():
            raise Unproven("missing_cli", "qualified frontend CLI is absent from the exact FE revision")
        if "trading-pulse" not in cli.read_text("utf-8", "replace"):
            raise Unproven("missing_cli_mode", "frontend CLI has no trading-pulse mode")
        evidence["cli"] = {"path": CLI_RELATIVE, "sha256": hashlib.sha256(cli.read_bytes()).hexdigest()}
        ready, _, ready_err = self.cli_runner(["node", "--input-type=module", "-e", READY_SCRIPT], b"",
                                              READY_TIMEOUT_SECONDS, cwd=a.frontend_checkout)
        evidence["cli_ready"] = {"exit_code": ready}
        if ready != 0:
            raise Unproven("cli_not_ready", "frontend CLI dependencies/browser are not prepared: "
                           + self._redact(ready_err)[-300:])

        evidence["identity_before"] = self._identity(fe, bff)
        self._login(bff)
        sources = self.build_sources(bff)
        history = self.build_history(bff, sources)
        evidence["witness"] = {
            "persona_count": len({r["persona_id"] for r in sources["rows"]}),
            "runtime_count": len(sources["rows"]), "excluded_count": len(sources["excluded"]),
            "pnl_group_count": len(sources["pnl_groups"]), "provenance": sources["provenance"],
            "history_witness_digest": _digest(history),
        }
        payload = {
            "profile": self.profile,
            "expected": {"fe": a.fe_sha, "bff": a.bff_sha, "tenant_id": a.tenant_id},
            "sources": sources, "history": history,
        }
        out_dir = Path(a.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(out_dir, 0o700)
        code, out, err = self.cli_runner(
            ["node", str(cli), "--mode", MODE, "--out-dir", str(out_dir)],
            json.dumps(payload, separators=(",", ":")).encode(), CLI_TIMEOUT_SECONDS, cwd=a.frontend_checkout)
        evidence["cli_result"] = {"exit_code": code, "stdout_tail": self._redact(out)[-2000:],
                                  "stderr_tail": self._redact(err)[-2000:]}
        summary = self._collect(out_dir, Path(a.evidence_dir), evidence) if a.evidence_dir else None
        evidence["identity_after"] = self._identity(fe, bff)  # drift raises Unproven
        if code == 2 or code not in (0, 1):
            raise Unproven("cli_invalid_input_or_runtime", f"CLI exited {code} (invalid input or runtime)")
        if code == 1:
            evidence["outcome"] = "failed"
            return
        # Exit 0 alone is not enough: the retained summary must say accepted.
        if not isinstance(summary, dict) or summary.get("schema") != SUMMARY_SCHEMA or summary.get("pass") is not True \
                or summary.get("mode") != "acceptance":
            raise Unproven("summary_missing", "CLI exited 0 without a positive acceptance summary")
        runs = {(r.get("locale"), r.get("width")) for r in summary.get("runs") or [] if isinstance(r, dict)}
        if runs != {("zh-TW", 1440), ("zh-TW", 390), ("en-US", 1440)}:
            raise Unproven("summary_incomplete", "summary lacks the three locale/viewport runs")
        evidence["outcome"] = "pass"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("fe-url", "bff-url", "fe-sha", "bff-sha", "root-run-id", "run-attempt", "tenant-id",
                 "history-journey-id", "history-event-id", "frontend-checkout", "out-dir", "evidence-dir",
                 "evidence-out"):
        p.add_argument(f"--{name}", default="")
    p.add_argument("--history-environment", default="paper")
    return p


def main(argv: "Sequence[str] | None" = None, environ: "Mapping[str, str] | None" = None, **kw: Any) -> int:
    args = build_parser().parse_args(argv)
    if not args.evidence_out or not args.out_dir:
        print("--evidence-out and --out-dir are required", file=sys.stderr)
        return 2
    caller = Caller(args, os.environ if environ is None else environ, **kw)
    evidence = caller.run()
    dest = Path(args.evidence_out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    os.chmod(dest, 0o600)
    print(json.dumps({"outcome": evidence["outcome"], "reason_code": evidence.get("reason_code")}))
    return EXIT_BY_OUTCOME[evidence["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
