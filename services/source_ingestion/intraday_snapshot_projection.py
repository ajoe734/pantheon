"""Post-reconciliation minute snapshot writer (SD_INTRADAY_MINUTE_BARS §9 K4).

This is the **only** writer of ``tw_price_1m`` latest snapshots.  It consumes the K3
``ReconciliationResult`` list, takes ``pass`` days only, re-reads the rows through the
hash-verified ``read_reconciled_rows`` (so a tampered/withheld/waived/quarantined day
yields nothing) and writes them through the existing
``LatestMarketSnapshotStore.append_normalized_records`` with ``dataset="tw_price_1m"``.

``pipeline.persist_latest_market_snapshots`` keeps excluding minute records permanently:
the generic post-ingest path never writes minute data.  ``pending_*``, quarantine,
``minute_missing`` and every other outcome write nothing.

Trust boundary: ``project_reconciled_minute_snapshots`` trusts ``reconcile_day`` /
``readmit_after_refetch`` as its producer.  ``_result_matches_record`` verifies every
persisted sidecar field and ``_projected_symbol`` rejects contradictions between a
venue-suffixed ``res.symbol`` and ``official_market``.  For a bare ``res.symbol``, an
in-memory caller mutating ``ReconciliationResult.official_market`` (e.g. via
``dataclasses.replace``) cannot be cross-checked against the sidecar because ``#9009``
(``test_intraday_reconciliation_market_result.py``) keeps ``official_market`` out of the
persisted sidecar schema.  Extending that schema is outside this module's scope.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from .intraday_reconcile import (
    OUTCOME_PASS,
    RECORD_SCHEMA,
    ReconciliationResult,
    _bare,
    _normalize_market,
    _parse_ts,
    _venue_market,
    read_reconciled_rows,
    read_record,
)
from .intraday_store import DATASET, IntradayStore, _canonical, _safe_symbol
from .requirement_state import (
    MINUTE_SNAPSHOT_DATASET,
    LatestMarketSnapshotStore,
    _is_verified_minute_snapshot,
)
from .tw_close_reconcile import taipei_date

SCHEMA_VERSION = "tw_price_1m_snapshot_projection.v1"
MINUTE_SOURCE_ID = "finmind:TaiwanStockKBar"
MINUTE_CONNECTOR_ID = "tw-finmind-kbar-1m"


def _projected_symbol(res: ReconciliationResult) -> str | None:
    """Return the proven venue-qualified snapshot symbol, or ``None`` when unknown/contradictory."""
    bare = _bare(res.symbol)
    if not bare:
        return None
    market = _normalize_market(res.official_market)
    if market is None:
        return None
    sym_venue = _venue_market(res.symbol)
    if sym_venue is not None and sym_venue != market:
        return None
    return f"{bare}.{market}"


def _record(row: Mapping[str, Any], *, symbol: str, market: str, content_ref: str) -> Any:
    event_time = row["bar_end"]
    return SimpleNamespace(
        source_id=MINUTE_SOURCE_ID,
        connector_id=MINUTE_CONNECTOR_ID,
        content_ref=content_ref,
        is_rejected=False,
        created_at=row.get("bar_availability_ts"),
        metadata={
            "normalized_row": {
                "dataset": MINUTE_SNAPSHOT_DATASET,
                "symbol": symbol,
                "symbol_canonical": symbol,
                "market": market,
                "close": row["close"],
                "event_time": event_time,
            },
            "dataset": MINUTE_SNAPSHOT_DATASET,
        },
    )


@dataclass(frozen=True)
class _VerifiedCandidate:
    res: ReconciliationResult
    source_symbol: str
    bare: str
    projected_symbol: str
    sha: str
    rec: Mapping[str, Any]
    rows: list[dict[str, Any]]


def _result_minute_identity(res: ReconciliationResult) -> tuple[str | None, bool]:
    """Return ``(sha256, is_readmitted)`` extracted from a ``ReconciliationResult``."""
    source_refs = res.source_refs or {}
    minute_ref = source_refs.get("minute") or {}
    readmitted_sha = minute_ref.get("readmitted_rows_sha256") or source_refs.get("readmitted_rows_sha256")
    if isinstance(readmitted_sha, str) and readmitted_sha.strip():
        return readmitted_sha.strip(), True
    shard_sha = minute_ref.get("shard_sha256")
    if isinstance(shard_sha, str) and shard_sha.strip():
        return shard_sha.strip(), False
    return None, False


def _is_active_pass_record(rec: Mapping[str, Any] | None) -> bool:
    return (
        isinstance(rec, Mapping)
        and not rec.get("withheld")
        and rec.get("schema_version") == RECORD_SCHEMA
        and rec.get("outcome") == OUTCOME_PASS
        and rec.get("kind") in ("reconciled", "readmitted")
    )


def _result_matches_record(
    res: ReconciliationResult,
    rec: Mapping[str, Any],
    source_symbol: str,
) -> bool:
    """True only when ``res`` matches the current active reconciliation record's source, hash, and version."""
    if not _is_active_pass_record(rec):
        return False
    if str(rec.get("symbol") or "").strip().upper() != source_symbol:
        return False
    if str(rec.get("session_date") or "") != res.session_date:
        return False
    res_sha, is_readmitted = _result_minute_identity(res)
    if not res_sha or res_sha != rec.get("shard_sha256"):
        return False
    if is_readmitted != (rec.get("kind") == "readmitted"):
        return False
    if not res.reconciled_at or res.reconciled_at != rec.get("reconciled_at"):
        return False
    if not res.bar_availability_ts or res.bar_availability_ts != rec.get("bar_availability_ts"):
        return False
    if res.official_available_at != rec.get("official_available_at"):
        return False
    res_refs = res.source_refs or {}
    rec_refs = rec.get("source_refs") or {}
    res_official = res_refs.get("official")
    rec_official = rec_refs.get("official")
    if not isinstance(res_official, Mapping) or not isinstance(rec_official, Mapping):
        return False
    if _canonical(res_official) != _canonical(rec_official):
        return False
    if res_official.get("line_sha256") != rec.get("official_row_hash"):
        return False
    if _canonical(res_refs.get("official_rows")) != _canonical(rec_refs.get("official_rows")):
        return False
    if res_refs.get("official_rows_total") != rec_refs.get("official_rows_total"):
        return False
    if res_refs.get("official_rows_sha256") != rec_refs.get("official_rows_sha256"):
        return False
    if _canonical(res_refs.get("volume_basis")) != _canonical(rec_refs.get("volume_basis")):
        return False
    if _canonical(res.official) != _canonical(rec.get("official")):
        return False
    if _canonical(res.tolerances) != _canonical(rec.get("tolerances")):
        return False
    return True


