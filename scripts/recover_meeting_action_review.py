#!/usr/bin/env python3
"""Recover one explicit chair review that an earlier validator filtered.

Runs inside the existing consultation workflow executor (same Consultation
API, Research credentials, provider token and meeting-output ledger as a
normal meeting close). Modes:

  preview  read-only; verifies the provider's immutable stored chair turn,
           the frozen meeting snapshot and the live Research ticket
  apply    re-runs every preview check, then records the decision through the
           normal ``review_meeting_actions`` path (same idempotency key and
           CAS revision); the historical rejection stays in the meeting
  probe    read-only postcondition: Research ticket review receipt and the
           meeting's recovery/dispatch record

No model turn, no new meeting, no direct database/JSON edits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.consultation.meeting_outputs import read_action_status  # noqa: E402
from services.consultation.provider import (  # noqa: E402
    ContributionBlocked,
    ContributionProviderError,
    QualifiedContribution,
)
from services.consultation.meetings import (  # noqa: E402
    ReviewRecoveryRefused,
    recover_filtered_chair_review,
)


def provider_replay_key(tenant_id: str, request_id: str, participant_scope: str) -> str:
    """Same key ``HttpContributionProvider.obtain`` sends for a per-participant turn."""
    return "consultation-provider:" + hashlib.sha256(
        f"{tenant_id}\0{request_id}\0{participant_scope}".encode("utf-8")).hexdigest()


class ProviderReplayReader:
    """Read the provider's immutable completed turn; never starts a model turn."""

    def __init__(self, *, endpoint: str, bearer_token: str, service_actor: str, timeout_seconds: float) -> None:
        self.endpoint, self.bearer_token = endpoint.strip(), bearer_token.strip()
        self.service_actor, self.timeout_seconds = service_actor.strip(), timeout_seconds

    def read_completed(self, *, tenant_id: str, request_id: str, participant_scope: str):
        if not self.endpoint or not self.bearer_token:
            raise ContributionBlocked("provider URL/token is not configured", retryable=False)
        parts = urlsplit(self.endpoint)
        url = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/replay", "", ""))
        request = urllib.request.Request(url, method="POST",
            data=json.dumps({"tenant_id": tenant_id, "request_id": request_id,
                             "participant_scope": participant_scope}).encode(),
            headers={"Authorization": f"Bearer {self.bearer_token}", "Content-Type": "application/json",
                     "X-Pantheon-Service-Actor": self.service_actor, "X-Pantheon-Tenant-Id": tenant_id})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:  # noqa: S310
                parsed = json.load(response)
        except urllib.error.HTTPError as exc:
            raise ContributionBlocked(f"provider replay read failed: HTTP {exc.code}", retryable=False) from exc
        except (OSError, ValueError) as exc:
            raise ContributionBlocked(f"provider replay read failed: {exc}", retryable=True) from exc
        key = provider_replay_key(tenant_id, request_id, participant_scope)
        stored = parsed.get("response") if isinstance(parsed, dict) else None
        if (not isinstance(parsed, dict) or parsed.get("status") != "replayed"
                or parsed.get("idempotency_key") != key or not isinstance(stored, dict)):
            raise ContributionProviderError("provider replay receipt does not match the derived key")
        payload = stored["contribution"] if isinstance(stored.get("contribution"), dict) else stored
        contribution = QualifiedContribution.from_payload(
            payload, expected_tenant_id=tenant_id, expected_request_id=request_id)
        digest = hashlib.sha256(json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return contribution, {"kind": "consultation_provider_replay", "idempotency_key": key,
                              "participant_scope": participant_scope, "response_sha256": digest}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("preview", "apply", "probe"))
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--meeting", required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--chair", required=True, help="chair persona id of the closed meeting")
    parser.add_argument("--expected-revision", type=int, required=True, help="submitted ticket revision reviewed")
    parser.add_argument("--evidence-checksum", action="append", required=True,
                        help="Research evidence digest the chair read (repeat for each artifact)")
    return parser


