"""Library + idempotency persistence core, mixed into ``TradingRoomStore``.

Atomicity model (SD_FREEZE_LIBRARY_PERSISTENCE §1.1):

* ``TradingRoomStore`` (memory) runs every commit inside ``_atomic()``: an
  ``RLock`` plus a copy-on-write snapshot that is restored on any exception.
* ``PostgresTradingRoomStore`` runs every mutator through ``_call`` which holds
  ``SELECT ... FOR UPDATE`` on the state rows and only commits the JSONB write
  if the call returns, so the same method bodies are one ACID transaction.

Every public ``commit_*`` / ``library_*`` method here is registered as a
mutator/reader on the Postgres adapter, so workspace + version + proposal +
decision + Library + audit + idempotency receipt commit together or not at all.
"""
from __future__ import annotations

import copy
import itertools
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import library_budgets as B
from .library_models import (
    WORKSPACE_NONE_ETAG,
    AtomicCommitResult,
    IdempotencyContext,
    IdempotencyPayloadMismatchError,
    LibraryError,
    WorkspaceCasConflictError,
    json_bytes,
    quota_error,
)

LIBRARY_ATTRS = (
    "_lib_assets",
    "_lib_revisions",
    "_lib_releases",
    "_lib_grants",
    "_lib_collections",
    "_lib_installations",
    "_lib_search",
    "_lib_audit",
    "_lib_quota",
    "_lib_receipts",
)

# Methods that touch the Library state row (loaded/locked by the Postgres adapter).
LIBRARY_MUTATORS = frozenset({
    "library_commit",
    "commit_library_workspace_operation",
    "library_cleanup",
})
LIBRARY_READERS = frozenset({"library_read"})
# Operations that only touch the library-v1 row (never lock/write trading-room-v1).
LIBRARY_ONLY_METHODS = frozenset({"library_commit", "library_cleanup", "library_read"})


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(ts: str) -> str:
    """Normalize any ISO timestamp to second-precision UTC ``Z`` form."""
    parsed = _parse(ts)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return _iso(parsed)


class LibraryOpResult:
    """Return value of a ``library_commit`` closure."""

    def __init__(
        self,
        *,
        status: int = 200,
        etag: Optional[str] = None,
        body: Optional[Dict[str, Any]] = None,
        ref: Optional[Dict[str, Any]] = None,
        audit: Optional[Dict[str, Any]] = None,
        outcome: str = "succeeded",
    ) -> None:
        self.status = status
        self.etag = etag
        self.body = body or {}
        self.ref = ref or {}
        self.audit = audit or {}
        self.outcome = outcome


PREVIEW_SOURCE_KIND = "library_install"


def is_library_preview_record(rec: Dict[str, Any]) -> bool:
    return (rec.get("proposal") or {}).get("sourceKind") == PREVIEW_SOURCE_KIND


class LibraryPreviewView:
    """Dict-like view of Library install previews stored as canonical Workspace proposals.

    ``libprev_*`` objects are ``TradingRoomWorkspaceProposal`` envelopes (``sourceKind=library_install``) in
    ``_workspace_proposals`` (SD_FREEZE_LIBRARY_PERSISTENCE §2.1: no second preview authority). The Library preview
    row is the bounded ``generation_meta.library_preview`` record; ``proposal.status`` mirrors its lifecycle.
    """

    _STATUS = {"preview": "preview", "applied": "accepted", "consumed": "accepted", "expired": "cancelled"}

    def __init__(self, store: Any) -> None:
        self._store = store

    def _recs(self) -> Dict[str, Dict[str, Any]]:
        return self._store._workspace_proposals

    def __getitem__(self, key: str) -> Dict[str, Any]:
        rec = self._recs().get(key)
        if rec is None or not is_library_preview_record(rec):
            raise KeyError(key)
        return rec["generation_meta"]["library_preview"]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        rec = self._recs().get(key)  # type: ignore[arg-type]
        return rec is not None and is_library_preview_record(rec)

    def __setitem__(self, key: str, row: Dict[str, Any]) -> None:
        self._recs()[key] = {
            "tenant_id": row["tenant_id"],
            "user_id": row["user_id"],
            "proposal": {
                "proposalId": key, "strategyId": f"library:{row.get('release_id')}", "strategyVersion": "library",
                "generatedAt": row.get("created_at"), "status": self._STATUS.get(row.get("status"), "preview"),
                "views": [], "rationale": "Library install preview", "dataAvailability": {}, "warnings": [],
                "personalizationApplied": {}, "sourceKind": PREVIEW_SOURCE_KIND, "workspaceId": row.get("workspace_id"),
                "expiresAt": row.get("expires_at"),
            },
            "generation_meta": {"workspaceId": row.get("workspace_id"), "library_preview": row},
        }

    def __delitem__(self, key: str) -> None:
        if key not in self:
            raise KeyError(key)
        del self._recs()[key]

    def pop(self, key: str, default: Any = None) -> Any:
        row = self.get(key)
        if row is None:
            return default
        del self[key]
        return row

    def keys(self) -> List[str]:
        return [k for k, r in self._recs().items() if is_library_preview_record(r)]

    def values(self) -> List[Dict[str, Any]]:
        return [self[k] for k in self.keys()]

    def items(self) -> List[Tuple[str, Dict[str, Any]]]:
        return [(k, self[k]) for k in self.keys()]

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self.keys())

    def sync_status(self) -> None:
        """Mirror each preview row's lifecycle onto its canonical proposal status."""
        for key in self.keys():
            rec = self._recs()[key]
            rec["proposal"]["status"] = self._STATUS.get(rec["generation_meta"]["library_preview"].get("status"), "preview")