def _has_active_reconciled_rows(intraday_store: IntradayStore, source_symbol: str, session_date: str) -> bool:
    rows = read_reconciled_rows(intraday_store, source_symbol, session_date)
    return bool(rows) and all(str(r.get("symbol") or "").strip().upper() == source_symbol for r in rows)


def _extract_source_symbol_from_ref(content_ref: str | None, session_date: str) -> str | None:
    if not isinstance(content_ref, str):
        return None
    prefix = f"intraday-store://{DATASET}/{session_date}/"
    if not content_ref.startswith(prefix):
        return None
    sym = content_ref[len(prefix) :].split("?", 1)[0].strip().upper()
    return sym or None


def _snapshot_session_owners(
    store: Any,
    snapshot_symbol: str,
    session_date: str,
    *,
    verified_only: bool = False,
) -> set[str | None] | None:
    snap = (
        store.get_raw(snapshot_symbol, MINUTE_SNAPSHOT_DATASET)
        if hasattr(store, "get_raw")
        else store.get(snapshot_symbol, MINUTE_SNAPSHOT_DATASET)
    )
    if snap is None or (verified_only and not _is_verified_minute_snapshot(snap)):
        return None
    owners: set[str | None] = set()
    found = False
    for pt in snap.points:
        if taipei_date(pt.event_time) == session_date:
            found = True
            owners.add(_extract_source_symbol_from_ref(pt.content_ref, session_date))
    return owners if found else None