def probe(args: argparse.Namespace, *, store: Any, transport: Any = None) -> dict[str, Any]:
    """Read-only postcondition; ``ok`` only when the recovered decision is fully visible."""
    live = read_action_status(args.tenant, args.ticket, transport=transport)
    ticket = live.get("ticket") or {}
    decision = ticket.get("review_decision") or {}
    meeting = store.get_meeting(args.meeting) or {}
    recovery = next((r for r in meeting.get("action_review_recoveries") or []
                     if r.get("action_id") == args.ticket), None)
    dispatch = next((r for r in meeting.get("action_review_dispatches") or []
                     if r.get("action_id") == args.ticket), None)
    history = [r for r in (meeting.get("synthesis") or {}).get("rejected_actions") or []
               if r.get("action_id") == args.ticket]
    checksums = sorted(e.get("checksum") for e in ticket.get("evidence_refs") or [])
    checks = {
        "ticket_read": live.get("status") == "ok",
        "decision_recorded": decision.get("review_source") == args.meeting
        and decision.get("submission_revision") == args.expected_revision,
        "evidence_digest": checksums == sorted(args.evidence_checksum),
        "meeting_recovery_recorded": bool(recovery) and recovery.get("submitted_revision") == args.expected_revision,
        "meeting_dispatch_recorded": bool(dispatch) and dispatch.get("status") == "recorded",
        "historical_rejection_retained": bool(history),
    }
    return {"mode": "probe", "ok": all(checks.values()), "checks": checks,
            "ticket": {k: ticket.get(k) for k in ("ticket_id", "state", "revision", "reviewed_at")},
            "review_decision": {k: decision.get(k) for k in
                                ("decision", "review_source", "reviewed_by", "submission_revision", "reviewed_at")},
            "evidence_checksums": checksums, "recovery": recovery,
            "dispatch_status": (dispatch or {}).get("status")}


def run(argv: Sequence[str] | None = None, *, store: Any = None, provider: Any = None,
        transport: Any = None, store_path: Any = None) -> tuple[int, dict[str, Any]]:
    args = _parser().parse_args(argv)
    if store is None or provider is None:
        from services.consultation.workflow_executor import ExecutorConfig, _HttpMeetingStoreProxy
        config = ExecutorConfig.from_env()
        if config.tenant_id != args.tenant:
            return 2, {"error": "executor_tenant_mismatch"}
        store = store or _HttpMeetingStoreProxy(config, args.meeting, f"trace-{args.meeting}")
        provider = provider or ProviderReplayReader(
            endpoint=config.provider_url, bearer_token=config.provider_token,
            service_actor=config.provider_service_actor, timeout_seconds=config.timeout_seconds)
    if args.mode == "probe":
        result = probe(args, store=store, transport=transport)
        return (0 if result["ok"] else 1), result
    try:
        contribution, source = provider.read_completed(
            tenant_id=args.tenant, request_id=args.meeting, participant_scope=f"{args.chair}:synthesis")
        result = recover_filtered_chair_review(
            store=store, tenant_id=args.tenant, meeting_id=args.meeting, ticket_id=args.ticket,
            chair_persona_id=args.chair, expected_revision=args.expected_revision,
            expected_checksums=args.evidence_checksum, contribution=contribution, source=source,
            apply=args.mode == "apply", transport=transport, store_path=store_path)
    except ReviewRecoveryRefused as exc:
        return 3, {"mode": args.mode, "refused": str(exc)}
    except (ContributionBlocked, ContributionProviderError) as exc:
        return 3, {"mode": args.mode, "refused": "provider_replay_unavailable:" + str(exc)}
    if args.mode == "apply" and (result.get("dispatch") or {}).get("status") != "recorded":
        return 4, result
    return 0, result


def main(argv: Sequence[str] | None = None) -> int:
    code, result = run(argv)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