class LibraryStoreMixin:
    # Backends whose physical layout cannot hold the full business cap set this (bytes);
    # the effective tenant cap is then min(business cap, ceiling) so admission fails closed.
    LIBRARY_PHYSICAL_CEILING_BYTES: Optional[int] = None

    def effective_tenant_cap_bytes(self) -> int:
        ceiling = self.LIBRARY_PHYSICAL_CEILING_BYTES
        cap = B.LIBRARY_TENANT_AGGREGATE_CAP_BYTES
        return cap if ceiling is None else min(cap, ceiling)

    # ------------------------------------------------------------------
    # state
    # ------------------------------------------------------------------

    def _init_library_state(self) -> None:
        self._lib_assets: Dict[str, Dict[str, Any]] = {}
        self._lib_revisions: Dict[str, Dict[str, Any]] = {}
        self._lib_releases: Dict[str, Dict[str, Any]] = {}
        self._lib_grants: Dict[str, Dict[str, Any]] = {}
        self._lib_collections: Dict[str, Dict[str, Any]] = {}
        self._lib_installations: Dict[str, Dict[str, Any]] = {}
        self._lib_search: Dict[str, Dict[str, Any]] = {}
        self._lib_audit: List[Dict[str, Any]] = []
        self._lib_quota: Dict[str, Dict[str, Any]] = {}
        self._idempotency_receipts: Dict[str, Dict[str, Any]] = {}
        self._lib_receipts: Dict[str, Dict[str, Any]] = {}
        self._library_only = False
        self._atomic_lock = threading.RLock()

    @property
    def assets(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_assets

    @property
    def revisions(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_revisions

    @property
    def releases(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_releases

    @property
    def grants(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_grants

    @property
    def collections(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_collections

    @property
    def installations(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_installations

    @property
    def previews(self) -> "LibraryPreviewView":
        """Library install previews live as canonical Workspace proposals (``sourceKind=library_install``)."""
        return LibraryPreviewView(self)

    @property
    def search_rows(self) -> Dict[str, Dict[str, Any]]:
        return self._lib_search

    # ------------------------------------------------------------------
    # atomic section
    # ------------------------------------------------------------------

    def _snapshot_attrs(self) -> Tuple[str, ...]:
        skip = {"_atomic_lock", "_db_transaction_scoped"}
        return tuple(
            k for k, v in self.__dict__.items()
            if k.startswith("_") and k not in skip and isinstance(v, (dict, list))
        )

    @contextmanager
    def _atomic(self) -> Iterator[None]:
        """Serialize writers and restore a pre-image if the section raises.

        A request-scoped working copy created by the Postgres adapter is
        rolled back by its DB transaction, so the snapshot is skipped there.
        """
        with self._atomic_lock:
            if self.__dict__.get("_db_transaction_scoped", False):
                yield
                return
            snapshot = {a: copy.deepcopy(getattr(self, a)) for a in self._snapshot_attrs()}
            try:
                yield
            except BaseException:
                for attr, value in snapshot.items():
                    setattr(self, attr, value)
                raise

    # ------------------------------------------------------------------
    # idempotency receipts (doc 07 §4 gap 3)
    # ------------------------------------------------------------------

    @property
    def _rcpt(self) -> Dict[str, Dict[str, Any]]:
        """Receipt table for the current commit: Library-only ops live in library-v1, workspace ops in trading-room-v1."""
        return self._lib_receipts if self._library_only else self._idempotency_receipts

    @staticmethod
    def _receipt_key(tenant_id: str, user_id: str, ctx: IdempotencyContext) -> str:
        return "|".join((tenant_id, user_id, ctx.operation_id, ctx.resource_scope_id, ctx.idempotency_key))

    def _purge_expired_receipts(self, now: str) -> None:
        for table in (self._lib_receipts, self._idempotency_receipts):
            stale = [
                key for key, row in table.items()
                if row.get("state") == "completed" and str(row.get("expires_at") or "") <= now
            ]
            for key in stale:
                del table[key]

    def idempotency_replay(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], now: str
    ) -> Optional[AtomicCommitResult]:
        if ctx is None:
            return None
        now = _norm(now)
        key = self._receipt_key(tenant_id, user_id, ctx)
        row = self._rcpt.get(key)
        if row is None:
            return None
        if row.get("state") == "completed" and str(row.get("expires_at") or "") <= now:
            del self._rcpt[key]
            return None
        if row["request_sha256"] != ctx.request_sha256:
            raise IdempotencyPayloadMismatchError(
                operation_id=ctx.operation_id, idempotency_key=ctx.idempotency_key
            )
        body = row["response_body"]
        if isinstance(body, dict) and body.get("__lazy_receipt_payload__"):
            loader = getattr(self, "_receipt_payload_loader", None)
            if loader is None:
                raise RuntimeError("immutable receipt payload cannot be resolved without a loader")
            body = loader(key)
        return AtomicCommitResult(
            replayed=True,
            status_code=int(row["response_status"]),
            etag=row.get("response_etag"),
            response_body=copy.deepcopy(body),
        )

    def _record_receipt(
        self,
        tenant_id: str,
        user_id: str,
        ctx: Optional[IdempotencyContext],
        *,
        status: int,
        etag: Optional[str],
        body: Dict[str, Any],
        ref: Dict[str, Any],
        now: str,
    ) -> None:
        if ctx is None:
            return
        self._purge_expired_receipts(now)
        retained = sum(
            1
            for key in self._rcpt
            if key.startswith(f"{tenant_id}|{user_id}|")
        )
        if retained >= B.IDEMPOTENCY_MAX_RETAINED_PER_USER:
            raise quota_error("library_quota_reached", "Idempotency receipt quota reached")
        # Exact immutable response (SD §1.6): never a truncation stub. Bodies above the inline budget are
        # persisted by the Postgres codec as one immutable payload artifact; this cap fails admission pre-commit.
        stored = body
        if json_bytes(body) > B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES:
            raise LibraryError(
                413, "REQUEST_TOO_LARGE", "idempotency_response_too_large",
                f"Response exceeds the {B.IDEMPOTENCY_MAX_REPLAY_PAYLOAD_BYTES}-byte immutable replay payload cap",
            )
        self._rcpt[self._receipt_key(tenant_id, user_id, ctx)] = {
            "request_sha256": ctx.request_sha256,
            "state": "completed",
            "response_status": status,
            "response_etag": etag,
            "response_body": copy.deepcopy(stored),
            "created_at": now,
            "expires_at": _iso(_parse(now) + timedelta(seconds=B.IDEMPOTENCY_TTL_SECONDS)),
        }

    def record_idempotency_receipt(
        self, tenant_id: str, user_id: str, ctx: Optional[IdempotencyContext], *, status: int,
        etag: Optional[str], body: Dict[str, Any], ref: Dict[str, Any], now: str,
    ) -> None:
        """Record a completed receipt for a mutation that is not a Workspace CAS commit (shared receipt relation)."""
        with self._atomic():
            self._record_receipt(tenant_id, user_id, ctx, status=status, etag=etag, body=body, ref=ref, now=_norm(now))

    # ------------------------------------------------------------------
    # unit of work (request scoped)
    # ------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One atomic section spanning several store calls (memory double: RLock + rollback snapshot)."""
        with self._atomic():
            yield

    def lock_idempotency(
        self, tenant_id: str, user_id: str, operation_id: str, resource_scope_id: str, idempotency_key: str
    ) -> None:
        """Serialize same-key writers. Memory: the transaction RLock already serializes."""
        return None

    def idempotency_receipt_count(self, tenant_id: str, user_id: str) -> int:
        return sum(1 for key in self._rcpt if key.startswith(f"{tenant_id}|{user_id}|"))

    # ------------------------------------------------------------------
    # quota / budgets (doc 06 §10)
    # ------------------------------------------------------------------

    def _quota_row(self, scope_key: str, tenant_id: str, user_id: Optional[str], day: str) -> Dict[str, Any]:
        row = self._lib_quota.get(scope_key)
        if row is None:
            row = {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "utc_day": day,
                "daily_mutations_count": 0,
                "daily_payload_writes_count": 0,
            }
            self._lib_quota[scope_key] = row
        if row["utc_day"] != day:
            row["utc_day"] = day
            row["daily_mutations_count"] = 0
            row["daily_payload_writes_count"] = 0
        return row

    @staticmethod
    def _receipt_bytes(r: Dict[str, Any]) -> int:
        body = r.get("response_body") or {}
        if body.get("__lazy_receipt_payload__"):
            return json_bytes(r) + int(body.get("payload_bytes") or 0)
        return json_bytes(r)

    def user_retained_payload_bytes(self, tenant_id: str, user_id: str) -> int:
        """Revision payloads plus the user's idempotency receipts/replay payloads (32 MiB/user cap)."""
        total = sum(
            int(r["payload_bytes"])
            for r in self._lib_revisions.values()
            if r["tenant_id"] == tenant_id and r["owner_user_id"] == user_id
        )
        prefix = f"{tenant_id}|{user_id}|"
        merged = dict(self._idempotency_receipts) if not self._library_only else {}
        merged.update(self._lib_receipts)
        return total + sum(self._receipt_bytes(r) for k, r in merged.items() if k.startswith(prefix))

    def tenant_retained_bytes(self, tenant_id: str) -> int:
        total = sum(int(r["payload_bytes"]) for r in self._lib_revisions.values() if r["tenant_id"] == tenant_id)
        total += sum(int(r.get("listing_bytes") or 0) for r in self._lib_releases.values() if r["tenant_id"] == tenant_id)
        total += sum(int(a.get("metadata_bytes") or 0) for a in self._lib_assets.values() if a["tenant_id"] == tenant_id)
        total += sum(
            int(c.get("record_bytes") or 0) for c in self._lib_collections.values() if c["tenant_id"] == tenant_id
        )
        total += sum(
            int(i.get("record_bytes") or 0) for i in self._lib_installations.values() if i["tenant_id"] == tenant_id
        )
        total += sum(json_bytes(r["projection_json"]) for r in self._lib_search.values() if r["tenant_id"] == tenant_id)
        total += sum(json_bytes(r) for r in self.previews.values() if r.get("tenant_id") == tenant_id)
        total += sum(json_bytes(r) for r in self._lib_grants.values() if r.get("tenant_id") == tenant_id)
        total += sum(json_bytes(r) for r in self._lib_audit if r.get("tenant_id") == tenant_id)
        prefix = f"{tenant_id}|"
        merged_receipts = dict(self._idempotency_receipts) if not self._library_only else {}
        merged_receipts.update(self._lib_receipts)
        total += sum(
            json_bytes(r) + int((r.get("response_body") or {}).get("payload_bytes") or 0)
            if (r.get("response_body") or {}).get("__lazy_receipt_payload__") else json_bytes(r)
            for k, r in merged_receipts.items() if k.startswith(prefix)
        )
        return total

    def tenant_release_count(self, tenant_id: str) -> int:
        return sum(1 for r in self._lib_releases.values() if r["tenant_id"] == tenant_id)

    def admit_payload_bytes(
        self, tenant_id: str, user_id: str, add_bytes: int, *, now: str, replacing_bytes: int = 0
    ) -> None:
        """Raise 429 unless ``add_bytes`` fits the 32 MiB/user and 64 GiB tenant caps."""
        if add_bytes <= 0:
            return
        user_over = (
            self.user_retained_payload_bytes(tenant_id, user_id) - replacing_bytes + add_bytes
            > B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER
        )
        if user_over:
            # quota-triggered cleanup pass (never prunes referenced/current rows)
            self._prune(now, tenant_id=tenant_id, user_id=user_id)
            if (
                self.user_retained_payload_bytes(tenant_id, user_id) - replacing_bytes + add_bytes
                > B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER
            ):
                raise quota_error("library_quota_reached", "Library payload quota (32 MiB per user) reached")
        if self.tenant_retained_bytes(tenant_id) + add_bytes > self.effective_tenant_cap_bytes():
            raise quota_error("library_quota_reached", "Library tenant aggregate storage cap reached")

    def _admit_mutation(
        self,
        tenant_id: str,
        user_id: str,
        *,
        now: str,
        payload_write: bool,
        metadata_bytes: int,
    ) -> None:
        if metadata_bytes > B.LIBRARY_MAX_METADATA_BYTES_PER_OP:
            raise LibraryError(
                413, "REQUEST_TOO_LARGE", "library_metadata_too_large",
                f"Library metadata exceeds {B.LIBRARY_MAX_METADATA_BYTES_PER_OP} bytes per operation",
            )
        day = now[:10]
        marker_key = f"cleanup:daily:{tenant_id}"  # per-tenant: hydration is tenant-scoped
        marker = self._lib_quota.get(marker_key)
        if marker is None or marker.get("utc_day") != day:
            self._prune(now)  # daily cleanup pass; no extra scheduler
            self._lib_quota[marker_key] = {"utc_day": day, "tenant_id": tenant_id, "user_id": None}
        user_row = self._quota_row(f"user:{tenant_id}:{user_id}", tenant_id, user_id, day)
        self._quota_row(f"tenant:{tenant_id}", tenant_id, None, day)
        if user_row["daily_mutations_count"] >= B.LIBRARY_DAILY_MUTATIONS_PER_USER:
            raise quota_error("library_daily_quota_exceeded", "Daily Library mutation quota reached")
        if payload_write and user_row["daily_payload_writes_count"] >= B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER:
            raise quota_error("library_daily_quota_exceeded", "Daily Library payload-write quota reached")
        user_row["daily_mutations_count"] += 1
        if payload_write:
            user_row["daily_payload_writes_count"] += 1

    def library_quota_snapshot(self, tenant_id: str, user_id: str, now: str) -> Dict[str, Any]:
        day = now[:10]
        row = self._lib_quota.get(f"user:{tenant_id}:{user_id}") or {}
        same_day = row.get("utc_day") == day
        return {
            "dailyMutations": int(row.get("daily_mutations_count", 0)) if same_day else 0,
            "dailyMutationLimit": B.LIBRARY_DAILY_MUTATIONS_PER_USER,
            "dailyPayloadWrites": int(row.get("daily_payload_writes_count", 0)) if same_day else 0,
            "dailyPayloadWriteLimit": B.LIBRARY_DAILY_PAYLOAD_WRITES_PER_USER,
            "retainedPayloadBytes": self.user_retained_payload_bytes(tenant_id, user_id),
            "retainedPayloadLimitBytes": B.LIBRARY_MAX_RETAINED_PAYLOAD_BYTES_PER_USER,
            "tenantRetainedBytes": self.tenant_retained_bytes(tenant_id),
            "tenantCapBytes": self.effective_tenant_cap_bytes(),
            "tenantReleaseCount": self.tenant_release_count(tenant_id),
            "tenantReleaseLimit": B.LIBRARY_MAX_TENANT_RELEASES,
        }

    # ------------------------------------------------------------------
    # cleanup (daily + quota-triggered; no new scheduler)
    # ------------------------------------------------------------------

    def _referenced_revision_ids(self) -> set:
        ref = {r["revision_id"] for r in self._lib_releases.values()}
        ref |= {i["installed_revision_id"] for i in self._lib_installations.values()}
        ref |= {a["current_draft_revision_id"] for a in self._lib_assets.values() if a.get("current_draft_revision_id")}
        return ref

    def _prune(self, now: str, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, int]:
        removed = {"revisions": 0, "releases": 0, "audit": 0, "receipts": 0}
        now_dt = _parse(now)
        referenced = self._referenced_revision_ids()
        for rev_id, rev in list(self._lib_revisions.items()):
            if tenant_id and rev["tenant_id"] != tenant_id:
                continue
            if user_id and rev["owner_user_id"] != user_id:
                continue
            if rev_id in referenced:
                continue
            after = rev.get("prunable_after")
            if after and _parse(after) <= now_dt:
                del self._lib_revisions[rev_id]
                removed["revisions"] += 1
        installed_release_ids = {
            i["release_id"] for i in self._lib_installations.values() if i["status"] in ("active", "revoked_blocked")
        }
        for rel_id, rel in list(self._lib_releases.items()):
            if tenant_id and rel["tenant_id"] != tenant_id:
                continue
            if rel["publication_state"] == "revoked":
                continue  # permanent safety tombstone
            after = rel.get("retired_prunable_after")
            if after and _parse(after) <= now_dt and rel_id not in installed_release_ids:
                if any(i["release_id"] == rel_id for i in self._lib_installations.values()):
                    continue
                del self._lib_releases[rel_id]
                removed["releases"] += 1
        removed["previews"] = removed["grants"] = removed["installations"] = 0
        for pid, prev in list(self.previews.items()):
            if tenant_id and prev.get("tenant_id") != tenant_id:
                continue
            exp = prev.get("expires_at")
            if not exp or _parse(exp) <= now_dt:
                del self.previews[pid]
                removed["previews"] += 1
        grant_cut = now_dt - timedelta(seconds=B.REVOKED_GRANT_PRUNE_SECONDS)
        for gid, grant in list(self._lib_grants.items()):
            if tenant_id and grant.get("tenant_id") != tenant_id:
                continue
            if grant.get("revoked_at") and _parse(grant["revoked_at"]) <= grant_cut:
                del self._lib_grants[gid]
                removed["grants"] += 1
        ins_cut = now_dt - timedelta(seconds=B.INSTALLATION_RETIRED_PRUNE_SECONDS)
        rollback_targets = {
            i.get("previous_installation_id") for i in self._lib_installations.values()
            if i["status"] in ("active", "revoked_blocked") and i.get("previous_installation_id")
        }
        pending_targets = {p.get("installation_id") for p in self.previews.values() if p.get("installation_id")}
        for iid, ins in list(self._lib_installations.items()):
            if tenant_id and ins["tenant_id"] != tenant_id:
                continue
            if ins["status"] not in ("uninstalled", "upgraded", "rolled_back", "retired"):
                continue
            if iid in rollback_targets or iid in pending_targets:
                continue
            if _parse(ins.get("uninstalled_at") or ins.get("updated_at") or now) <= ins_cut:
                del self._lib_installations[iid]
                removed["installations"] += 1
        before = len(self._lib_audit)
        self._lib_audit = [a for a in self._lib_audit if str(a.get("expires_at") or "") > now]
        removed["audit"] = before - len(self._lib_audit)
        before_r = len(set(self._lib_receipts) | set(self._idempotency_receipts))
        self._purge_expired_receipts(now)
        removed["receipts"] = before_r - len(set(self._lib_receipts) | set(self._idempotency_receipts))
        return removed

    def library_cleanup(self, *, now: str, tenant_id: Optional[str] = None, workspace_scope: bool = True) -> Dict[str, int]:
        with self._atomic(), self._library_only_scope():
            removed = self._prune(_norm(now), tenant_id=tenant_id)
            self.previews.sync_status()
            return removed

    # ------------------------------------------------------------------
    # generic atomic Library commit
    # ------------------------------------------------------------------

    def library_commit(
        self,
        *,
        tenant_id: str,
        user_id: str,
        operation_id: str,
        operation_type: str,
        now: str,
        correlation_id: str,
        idempotency: Optional[IdempotencyContext],
        fn: Callable[["LibraryStoreMixin"], LibraryOpResult],
        payload_write: bool = False,
        metadata_bytes: int = 0,
        workspace_scope: bool = False,
    ) -> AtomicCommitResult:
        """Replay-or-run ``fn`` atomically with quota, audit and receipt.

        ``workspace_scope=True`` marks operations that also write Workspace-owned records (install previews are
        canonical Workspace proposals); the Postgres adapter then also locks/loads the Workspace state.
        """
        now = _norm(now)
        with self._atomic(), self._library_only_scope():
            replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
            if replay is not None:
                return replay
            self._admit_mutation(
                tenant_id, user_id, now=now, payload_write=payload_write, metadata_bytes=metadata_bytes
            )
            result = fn(self)
            self.previews.sync_status()
            self._append_audit(
                tenant_id=tenant_id,
                actor=user_id,
                operation_id=operation_id,
                operation_type=operation_type,
                correlation_id=correlation_id,
                now=now,
                outcome=result.outcome,
                fields=result.audit,
            )
            self._record_receipt(
                tenant_id, user_id, idempotency,
                status=result.status, etag=result.etag, body=result.body, ref=result.ref, now=now,
            )
            return AtomicCommitResult(
                replayed=False,
                status_code=result.status,
                etag=result.etag,
                response_body=copy.deepcopy(result.body),
            )

    @contextmanager
    def _library_only_scope(self) -> Iterator[None]:
        prev, self._library_only = self._library_only, True
        try:
            yield
        finally:
            self._library_only = prev

    def library_read(
        self, fn: Callable[["LibraryStoreMixin"], Any], *, tenant_id: Optional[str] = None,
        workspace_scope: bool = False,
    ) -> Any:
        return fn(self)

    def _append_audit(
        self,
        *,
        tenant_id: str,
        actor: str,
        operation_id: str,
        operation_type: str,
        correlation_id: str,
        now: str,
        outcome: str,
        fields: Dict[str, Any],
    ) -> None:
        import uuid

        summary = copy.deepcopy(fields.get("summary") or {})
        while json_bytes(summary) > 1536 and summary:
            summary.popitem()
        self._lib_audit.append({
            "audit_id": f"libaud_{uuid.uuid4().hex[:12]}",
            "tenant_id": tenant_id,
            "actor_user_id": actor,
            "correlation_id": correlation_id,
            "operation_id": operation_id,
            "operation_type": operation_type,
            "asset_id": fields.get("asset_id"),
            "release_id": fields.get("release_id"),
            "revision_id": fields.get("revision_id"),
            "installation_id": fields.get("installation_id"),
            "workspace_id": fields.get("workspace_id"),
            "workspace_version_id": fields.get("workspace_version_id"),
            "outcome": outcome,
            "error_category": fields.get("error_category"),
            "metadata_bytes_delta": int(fields.get("metadata_bytes_delta") or 0),
            "payload_bytes_delta": int(fields.get("payload_bytes_delta") or 0),
            "summary_json": summary,
            "created_at": now,
            "expires_at": _iso(_parse(now) + timedelta(seconds=B.AUDIT_RETENTION_SECONDS)),
        })

    def list_library_audit(self, tenant_id: str, *, asset_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return [
            copy.deepcopy(a)
            for a in self._lib_audit
            if a["tenant_id"] == tenant_id and (asset_id is None or a.get("asset_id") == asset_id)
        ]

    # ------------------------------------------------------------------
    # workspace atomic CAS (doc 07 §4 gaps 1, 2, 4)
    # ------------------------------------------------------------------

    def _cas_workspace(
        self,
        *,
        workspace: Dict[str, Any],
        tenant_id: str,
        user_id: str,
        expected_etag: Optional[str],
        create_if_absent: bool,
        etag_of: Callable[[Dict[str, Any]], str],
    ) -> None:
        """Verify If-Match against the *stored* workspace; raises on mismatch."""
        workspace_id = str(workspace["id"])
        existing = self._workspaces.get(workspace_id)
        if create_if_absent:
            if expected_etag != WORKSPACE_NONE_ETAG:
                raise WorkspaceCasConflictError(
                    "workspace_etag_mismatch", current_etag=WORKSPACE_NONE_ETAG, current_version=0
                )
            strategy_id = str(workspace.get("strategyId") or "")
            clash = existing
            if clash is None:
                for rec in self._workspaces.values():
                    ws = rec.get("workspace") or {}
                    if (
                        rec.get("tenant_id") == tenant_id
                        and rec.get("user_id") == user_id
                        and str(ws.get("strategyId") or "") == strategy_id
                    ):
                        clash = rec
                        break
            if clash is not None:
                cws = clash.get("workspace") or {}
                raise WorkspaceCasConflictError(
                    "workspace_already_exists",
                    current_etag=etag_of(cws),
                    current_version=int(cws.get("dashboardVersion") or 0),
                    current_workspace_id=str(cws.get("id") or ""),
                )
            return
        if existing is None or existing.get("tenant_id") != tenant_id or existing.get("user_id") != user_id:
            raise WorkspaceCasConflictError(
                "workspace_not_found", current_etag=None, current_version=None, current_workspace_id=workspace_id
            )
        current = existing["workspace"]
        current_etag = etag_of(current)
        if not expected_etag or expected_etag != current_etag:
            raise WorkspaceCasConflictError(
                "workspace_etag_mismatch",
                current_etag=current_etag,
                current_version=int(current.get("dashboardVersion") or 0),
                current_workspace_id=workspace_id,
            )

    def _apply_workspace_commit(
        self,
        *,
        workspace: Dict[str, Any],
        tenant_id: str,
        user_id: str,
        version_kwargs: Dict[str, Any],
        proposal_update: Optional[Dict[str, Any]],
        decision_entry: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        self.upsert_workspace(workspace, tenant_id=tenant_id, user_id=user_id)
        version = self.record_workspace_version(
            workspace, tenant_id=tenant_id, user_id=user_id, **version_kwargs
        )
        if proposal_update:
            kind = proposal_update["kind"]
            if kind == "workspace_proposal":
                self.upsert_workspace_proposal(
                    proposal_update["proposal"],
                    tenant_id=tenant_id,
                    user_id=user_id,
                    generation_meta=proposal_update.get("meta"),
                )
            else:
                self.upsert_widget_revision_proposal(
                    proposal_update["proposal"],
                    tenant_id=tenant_id,
                    user_id=user_id,
                    trigger_meta=proposal_update.get("meta"),
                )
        if decision_entry:
            entry = {**decision_entry, "versionId": version["id"]}
            self.record_workspace_revision_decision(
                str(workspace["id"]), entry, tenant_id=tenant_id, user_id=user_id
            )
        return version

    def _assert_proposal_pending(self, proposal_update: Optional[Dict[str, Any]], workspace: Dict[str, Any]) -> None:
        """Re-verify, inside the commit lock, that the proposal being accepted is still ``preview``."""
        if not proposal_update:
            return
        new = proposal_update["proposal"]
        if new.get("status") == "preview":
            return  # not an accept/reject transition
        is_workspace = proposal_update["kind"] == "workspace_proposal"
        # WorkspaceProposal uses ``proposalId``; WidgetRevisionProposal uses ``id``.
        pid = str((new.get("proposalId") or new.get("id")) if is_workspace else (new.get("id") or new.get("proposalId")) or "")
        if not pid:
            raise WorkspaceCasConflictError(
                "proposal_not_pending", current_etag=None, current_version=None,
                current_workspace_id=str(workspace.get("id") or "") or None)
        rec = self.get_workspace_proposal_record(pid) if is_workspace else self.get_widget_revision_proposal_record(pid)
        if rec is None or (rec.get("proposal") or {}).get("status") != "preview":
            raise WorkspaceCasConflictError(
                "proposal_not_pending", current_etag=None, current_version=None,
                current_workspace_id=str(workspace.get("id") or "") or None)

    def commit_workspace_mutation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        workspace: Dict[str, Any],
        expected_etag: Optional[str],
        create_if_absent: bool,
        etag_of: Callable[[Dict[str, Any]], str],
        version_kwargs: Dict[str, Any],
        proposal_update: Optional[Dict[str, Any]] = None,
        decision_entry: Optional[Dict[str, Any]] = None,
        idempotency: Optional[IdempotencyContext] = None,
        receipt_extra: Optional[Dict[str, Any]] = None,
        now: str,
    ) -> AtomicCommitResult:
        """CAS + workspace + version + proposal + decision + receipt in ONE commit."""
        now = _norm(now)
        with self._atomic():
            replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
            if replay is not None:
                return replay
            self._cas_workspace(
                workspace=workspace,
                tenant_id=tenant_id,
                user_id=user_id,
                expected_etag=expected_etag,
                create_if_absent=create_if_absent,
                etag_of=etag_of,
            )
            self._assert_proposal_pending(proposal_update, workspace)
            version = self._apply_workspace_commit(
                workspace=workspace,
                tenant_id=tenant_id,
                user_id=user_id,
                version_kwargs=version_kwargs,
                proposal_update=proposal_update,
                decision_entry=decision_entry,
            )
            etag = etag_of(workspace)
            body = {
                "workspaceId": workspace["id"],
                "versionId": version["id"],
                "dashboardVersion": workspace.get("dashboardVersion"),
                "etag": etag,
                # exact immutable response state (SD §1.6): replay after a later mutation returns THIS body/ETag
                "workspaceSnapshot": copy.deepcopy(workspace),
                "versionSnapshot": copy.deepcopy(version),
                **(receipt_extra or {}),
            }
            self._record_receipt(
                tenant_id, user_id, idempotency,
                status=200, etag=etag, body=body,
                ref={"workspaceId": workspace["id"], "versionId": version["id"]}, now=now,
            )
            return AtomicCommitResult(
                replayed=False,
                status_code=200,
                etag=etag,
                response_body=body,
                workspace=copy.deepcopy(workspace),
                version=copy.deepcopy(version),
            )

    def commit_library_workspace_operation(
        self,
        *,
        tenant_id: str,
        user_id: str,
        operation_id: str,
        operation_type: str,
        now: str,
        correlation_id: str,
        idempotency: Optional[IdempotencyContext],
        workspace_id: str,
        expected_etag: Optional[str],
        etag_of: Callable[[Dict[str, Any]], str],
        build_fn: Callable[["LibraryStoreMixin", Dict[str, Any]], Dict[str, Any]],
    ) -> AtomicCommitResult:
        """Library checks + workspace CAS/version/decision + installation + audit + receipt.

        ``build_fn(tx, current_workspace)`` runs inside the lock against the
        freshly loaded workspace and returns a dict with ``workspace``,
        ``version_kwargs``, ``decision_entry`` and ``audit`` plus optional
        ``body``/``ref``.  Any exception (revoked release, CAS miss, quota)
        rolls the whole commit back and leaves the workspace untouched.
        """
        now = _norm(now)
        with self._atomic():
            replay = self.idempotency_replay(tenant_id, user_id, idempotency, now)
            if replay is not None:
                return replay
            record = self._workspaces.get(workspace_id)
            if record is None or record.get("tenant_id") != tenant_id or record.get("user_id") != user_id:
                raise WorkspaceCasConflictError(
                    "workspace_not_found", current_etag=None, current_version=None,
                    current_workspace_id=workspace_id,
                )
            current = copy.deepcopy(record["workspace"])
            current_etag = etag_of(current)
            if not expected_etag or expected_etag != current_etag:
                raise WorkspaceCasConflictError(
                    "workspace_etag_mismatch",
                    current_etag=current_etag,
                    current_version=int(current.get("dashboardVersion") or 0),
                    current_workspace_id=workspace_id,
                )
            self._admit_mutation(tenant_id, user_id, now=now, payload_write=False, metadata_bytes=0)
            built = build_fn(self, current)
            workspace = built["workspace"]
            version = self._apply_workspace_commit(
                workspace=workspace,
                tenant_id=tenant_id,
                user_id=user_id,
                version_kwargs=built["version_kwargs"],
                proposal_update=None,
                decision_entry=built.get("decision_entry"),
            )
            etag = etag_of(workspace)
            audit = {**(built.get("audit") or {}), "workspace_id": workspace["id"], "workspace_version_id": version["id"]}
            self._append_audit(
                tenant_id=tenant_id, actor=user_id, operation_id=operation_id,
                operation_type=operation_type, correlation_id=correlation_id, now=now,
                outcome="succeeded", fields=audit,
            )
            body = {
                "workspaceId": workspace["id"],
                "versionId": version["id"],
                "dashboardVersion": workspace.get("dashboardVersion"),
                "etag": etag,
                **(built.get("body") or {}),
                # immutable exact-response snapshot: replay never re-reads live Workspace/installation objects
                "workspace": copy.deepcopy(workspace),
                "version": copy.deepcopy(version),
                "installation": copy.deepcopy(built.get("installation")),
            }
            self.previews.sync_status()
            self._record_receipt(
                tenant_id, user_id, idempotency,
                status=200, etag=etag, body=body, ref=built.get("ref") or {"workspaceId": workspace["id"]},
                now=now,
            )
            return AtomicCommitResult(
                replayed=False, status_code=200, etag=etag, response_body=body,
                workspace=copy.deepcopy(workspace), version=copy.deepcopy(version),
                installation=copy.deepcopy(built.get("installation")),
            )