def _snapshot_owned_by_other_active_shard(
    store: Any,
    intraday_store: IntradayStore,
    snapshot_symbol: str,
    session_date: str,
    source_symbol: str,
) -> bool:
    owners = _snapshot_session_owners(store, snapshot_symbol, session_date)
    if not owners or len(owners) != 1:
        return False
    owner = next(iter(owners))
    if owner is None or owner == source_symbol:
        return False
    return _has_active_reconciled_rows(intraday_store, owner, session_date)


def _record_version(rec: Mapping[str, Any]) -> tuple[datetime, datetime] | None:
    reconciled_at = _parse_ts(rec.get("reconciled_at"))
    bar_availability_ts = _parse_ts(rec.get("bar_availability_ts"))
    if reconciled_at is None or bar_availability_ts is None:
        return None
    return (reconciled_at, bar_availability_ts)


def _max_bar_availability_ts(rows: Iterable[Mapping[str, Any]]) -> str:
    def _key(ts: str) -> tuple[bool, datetime, str]:
        parsed = _parse_ts(ts)
        return (parsed is not None, parsed or datetime.min.replace(tzinfo=timezone.utc), ts)

    return max((str(r["bar_availability_ts"]) for r in rows), key=_key)


def _published_session_sources(
    store: Any,
    bare: str,
    session_date: str,
) -> list[tuple[str, set[str | None]]]:
    sources: list[tuple[str, set[str | None]]] = []
    for sym in store.live_symbols(MINUTE_SNAPSHOT_DATASET):
        if _bare(sym) != bare:
            continue
        owners = _snapshot_session_owners(store, sym, session_date, verified_only=True)
        if owners:
            sources.append((sym, owners))
    return sources


def _is_superseded_by_published_session(
    store: Any,
    intraday_store: IntradayStore,
    candidate: _VerifiedCandidate,
    *,
    exclude_owners: frozenset[str] = frozenset(),
) -> bool:
    c_ver = _record_version(candidate.rec)
    day = candidate.res.session_date
    for _sym, owners in _published_session_sources(store, candidate.bare, day):
        for owner in owners:
            if owner is None or owner == candidate.source_symbol or owner in exclude_owners:
                continue
            owner_rec = read_record(intraday_store, owner, day)
            if not _is_active_pass_record(owner_rec):
                continue
            assert owner_rec is not None
            if not _has_active_reconciled_rows(intraday_store, owner, day):
                continue
            owner_ver = _record_version(owner_rec)
            if c_ver is None or owner_ver is None or c_ver <= owner_ver:
                return True
    return False


