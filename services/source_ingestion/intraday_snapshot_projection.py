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

from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from .intraday_reconcile import (
    OUTCOME_PASS,
    ReconciliationResult,
    _bare,
    _normalize_market,
    _venue_market,
    read_reconciled_rows,
)
from .intraday_store import DATASET, IntradayStore, _safe_symbol
from .requirement_state import MINUTE_SNAPSHOT_DATASET, LatestMarketSnapshotStore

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


def _withdraw(store: LatestMarketSnapshotStore, res: ReconciliationResult, out: list[dict[str, str]]) -> None:
    """Durably remove points an earlier pass published for a day that is no longer a clean pass."""
    bare = _bare(res.symbol)
    if store.withdraw_sessions(bare, MINUTE_SNAPSHOT_DATASET, [res.session_date]):
        out.append({"symbol": bare, "session_date": res.session_date, "outcome": res.outcome})


def project_reconciled_minute_snapshots(
    store: LatestMarketSnapshotStore,
    results: Iterable[ReconciliationResult],
    *,
    intraday_store: IntradayStore,
    ingest_run_id: str | None = None,
) -> dict[str, Any]:
    """Project reconciled ``pass`` symbol-days into the minute-keyed latest snapshot store."""
    passed: list[ReconciliationResult] = []
    skipped: dict[str, int] = {}
    withdrawn: list[dict[str, str]] = []
    for res in results:
        if res.outcome == OUTCOME_PASS:
            passed.append(res)
        else:
            skipped[res.outcome] = skipped.get(res.outcome, 0) + 1
            _withdraw(store, res, withdrawn)  # a day that no longer passes is un-published
    passed.sort(key=lambda r: (r.session_date, r.symbol))
    batch_projected: dict[tuple[str, str], set[str]] = {}
    for res in passed:
        proj = _projected_symbol(res)
        if proj is not None:
            batch_projected.setdefault((_bare(res.symbol), res.session_date), set()).add(proj)

    projected = 0
    withheld: list[dict[str, str]] = []
    updated = 0
    for res in passed:
        bare = _bare(res.symbol)
        if len(batch_projected.get((bare, res.session_date), set())) > 1:
            withheld.append({"symbol": bare, "session_date": res.session_date, "reason": "conflicting_official_market"})
            _withdraw(store, res, withdrawn)
            continue
        projected_symbol = _projected_symbol(res)
        if projected_symbol is None:
            withheld.append({"symbol": bare, "session_date": res.session_date, "reason": "unknown_official_market"})
            _withdraw(store, res, withdrawn)
            continue
        source_symbol = _safe_symbol(res.symbol)
        rows = read_reconciled_rows(intraday_store, source_symbol, res.session_date)
        if not rows or any(str(r.get("symbol") or "").strip().upper() != source_symbol for r in rows):  # tampered, withheld, waived or mismatched: never project
            withheld.append({"symbol": source_symbol, "session_date": res.session_date})
            _withdraw(store, res, withdrawn)
            continue
        if store.withdraw_sessions(
            bare,
            MINUTE_SNAPSHOT_DATASET,
            [res.session_date],
            exclude_symbols=(projected_symbol,),
        ):
            withdrawn.append(
                {
                    "symbol": bare,
                    "session_date": res.session_date,
                    "outcome": "superseded_market",
                }
            )
        source_refs = res.source_refs or {}
        minute_ref = source_refs.get("minute") or {}
        sha = (
            minute_ref.get("shard_sha256")
            or minute_ref.get("readmitted_rows_sha256")
            or source_refs.get("readmitted_rows_sha256")
            or "unknown"
        )
        content_ref = f"intraday-store://{DATASET}/{res.session_date}/{source_symbol}?sha256={sha}"
        observed_at = max(str(r["bar_availability_ts"]) for r in rows)
        batch = store.append_normalized_records(
            [_record(r, symbol=projected_symbol, content_ref=content_ref) for r in rows],
            ingest_run_id=ingest_run_id or f"intraday-reconcile-{res.session_date}",
            observed_at=observed_at,
            dataset=MINUTE_SNAPSHOT_DATASET,
            replace_sessions=(res.session_date,),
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
