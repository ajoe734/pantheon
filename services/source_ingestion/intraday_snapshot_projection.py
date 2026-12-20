"""Post-reconciliation minute snapshot writer (SD_INTRADAY_MINUTE_BARS §9 K4).

This is the **only** writer of ``tw_price_1m`` latest snapshots.  It consumes the K3
``ReconciliationResult`` list, takes ``pass`` days only, re-reads the rows through the
hash-verified ``read_reconciled_rows`` (so a tampered/withheld/waived/quarantined day
yields nothing) and writes them through the existing
``LatestMarketSnapshotStore.append_normalized_records`` with ``dataset="tw_price_1m"``.

``pipeline.persist_latest_market_snapshots`` keeps excluding minute records permanently:
the generic post-ingest path never writes minute data.  ``pending_*``, quarantine,
``minute_missing`` and every other outcome write nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from .intraday_reconcile import (
    OUTCOME_PASS,
    RECORD_SCHEMA,
    ReconciliationResult,
    _bare,
    _normalize_market,
    _venue_market,
    read_reconciled_rows,
    read_record,
)
from .intraday_store import DATASET, IntradayStore, _canonical, _safe_symbol
from .requirement_state import MINUTE_SNAPSHOT_DATASET, LatestMarketSnapshotStore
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


def _record(row: Mapping[str, Any], *, symbol: str, content_ref: str) -> Any:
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
                "close": row["close"],
                "event_time": event_time,
            },
            "dataset": MINUTE_SNAPSHOT_DATASET,
        },
    )


@dataclass(frozen=True)
class _PassCandidate:
    res: ReconciliationResult
    source_symbol: str
    bare: str
    projected_symbol: str | None
    sha: str | None
    rec_matched: bool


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
    store: LatestMarketSnapshotStore,
    snapshot_symbol: str,
    session_date: str,
) -> set[str | None] | None:
    snap = store.get(snapshot_symbol, MINUTE_SNAPSHOT_DATASET)
    if snap is None:
        return None
    owners: set[str | None] = set()
    found = False
    for pt in snap.points:
        if taipei_date(pt.event_time) == session_date:
            found = True
            owners.add(_extract_source_symbol_from_ref(pt.content_ref, session_date))
    return owners if found else None


def _snapshot_owned_by_other_active_shard(
    store: LatestMarketSnapshotStore,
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


def _withdraw_result(
    store: LatestMarketSnapshotStore,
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
        if (target, day) in planned_targets:
            return
        if _snapshot_owned_by_other_active_shard(store, intraday_store, target, day, source_symbol):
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
    for sym in live_for_bare:
        if (sym, day) in planned_targets:
            continue
        if _snapshot_session_owners(store, sym, day) == {source_symbol}:
            if store.withdraw_sessions(sym, MINUTE_SNAPSHOT_DATASET, [day]):
                out.append({"symbol": sym, "session_date": day, "outcome": report_outcome})


def project_reconciled_minute_snapshots(
    store: LatestMarketSnapshotStore,
    results: Iterable[ReconciliationResult],
    *,
    intraday_store: IntradayStore,
    ingest_run_id: str | None = None,
) -> dict[str, Any]:
    """Project reconciled ``pass`` symbol-days into the minute-keyed latest snapshot store."""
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

    # 1. Freshness pass: stale pass results never withdraw, conflict with, or overwrite current records.
    grouped_by_bare_day: dict[tuple[str, str], list[_PassCandidate]] = {}
    for res in raw_passed:
        source_symbol = _safe_symbol(res.symbol)
        bare = _bare(res.symbol)
        rec = read_record(intraday_store, source_symbol, res.session_date)
        if _is_active_pass_record(rec):
            assert rec is not None
            if not _result_matches_record(res, rec, source_symbol):
                withheld.append(
                    {
                        "symbol": source_symbol,
                        "session_date": res.session_date,
                        "reason": "stale_reconciliation_result",
                    }
                )
                continue
            rec_matched = True
            sha: str | None = str(rec["shard_sha256"])
        else:
            rec_matched = False
            sha, _ = _result_minute_identity(res)
        grouped_by_bare_day.setdefault((bare, res.session_date), []).append(
            _PassCandidate(
                res=res,
                source_symbol=source_symbol,
                bare=bare,
                projected_symbol=_projected_symbol(res),
                sha=sha,
                rec_matched=rec_matched,
            )
        )

    # 2. Resolution pass: pick at most one verified source per (target key, session date).
    deferred_withdrawals: list[_PassCandidate] = []
    planned_writes: list[tuple[_PassCandidate, list[dict[str, Any]]]] = []
    planned_targets_set: set[tuple[str, str]] = set()
    for bare, day in sorted(grouped_by_bare_day):
        group = grouped_by_bare_day[(bare, day)]
        projected_symbols = {c.projected_symbol for c in group if c.projected_symbol is not None}
        if len(projected_symbols) > 1:
            for c in group:
                withheld.append({"symbol": bare, "session_date": day, "reason": "conflicting_official_market"})
            if store.withdraw_sessions(bare, MINUTE_SNAPSHOT_DATASET, [day]):
                withdrawn.append({"symbol": bare, "session_date": day, "outcome": "conflicting_official_market"})
            continue
        unknown_group = [c for c in group if c.projected_symbol is None]
        known_group = [c for c in group if c.projected_symbol is not None]
        for c in unknown_group:
            withheld.append({"symbol": bare, "session_date": day, "reason": "unknown_official_market"})
            deferred_withdrawals.append(c)
        if not known_group:
            continue
        seen_keys: set[tuple[str, str | None, str | None, str | None, bool]] = set()
        deduped: list[_PassCandidate] = []
        for c in known_group:
            dedupe_key = (c.source_symbol, c.sha, c.res.reconciled_at, c.res.bar_availability_ts, c.rec_matched)
            if dedupe_key not in seen_keys:
                seen_keys.add(dedupe_key)
                deduped.append(c)
        projected_symbol = deduped[0].projected_symbol
        assert projected_symbol is not None
        if len(deduped) > 1:
            for c in deduped:
                withheld.append({"symbol": c.source_symbol, "session_date": day, "reason": "ambiguous_minute_sources"})
            if store.withdraw_sessions(projected_symbol, MINUTE_SNAPSHOT_DATASET, [day]):
                withdrawn.append(
                    {"symbol": projected_symbol, "session_date": day, "outcome": "ambiguous_minute_sources"}
                )
            continue
        c = deduped[0]
        rows = read_reconciled_rows(intraday_store, c.source_symbol, day) if c.rec_matched else []
        if not rows or any(str(r.get("symbol") or "").strip().upper() != c.source_symbol for r in rows):
            withheld.append({"symbol": c.source_symbol, "session_date": day})
            deferred_withdrawals.append(c)
            continue
        planned_writes.append((c, rows))
        planned_targets_set.add((projected_symbol, day))

    planned_targets = frozenset(planned_targets_set)

    # 3. Withdrawal pass: remove points for non-pass / withheld days without clobbering active sources.
    for res in non_passed:
        if _has_active_reconciled_rows(intraday_store, _safe_symbol(res.symbol), res.session_date):
            continue
        _withdraw_result(store, intraday_store, res, withdrawn, planned_targets=planned_targets)
    for c in deferred_withdrawals:
        _withdraw_result(store, intraday_store, c.res, withdrawn, planned_targets=planned_targets)

    # 4. Write pass: atomically replace each winning (projected_symbol, session_date).
    projected = 0
    updated = 0
    for c, rows in planned_writes:
        projected_symbol = c.projected_symbol
        assert projected_symbol is not None
        day = c.res.session_date
        if store.withdraw_sessions(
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
        content_ref = f"intraday-store://{DATASET}/{day}/{c.source_symbol}?sha256={c.sha or 'unknown'}"
        observed_at = max(str(r["bar_availability_ts"]) for r in rows)
        batch = store.append_normalized_records(
            [_record(r, symbol=projected_symbol, content_ref=content_ref) for r in rows],
            ingest_run_id=ingest_run_id or f"intraday-reconcile-{day}",
            observed_at=observed_at,
            dataset=MINUTE_SNAPSHOT_DATASET,
            replace_sessions=(day,),
        )
        projected += 1
        updated += int(batch["updated_snapshot_count"])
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