def _withdraw_result(
    store: Any,
    intraday_store: IntradayStore,
    res: ReconciliationResult,
    out: list[dict[str, str]],
    *,
    planned_targets: frozenset[tuple[str, str]] = frozenset(),
    outcome: str | None = None,
) -> None:
    """Withdraw points published by this source without touching other exchanges or active shards."""
    source_symbol = _safe_symbol(res.symbol)
    bare = _bare(res.symbol)
    day = res.session_date
    sym_venue = _venue_market(res.symbol)
    report_outcome = outcome or res.outcome
    if sym_venue is not None:
        target = f"{bare}.{sym_venue}"
        if (target, day) in planned_targets or _snapshot_owned_by_other_active_shard(
            store, intraday_store, target, day, source_symbol
        ):
            if (
                source_symbol != target
                and (source_symbol, day) not in planned_targets
                and _snapshot_session_owners(store, source_symbol, day) == {source_symbol}
                and store.withdraw_sessions(
                    source_symbol,
                    MINUTE_SNAPSHOT_DATASET,
                    [day],
                    exclude_symbols=(target,),
                )
            ):
                out.append({"symbol": source_symbol, "session_date": day, "outcome": report_outcome})
            elif hasattr(store, "note_shadow_target"):
                store.note_shadow_target(target)
            return
        if store.withdraw_sessions(target, MINUTE_SNAPSHOT_DATASET, [day]):
            out.append({"symbol": target, "session_date": day, "outcome": report_outcome})
        return
    live_for_bare = [sym for sym in store.live_symbols(MINUTE_SNAPSHOT_DATASET) if _bare(sym) == bare]
    if "." not in source_symbol:
        excluded = {
            sym
            for sym in live_for_bare
            if (sym, day) in planned_targets
            or _snapshot_owned_by_other_active_shard(store, intraday_store, sym, day, source_symbol)
        }
        if store.withdraw_sessions(
            bare,
            MINUTE_SNAPSHOT_DATASET,
            [day],
            exclude_symbols=excluded or None,
        ):
            out.append({"symbol": bare, "session_date": day, "outcome": report_outcome})
        return
    excluded = {
        sym
        for sym in live_for_bare
        if (sym, day) in planned_targets
        or _snapshot_owned_by_other_active_shard(store, intraday_store, sym, day, source_symbol)
    }
    if hasattr(store, "note_shadow_target"):
        store.note_shadow_target(bare, exclude_symbols=excluded or None)
    for sym in live_for_bare:
        if (sym, day) in planned_targets:
            continue
        if _snapshot_session_owners(store, sym, day) == {source_symbol}:
            if store.withdraw_sessions(
                sym,
                MINUTE_SNAPSHOT_DATASET,
                [day],
                exclude_symbols=excluded or None,
            ):
                out.append({"symbol": sym, "session_date": day, "outcome": report_outcome})


