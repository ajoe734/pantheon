#!/usr/bin/env python3
"""Read-only probe for gate market fundamental coverage and card readiness.

Builds the current governed gate market on hosted ``research-orchestrator-svc``
(or a supplied ``--store-root``), reports per-dataset coverage, first
``available_time``, ``source_refs``, and ``value_revision``, and prints the
readiness verdict (``served`` or ``held`` with ``needs_data:...`` reason) for
every ``gate_ready`` card that declares fundamental inputs.

Writes nothing, takes no lock/lease, and triggers no search, admission, or gate run.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import urllib.parse
import urllib.request
from typing import Any, Mapping, Sequence

from services.registry.candidate_pool import market_survivorship_attested
from services.research import governed_market_dataset as governed
from services.research.alpha_replication.admission import (
    _card_strategy_inputs,
    card_fundamental_coverage_gaps,
    card_unserved_datasets,
)
from services.research.alpha_replication.card_production_wiring import GOVERNED_MARKET_DATASET_ID
from services.research.template_demand_search import (
    GATE_MARKET_FUNDAMENTAL_DATASETS,
    format_fundamental_coverage_reason,
    market_from_dataset,
)
from services.service_token_file import configured_service_token

_REGISTRY_TOKEN_VARS = (
    "RESEARCH_CASE_FILE_REGISTRY_READ_TOKEN",
    "PANTHEON_REGISTRY_SERVICE_TOKEN",
    "RESEARCH_REGISTRY_SERVICE_TOKEN",
    "ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN",
)
DISCOVERY_PAGE_SIZE = 50
DEFAULT_MAX_PAGES = 500
_EXCLUDED_ARTIFACT_STATES = frozenset({"retired", "rejected"})


def _registry_token(env: Mapping[str, str]) -> str:
    for var in _REGISTRY_TOKEN_VARS:
        try:
            token = configured_service_token(var, env)
        except RuntimeError:
            token = ""
        if token:
            return token
    return ""


def _fetch_discovery_candidates(
    registry_url: str,
    tenant_id: str,
    env: Mapping[str, str],
    *,
    page_size: int = DISCOVERY_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> list[dict[str, Any]]:
    if max_pages < 1:
        raise ValueError("max_pages must be >= 1")
    resolved_page_size = max(1, min(int(page_size), DISCOVERY_PAGE_SIZE))
    token = _registry_token(env)
    headers = {"Accept": "application/json", "X-Tenant-Id": tenant_id}
    if token:
        headers["Authorization"] = token if token.startswith("Bearer ") else f"Bearer {token}"
    entries: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    seen_ids: set[str] = set()
    pages_fetched = 0
    base = registry_url.rstrip("/")
    while True:
        query: dict[str, Any] = {
            "view": "discovery_candidates",
            "tenant_id": tenant_id,
            "page_size": resolved_page_size,
        }
        if cursor:
            query["page_token"] = cursor
        url = f"{base}/api/registry/strategy-specs?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as response:
            page = json.loads(response.read().decode("utf-8"))
        if not isinstance(page, Mapping) or not isinstance(page.get("items"), list):
            raise RuntimeError("registry_paging_incomplete:invalid_page_shape")
        pages_fetched += 1
        items = page["items"]
        for item in items:
            if not isinstance(item, Mapping) or not isinstance(item.get("entry"), Mapping):
                raise RuntimeError("registry_paging_incomplete:invalid_item_shape")
            entry = dict(item["entry"])
            rid = str(entry.get("registry_id") or "").strip()
            if rid:
                if rid in seen_ids:
                    raise RuntimeError(f"registry_paging_incomplete:duplicate_registry_id:{rid}")
                seen_ids.add(rid)
            entries.append(entry)
        next_cursor = page.get("next_page_token")
        if next_cursor is None:
            break
        if not isinstance(next_cursor, str) or not next_cursor.strip():
            raise RuntimeError("registry_paging_incomplete:invalid_next_page_token")
        if not items:
            raise RuntimeError("registry_paging_incomplete:empty_page_with_next_token")
        if next_cursor in seen_cursors:
            raise RuntimeError("registry_paging_incomplete:repeated_page_token")
        if pages_fetched >= max_pages:
            raise RuntimeError(f"registry_paging_incomplete:max_pages_exceeded:{max_pages}")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return entries


def _is_active_tenant_gate_ready_card(
    entry: Mapping[str, Any],
    tenant_id: str,
    *,
    enforce_tenant: bool,
) -> bool:
    if not isinstance(entry, Mapping):
        return False
    artifact_type = entry.get("artifact_type")
    if artifact_type is not None and str(artifact_type).strip() != "strategy_spec":
        return False
    artifact_state = str(entry.get("artifact_state") or "").strip().lower()
    if artifact_state in _EXCLUDED_ARTIFACT_STATES:
        return False
    meta = entry.get("metadata")
    if not isinstance(meta, Mapping):
        return False
    spec = meta.get("strategy_spec")
    if not isinstance(spec, Mapping):
        return False
    if enforce_tenant:
        entry_tenant = str(meta.get("tenant_id") or spec.get("tenant_id") or "").strip()
        if entry_tenant != tenant_id:
            return False
    spec_meta = spec.get("metadata")
    if not isinstance(spec_meta, Mapping):
        return False
    wiring = spec_meta.get("card_wiring")
    return isinstance(wiring, Mapping) and wiring.get("status") == "gate_ready"


def _load_cards_file(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, Mapping) and isinstance(raw.get("items"), list):
        out: list[dict[str, Any]] = []
        for item in raw["items"]:
            if isinstance(item, Mapping) and isinstance(item.get("entry"), Mapping):
                out.append(dict(item["entry"]))
            elif isinstance(item, Mapping):
                out.append(dict(item))
        return out
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    raise ValueError(f"unexpected cards file shape in {path}")


def _parse_as_of(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def run_probe(
    *,
    store_root: str | Path | None = None,
    registry_url: str | None = None,
    tenant_id: str | None = None,
    as_of: str | None = None,
    cards_file: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    page_size: int = DISCOVERY_PAGE_SIZE,
) -> tuple[int, dict[str, Any]]:
    source_env = dict(os.environ if env is None else env)
    if store_root is not None:
        source_env[governed.STORE_ROOT_ENV] = str(store_root)
    resolved_root = governed.store_root(source_env)
    resolved_tenant = str(
        tenant_id
        or source_env.get("PANTHEON_TENANT_ID")
        or source_env.get("PANTHEON_BFF_TENANT_ID")
        or "default"
    )
    resolved_registry = str(
        registry_url
        or source_env.get("PANTHEON_REGISTRY_URL")
        or source_env.get("REGISTRY_URL")
        or "http://registry:8087"
    )

    errors: list[str] = []
    report: dict[str, Any] = {
        "schema_version": "gate_market_fundamentals_probe.v1",
        "read_only": True,
        "store_root": str(resolved_root),
        "tenant_id": resolved_tenant,
        "datasets": {},
        "cards": [],
        "errors": errors,
    }

    try:
        current = governed.load_settled_market_dataset(
            strategy_id=GOVERNED_MARKET_DATASET_ID,
            as_of=_parse_as_of(as_of),
            env=source_env,
        )
        market = market_from_dataset(current, root=resolved_root, project_non_traded=True)
    except Exception as exc:  # noqa: BLE001 - report exact read failure and exit non-zero
        errors.append(f"market_build_failed:{type(exc).__name__}:{exc}")
        return 1, report

    attested = market_survivorship_attested(market)
    sessions = market.get("trading_sessions") or []
    symbols = market.get("symbols") or {}
    report.update({
        "dataset_id": current.get("dataset_id"),
        "boundary_symbols": len(symbols),
        "fundamental_universe": market["fundamental_universe"],
        "trading_sessions": len(sessions),
        "in_sample_start": sessions[0] if sessions else None,
        "survivorship_attested": attested,
        "source_refs": list(market.get("source_refs") or []),
        "datasets": dict(market.get("fundamentals") or {}),
    })
    if not attested:
        errors.append("survivorship_unattested")
    for ds_name, ds_meta in sorted((market.get("fundamentals") or {}).items()):
        if isinstance(ds_meta, Mapping) and ds_meta.get("read_error"):
            errors.append(f"fundamentals_read_error:{ds_name}:{ds_meta['read_error']}")

    try:
        if cards_file is not None:
            entries = _load_cards_file(Path(cards_file))
        else:
            entries = _fetch_discovery_candidates(
                resolved_registry,
                resolved_tenant,
                source_env,
                page_size=page_size,
                max_pages=max_pages,
            )
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if msg.startswith("registry_paging_incomplete:"):
            errors.append(msg)
        else:
            errors.append(f"registry_read_failed:{type(exc).__name__}:{exc}")
        return 1, report

    enforce_tenant = (cards_file is None) or (tenant_id is not None)
    gate_ready_total = 0
    fundamental_cards = 0
    served_cards = 0
    held_cards = 0
    invalid_verdicts = 0

    for entry in entries:
        if not _is_active_tenant_gate_ready_card(
            entry, resolved_tenant, enforce_tenant=enforce_tenant
        ):
            continue
        gate_ready_total += 1
        inputs = _card_strategy_inputs(entry)
        fund_inputs = [
            {"name": str(i.get("name") or ""), "dataset": str(i.get("dataset") or ""), "field": str(i.get("field") or "")}
            for i in inputs
            if isinstance(i, Mapping) and str(i.get("dataset") or "").strip() in GATE_MARKET_FUNDAMENTAL_DATASETS
        ]
        if not fund_inputs:
            continue
        fundamental_cards += 1
        other_unserved = list(card_unserved_datasets(entry))
        gaps = card_fundamental_coverage_gaps(entry, market, dataset=current, load_mixed=True)
        for gap in gaps:
            if gap.get("read_error") and gap["dataset"] not in report["datasets"]:
                error = f"fundamentals_read_error:{gap['dataset']}:{gap['read_error']}"
                if error not in errors:
                    errors.append(error)
        cov_reason = format_fundamental_coverage_reason(gaps)

        if other_unserved and cov_reason:
            verdict = "held"
            reason: str | None = f"needs_data:{','.join(other_unserved)}; {cov_reason.removeprefix('needs_data:')}"
        elif other_unserved:
            verdict = "held"
            reason = f"needs_data:{','.join(other_unserved)}"
        elif cov_reason:
            verdict = "held"
            reason = cov_reason
        else:
            verdict = "served"
            reason = None

        has_genuine_coverage_gap = bool(gaps) and all(
            isinstance(g, Mapping)
            and (
                int(g.get("covered") or 0) < int(g.get("boundary") or 0)
                # Every filer in the boundary is exempt for this field: a real hold, not a read fault.
                or (int(g.get("boundary") or 0) == 0 and bool(g.get("not_applicable")))
            )
            for g in gaps
        )
        if verdict == "served" and not gaps and not other_unserved and len(symbols) > 0:
            served_cards += 1
        elif (
            verdict == "held"
            and has_genuine_coverage_gap
            and isinstance(cov_reason, str)
            and isinstance(reason, str)
            and reason.startswith("needs_data:")
            and ":coverage=" in reason
        ):
            held_cards += 1
        else:
            invalid_verdicts += 1

        report["cards"].append({
            "registry_id": str(entry.get("registry_id") or ""),
            "strategy_id": str(entry.get("strategy_id") or ""),
            "fundamental_inputs": fund_inputs,
            "other_unserved_datasets": other_unserved,
            "verdict": verdict,
            "reason": reason,
        })

    report["source_refs"] = list(market.get("source_refs") or [])
    report["summary"] = {
        "gate_ready_total": gate_ready_total,
        "fundamental_cards": fundamental_cards,
        "served_cards": served_cards,
        "held_cards": held_cards,
        "invalid_verdicts": invalid_verdicts,
    }
    ok = attested and not errors and invalid_verdicts == 0
    return (0 if ok else 1), report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store-root", default=None, help="Governed market store root override.")
    parser.add_argument("--registry-url", default=None, help="Registry base URL.")
    parser.add_argument("--tenant-id", default=None, help="Tenant id for discovery_candidates query.")
    parser.add_argument("--as-of", default=None, help="Evaluation as-of ISO date/timestamp (read-only).")
    parser.add_argument("--cards-file", default=None, help="Optional JSON file of card drafts (offline mode).")
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help="Maximum discovery_candidates pages to fetch before failing closed.",
    )
    args = parser.parse_args(argv)

    code, report = run_probe(
        store_root=args.store_root,
        registry_url=args.registry_url,
        tenant_id=args.tenant_id,
        as_of=args.as_of,
        cards_file=args.cards_file,
        max_pages=args.max_pages,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