def project_reconciled_minute_snapshots(
    store: LatestMarketSnapshotStore,
    results: Iterable[ReconciliationResult],
    *,
    intraday_store: IntradayStore,
    ingest_run_id: str | None = None,
) -> dict[str, Any]:
    """Project reconciled ``pass`` symbol-days into the minute-keyed latest snapshot store.

    Sidecar verification, hash-verified row loading, grouping, supersede checks,
    withdrawals, and writes all execute inside one ``store.run_minute_projection_transaction``
    so decisions cannot observe stale sidecar or snapshot state relative to the locked
    commit.  See module docstring for the ``#9009`` sidecar ``official_market`` trust boundary.
    """
    raw_passed: list[ReconciliationResult] = []
    non_passed: list[ReconciliationResult] = []
    skipped: dict[str, int] = {}
    withdrawn: list[dict[str, str]] = []
    withheld: list[dict[str, str]] = []
    for res in results:
        if res.outcome == OUTCOME_PASS:
            raw_passed.append(res)
        else:
            skipped[res.outcome] = skipped.get(res.outcome, 0) + 1
            non_passed.append(res)
    raw_passed.sort(key=lambda r: (r.session_date, _safe_symbol(r.symbol), str(r.official_market or "")))

    # Single locked snapshot transaction: sidecar verification, hash-verified row loading,
    # grouping, supersede checks, withdrawals, and writes all operate under the lock.
    projected = 0
    updated = 0
    if raw_passed or non_passed:
        def _apply(txn: Any) -> tuple[int, int]:
            # 1. Verification pass inside lock: exclude stale, invalid, unknown-market, and
            #    unreadable-row results before grouping so they never fabricate conflicts or
            #    ambiguities with active sources.
            deferred_withdrawals: list[tuple[ReconciliationResult, str]] = []
            grouped_by_bare_day: dict[tuple[str, str], list[_VerifiedCandidate]] = {}
            for res in raw_passed:
                source_symbol = _safe_symbol(res.symbol)
                bare = _bare(res.symbol)
                day = res.session_date
                rec = read_record(intraday_store, source_symbol, day)
                projected_symbol = _projected_symbol(res)
                if _is_active_pass_record(rec):
                    assert rec is not None
                    if not _result_matches_record(res, rec, source_symbol):
                        withheld.append(
                            {
                                "symbol": source_symbol,
                                "session_date": day,
                                "reason": "stale_reconciliation_result",
                            }
                        )
                        continue
                    if projected_symbol is None:
                        withheld.append({"symbol": bare, "session_date": day, "reason": "unknown_official_market"})
                        deferred_withdrawals.append((res, "unknown_official_market"))
                        continue
                    rows = read_reconciled_rows(intraday_store, source_symbol, day)
                    if not rows or any(
                        str(r.get("symbol") or "").strip().upper() != source_symbol
                        or r.get("reconciled_at") != rec.get("reconciled_at")
                        for r in rows
                    ):
                        rec_now = read_record(intraday_store, source_symbol, day)
                        if _is_active_pass_record(rec_now) and not _result_matches_record(res, rec_now, source_symbol):
                            withheld.append(
                                {
                                    "symbol": source_symbol,
                                    "session_date": day,
                                    "reason": "stale_reconciliation_result",
                                }
                            )
                            continue
                        withheld.append({"symbol": source_symbol, "session_date": day})
                        deferred_withdrawals.append((res, "withheld"))
                        continue
                    grouped_by_bare_day.setdefault((bare, day), []).append(
                        _VerifiedCandidate(
                            res=res,
                            source_symbol=source_symbol,
                            bare=bare,
                            projected_symbol=projected_symbol,
                            sha=str(rec["shard_sha256"]),
                            rec=rec,
                            rows=rows,
                        )
                    )
                else:
                    if projected_symbol is None:
                        withheld.append({"symbol": bare, "session_date": day, "reason": "unknown_official_market"})
                        deferred_withdrawals.append((res, "unknown_official_market"))
                    else:
                        withheld.append({"symbol": source_symbol, "session_date": day})
                        deferred_withdrawals.append((res, "withheld"))

            # 2. Pure grouping pass inside lock: split verified candidates into
            #    conflict/ambiguity withdrawals and single candidates.
            conflicting_withdrawals: list[tuple[str, str]] = []
            ambiguous_withdrawals: list[tuple[str, str]] = []
            single_candidates: list[_VerifiedCandidate] = []
            for bare, day in sorted(grouped_by_bare_day):
                group = grouped_by_bare_day[(bare, day)]
                batch_sources = frozenset(c.source_symbol for c in group)
                seen_all: set[tuple[str, str, str, str | None, str | None]] = set()
                deduped_all: list[_VerifiedCandidate] = []
                for c in group:
                    dedupe_key = (
                        c.source_symbol,
                        c.projected_symbol,
                        c.sha,
                        c.res.reconciled_at,
                        c.res.bar_availability_ts,
                    )
                    if dedupe_key not in seen_all:
                        seen_all.add(dedupe_key)
                        deduped_all.append(c)
                if all(
                    _is_superseded_by_published_session(
                        txn, intraday_store, c, exclude_owners=batch_sources
                    )
                    for c in deduped_all
                ):
                    for c in deduped_all:
                        withheld.append(
                            {
                                "symbol": c.source_symbol,
                                "session_date": day,
                                "reason": "superseded_by_newer_source",
                            }
                        )
                    continue
                projected_symbols = {c.projected_symbol for c in deduped_all}
                if len(projected_symbols) > 1:
                    for c in group:
                        withheld.append({"symbol": bare, "session_date": day, "reason": "conflicting_official_market"})
                    conflicting_withdrawals.append((bare, day))
                    continue
                if len(deduped_all) > 1:
                    for c in deduped_all:
                        withheld.append({"symbol": c.source_symbol, "session_date": day, "reason": "ambiguous_minute_sources"})
                    ambiguous_withdrawals.append((bare, day))
                    continue
                single_candidates.append(deduped_all[0])

            # 3. Withdrawals, supersede checks, and writes inside lock.
            tx_projected = 0
            tx_updated = 0
            for bare, day in conflicting_withdrawals:
                if txn.withdraw_sessions(bare, MINUTE_SNAPSHOT_DATASET, [day]):
                    withdrawn.append({"symbol": bare, "session_date": day, "outcome": "conflicting_official_market"})
            for bare, day in ambiguous_withdrawals:
                if hasattr(txn, "note_shadow_target"):
                    txn.note_shadow_target(bare)
                live_for_bare = [
                    sym
                    for sym in txn.live_symbols(MINUTE_SNAPSHOT_DATASET)
                    if _bare(sym) == bare
                ]
                # Withdraw venue-qualified keys first so a legacy bare key cannot
                # implicitly expand and swallow their per-symbol withdrawal reports.
                for sym in sorted(live_for_bare, key=lambda s: ("." not in s, s)):
                    other_keys = [other for other in live_for_bare if other != sym]
                    if txn.withdraw_sessions(
                        sym,
                        MINUTE_SNAPSHOT_DATASET,
                        [day],
                        exclude_symbols=other_keys or None,
                    ):
                        withdrawn.append(
                            {"symbol": sym, "session_date": day, "outcome": "ambiguous_minute_sources"}
                        )
            planned_writes: list[_VerifiedCandidate] = []
            planned_targets_set: set[tuple[str, str]] = set()
            for c in single_candidates:
                if _is_superseded_by_published_session(txn, intraday_store, c):
                    withheld.append(
                        {
                            "symbol": c.source_symbol,
                            "session_date": c.res.session_date,
                            "reason": "superseded_by_newer_source",
                        }
                    )
                    continue
                planned_writes.append(c)
                planned_targets_set.add((c.projected_symbol, c.res.session_date))

            planned_targets = frozenset(planned_targets_set)

            for res in non_passed:
                if _has_active_reconciled_rows(intraday_store, _safe_symbol(res.symbol), res.session_date):
                    continue
                _withdraw_result(txn, intraday_store, res, withdrawn, planned_targets=planned_targets)
            for res, withdraw_outcome in deferred_withdrawals:
                _withdraw_result(
                    txn,
                    intraday_store,
                    res,
                    withdrawn,
                    planned_targets=planned_targets,
                    outcome=withdraw_outcome,
                )

            for c in planned_writes:
                projected_symbol = c.projected_symbol
                day = c.res.session_date
                if txn.withdraw_sessions(
                    c.bare,
                    MINUTE_SNAPSHOT_DATASET,
                    [day],
                    exclude_symbols=(projected_symbol,),
                ):
                    withdrawn.append(
                        {
                            "symbol": c.bare,
                            "session_date": day,
                            "outcome": "superseded_market",
                        }
                    )
                content_ref = f"intraday-store://{DATASET}/{day}/{c.source_symbol}?sha256={c.sha}"
                observed_at = _max_bar_availability_ts(c.rows)
                projected_market = projected_symbol.rsplit(".", 1)[1]
                batch = txn.append_normalized_records(
                    [
                        _record(r, symbol=projected_symbol, market=projected_market, content_ref=content_ref)
                        for r in c.rows
                    ],
                    ingest_run_id=ingest_run_id or f"intraday-reconcile-{day}",
                    observed_at=observed_at,
                    dataset=MINUTE_SNAPSHOT_DATASET,
                    replace_sessions=(day,),
                )
                tx_projected += 1
                tx_updated += int(batch["updated_snapshot_count"])
            return tx_projected, tx_updated

        projected, updated = store.run_minute_projection_transaction(
            _apply,
            may_write=bool(raw_passed),
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "dataset": MINUTE_SNAPSHOT_DATASET,
        "projected_symbol_days": projected,
        "updated_snapshot_count": updated,
        "withheld": withheld,
        "withdrawn": withdrawn,
        "skipped_outcome_counts": dict(sorted(skipped.items())),
    }


__all__ = ["project_reconciled_minute_snapshots"]
