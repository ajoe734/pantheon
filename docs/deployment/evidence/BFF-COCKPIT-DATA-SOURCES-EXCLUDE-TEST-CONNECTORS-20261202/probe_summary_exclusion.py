#!/usr/bin/env python3
"""Read-only acceptance probe for BFF-COCKPIT-DATA-SOURCES-EXCLUDE-TEST-CONNECTORS-20261202.

Verifies on a live BFF instance (GET requests only; zero writes):
  1. GET /bff/management/data-sources (full list) still includes all connectors,
     including those marked with stored connector metadata `is_real: false` or a
     non-empty `fixture` value.
  2. GET /bff/management/data-sources/summary and GET /bff/management/data-sources?view=summary
     exclude every marked connector from `items`, `total_items`, `returned_items`,
     and `degraded_items`, while reporting the excluded count in
     `data.summary.excluded_test_items`.
  3. `summary.total_items + summary.excluded_test_items == full_list_total`
     and `summary.excluded_test_items == count(marked connectors in full list)`.
  4. No marked connector appears in the summary, no unmarked connector is dropped
     from the summary, and every expected excluded ID (if supplied) is present in
     the full list with a test marker and absent from the summary.

Usage:
  PANTHEON_OPERATOR_TOKEN=... python3 probe_summary_exclusion.py \
      --base-url https://bff.example.internal

  # Optional: explicitly assert the five hosted test connectors
  PANTHEON_OPERATOR_TOKEN_FILE=/run/secrets/op_token python3 probe_summary_exclusion.py \
      --base-url https://bff.example.internal \
      --expect-excluded-ids \
      conn-dev-product-20260913T040439Z-7935481ca72f49629606e01098c3a54e,dev-paper-us-equity-simulation,hosted-all12-h12-01a11-20261023-9aeb-conn,hosted-all12-h12-01a11-20261026-d834-conn,hosted-all12-h12-claude-20261027-4923-conn
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TOKEN_ENVS: Tuple[str, ...] = (
    "PANTHEON_OPERATOR_TOKEN",
    "PANTHEON_BFF_OPERATOR_TOKEN",
    "PANTHEON_BFF_TOKEN",
    "BFF_OPERATOR_TOKEN",
    "OPERATOR_TOKEN",
    "COCKPIT_AUTHORIZATION",
)
MAX_PAGES = 50
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def _is_explicit_false_is_real(value: Any) -> bool:
    if value is False:
        return True
    if isinstance(value, str):
        return value.strip().lower() == "false"
    return False


def _has_non_empty_fixture(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _iter_connector_metadata_maps(item: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """Collect stored connector metadata mappings from a full-list item (v2 or legacy)."""
    maps: List[Mapping[str, Any]] = []

    def _collect(container: Optional[Mapping[str, Any]], *, recurse_nested: bool = True) -> None:
        if not isinstance(container, Mapping):
            return
        cc = container.get("connector_config")
        if isinstance(cc, Mapping):
            pub = cc.get("public")
            if isinstance(pub, Mapping):
                cm = pub.get("connector_metadata")
                if isinstance(cm, Mapping):
                    maps.append(cm)
            cm_direct = cc.get("connector_metadata")
            if isinstance(cm_direct, Mapping):
                maps.append(cm_direct)
        cm_top = container.get("connector_metadata")
        if isinstance(cm_top, Mapping):
            maps.append(cm_top)
        meta = container.get("metadata")
        if isinstance(meta, Mapping):
            maps.append(meta)
        if recurse_nested:
            for nested_key in ("desired", "instance"):
                nested = container.get(nested_key)
                if isinstance(nested, Mapping):
                    _collect(nested, recurse_nested=False)

    _collect(item, recurse_nested=True)
    return maps


def is_marked_test_connector(item: Mapping[str, Any]) -> bool:
    """Return True iff stored connector metadata marks `is_real: false` or a non-empty `fixture`.

    Reads only stored connector metadata markers (never provider names or IDs).
    """
    for meta in _iter_connector_metadata_maps(item):
        if _is_explicit_false_is_real(meta.get("is_real")) or _has_non_empty_fixture(meta.get("fixture")):
            return True
    return False


def _full_item_id(item: Mapping[str, Any]) -> str:
    instance = item.get("instance")
    inst_map = instance if isinstance(instance, Mapping) else {}
    return str(
        item.get("source_instance_id")
        or inst_map.get("data_source_id")
        or inst_map.get("source_instance_id")
        or item.get("connector_id")
        or inst_map.get("connector_id")
        or item.get("id")
        or ""
    )


def _summary_item_id(item: Mapping[str, Any]) -> str:
    return str(item.get("id") or "")


def resolve_operator_auth_header(
    token_env: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve an Authorization header value from the environment without printing secrets."""
    env = os.environ if environ is None else environ
    candidates: Sequence[str] = (token_env,) if token_env else DEFAULT_TOKEN_ENVS
    for name in candidates:
        file_path = (env.get(f"{name}_FILE") or "").strip()
        if file_path:
            raw = Path(file_path).read_text(encoding="utf-8").strip()
            if raw:
                return raw if raw.lower().startswith("bearer ") else f"Bearer {raw}"
        raw = (env.get(name) or "").strip()
        if raw:
            return raw if raw.lower().startswith("bearer ") else f"Bearer {raw}"
    raise RuntimeError(
        f"No operator token found in environment (checked: {', '.join(candidates)} and *_FILE variants)."
    )


def _http_get_json(
    base_url: str,
    path: str,
    query: Optional[Mapping[str, Any]],
    auth_header: str,
    *,
    tenant: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    url = base_url.rstrip("/") + path
    if query:
        encoded = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        if encoded:
            url = f"{url}?{encoded}"
    headers = {
        "Authorization": auth_header,
        "Accept": "application/json",
    }
    if tenant:
        headers["X-Tenant-Id"] = tenant
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GET {path} failed with HTTP {exc.code}: {exc.reason}") from exc
    except OSError as exc:
        raise RuntimeError(f"GET {path} connection error: {exc}") from exc
    if status_code != 200:
        raise RuntimeError(f"GET {path} returned unexpected HTTP {status_code}")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"GET {path} exceeded bounded response budget ({MAX_RESPONSE_BYTES} B)")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError(f"GET {path} returned non-object JSON payload")
    return parsed


def _fetch_all_pages(
    fetch: Callable[[str, Optional[Mapping[str, Any]]], Dict[str, Any]],
    path: str,
    *,
    base_query: Optional[Mapping[str, Any]] = None,
    page_size: int = 200,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any], int]:
    all_items: List[Dict[str, Any]] = []
    first_data: Dict[str, Any] = {}
    first_summary: Dict[str, Any] = {}
    seen_tokens: Set[str] = set()
    page_token: Optional[str] = None
    pages = 0

    for _ in range(MAX_PAGES):
        q: Dict[str, Any] = dict(base_query or {})
        q["page_size"] = page_size
        if page_token is not None:
            q["page_token"] = page_token
        payload = fetch(path, q)
        pages += 1
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise RuntimeError(f"GET {path} missing 'data' object")
        if pages == 1:
            first_data = dict(data)
            raw_summary = data.get("summary")
            first_summary = dict(raw_summary) if isinstance(raw_summary, Mapping) else {}
        page_items = data.get("items")
        if not isinstance(page_items, list):
            raise RuntimeError(f"GET {path} missing 'data.items' list")
        for row in page_items:
            if isinstance(row, Mapping):
                all_items.append(dict(row))
        page_info = payload.get("page_info") if isinstance(payload.get("page_info"), Mapping) else {}
        next_token = page_info.get("next_page_token")
        if not next_token:
            return all_items, first_summary, first_data, pages
        next_token_str = str(next_token)
        if next_token_str in seen_tokens:
            raise RuntimeError(f"GET {path} repeated page_token {next_token_str!r}")
        seen_tokens.add(next_token_str)
        page_token = next_token_str

    raise RuntimeError(f"GET {path} exceeded {MAX_PAGES}-page safety cap")


def verify_summary_exclusion(
    *,
    full_items: Sequence[Mapping[str, Any]],
    full_summary: Mapping[str, Any],
    summary_items: Sequence[Mapping[str, Any]],
    summary_obj: Mapping[str, Any],
    view_summary_items: Optional[Sequence[Mapping[str, Any]]] = None,
    view_summary_obj: Optional[Mapping[str, Any]] = None,
    expect_excluded_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Validate summary exclusion invariants against collected full-list and summary payloads."""
    errors: List[str] = []

    full_status = str(full_summary.get("status") or "")
    summary_status = str(summary_obj.get("status") or "")
    if full_status == "unavailable":
        errors.append("full_list_unavailable")
    if summary_status == "unavailable":
        errors.append("summary_unavailable")

    full_by_id: Dict[str, Mapping[str, Any]] = {}
    marked_full_ids: List[str] = []
    unmarked_full_ids: List[str] = []
    for item in full_items:
        cid = _full_item_id(item)
        if not cid:
            errors.append("full_list_item_missing_id")
            continue
        full_by_id[cid] = item
        if is_marked_test_connector(item):
            marked_full_ids.append(cid)
        else:
            unmarked_full_ids.append(cid)

    marked_set = set(marked_full_ids)
    unmarked_set = set(unmarked_full_ids)

    summary_ids = [_summary_item_id(item) for item in summary_items]
    summary_id_set = set(summary_ids)

    full_total_reported = full_summary.get("total_items")
    if isinstance(full_total_reported, bool) or not isinstance(full_total_reported, int):
        errors.append(f"full_summary_total_items_invalid:{full_total_reported!r}")
        full_total = len(full_items)
    else:
        full_total = full_total_reported
        if full_total != len(full_items):
            errors.append(f"full_list_count_mismatch:reported={full_total},collected={len(full_items)}")

    summary_total_reported = summary_obj.get("total_items")
    if isinstance(summary_total_reported, bool) or not isinstance(summary_total_reported, int):
        errors.append(f"summary_total_items_invalid:{summary_total_reported!r}")
        summary_total = len(summary_items)
    else:
        summary_total = summary_total_reported
        if summary_total != len(summary_items):
            errors.append(f"summary_count_mismatch:reported={summary_total},collected={len(summary_items)}")

    excluded_reported = summary_obj.get("excluded_test_items")
    if isinstance(excluded_reported, bool) or not isinstance(excluded_reported, int) or excluded_reported < 0:
        errors.append(f"summary_excluded_test_items_invalid:{excluded_reported!r}")
        excluded_count = -1
    else:
        excluded_count = excluded_reported

    if excluded_count >= 0:
        if summary_total + excluded_count != full_total:
            errors.append(
                f"summary_plus_excluded_differs_from_full:summary_total={summary_total},"
                f"excluded_test_items={excluded_count},full_total={full_total}"
            )
        if excluded_count != len(marked_full_ids):
            errors.append(
                f"excluded_count_differs_from_marked_full_count:excluded_test_items={excluded_count},"
                f"marked_full_count={len(marked_full_ids)}"
            )

    leaked_marked_ids = sorted(marked_set & summary_id_set)
    if leaked_marked_ids:
        errors.append(f"marked_connectors_present_in_summary:{','.join(leaked_marked_ids)}")

    missing_real_ids = sorted(unmarked_set - summary_id_set)
    if missing_real_ids:
        errors.append(f"unmarked_connectors_missing_from_summary:{','.join(missing_real_ids)}")

    unexpected_summary_ids = sorted(summary_id_set - set(full_by_id.keys()))
    if unexpected_summary_ids:
        errors.append(f"summary_ids_missing_from_full_list:{','.join(unexpected_summary_ids)}")

    missing_expected_from_full: List[str] = []
    unmarked_expected_in_full: List[str] = []
    leaked_expected_in_summary: List[str] = []
    if expect_excluded_ids is not None:
        for expected_id in sorted({s.strip() for s in expect_excluded_ids if s.strip()}):
            if expected_id not in full_by_id:
                missing_expected_from_full.append(expected_id)
            elif expected_id not in marked_set:
                unmarked_expected_in_full.append(expected_id)
            if expected_id in summary_id_set:
                leaked_expected_in_summary.append(expected_id)
        if missing_expected_from_full:
            errors.append(f"expected_marked_connectors_missing_from_full:{','.join(missing_expected_from_full)}")
        if unmarked_expected_in_full:
            errors.append(f"expected_connectors_lack_markers:{','.join(unmarked_expected_in_full)}")
        if leaked_expected_in_summary:
            errors.append(f"expected_marked_connectors_in_summary:{','.join(leaked_expected_in_summary)}")

    if view_summary_items is not None and view_summary_obj is not None:
        view_ids = [_summary_item_id(item) for item in view_summary_items]
        if set(view_ids) != summary_id_set:
            errors.append("view_summary_items_differ_from_summary")
        for key in ("total_items", "excluded_test_items", "degraded_items"):
            if view_summary_obj.get(key) != summary_obj.get(key):
                errors.append(
                    f"view_summary_{key}_mismatch:summary={summary_obj.get(key)!r},"
                    f"view_summary={view_summary_obj.get(key)!r}"
                )

    return {
        "read_only": True,
        "passed": len(errors) == 0,
        "full_total": full_total,
        "summary_total": summary_total,
        "excluded_test_items": excluded_reported,
        "degraded_items": summary_obj.get("degraded_items"),
        "marked_full_count": len(marked_full_ids),
        "marked_full_ids": sorted(marked_full_ids),
        "summary_leaked_marked_ids": leaked_marked_ids,
        "missing_real_from_summary_ids": missing_real_ids,
        "missing_expected_from_full_ids": missing_expected_from_full,
        "errors": errors,
    }


def run_probe(
    *,
    base_url: str,
    auth_header: str,
    tenant: Optional[str] = None,
    page_size: int = 200,
    timeout: float = 15.0,
    expect_excluded_ids: Optional[Iterable[str]] = None,
    fetch: Optional[Callable[[str, Optional[Mapping[str, Any]]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run the read-only GET probe against a BFF base URL (or an injected fetch callable)."""
    getter = fetch or (
        lambda path, query: _http_get_json(
            base_url,
            path,
            query,
            auth_header,
            tenant=tenant,
            timeout=timeout,
        )
    )
    full_items, full_summary, _full_data, full_pages = _fetch_all_pages(
        getter, "/bff/management/data-sources", page_size=page_size
    )
    summary_items, summary_obj, _summary_data, summary_pages = _fetch_all_pages(
        getter, "/bff/management/data-sources/summary", page_size=page_size
    )
    view_items, view_summary_obj, _view_data, view_pages = _fetch_all_pages(
        getter,
        "/bff/management/data-sources",
        base_query={"view": "summary"},
        page_size=page_size,
    )
    report = verify_summary_exclusion(
        full_items=full_items,
        full_summary=full_summary,
        summary_items=summary_items,
        summary_obj=summary_obj,
        view_summary_items=view_items,
        view_summary_obj=view_summary_obj,
        expect_excluded_ids=expect_excluded_ids,
    )
    report["base_url"] = base_url.rstrip("/")
    report["pages"] = {
        "full_list": full_pages,
        "summary": summary_pages,
        "view_summary": view_pages,
    }
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("PANTHEON_BFF_BASE_URL") or os.getenv("BFF_BASE_URL") or "",
        help="BFF base URL (or set PANTHEON_BFF_BASE_URL / BFF_BASE_URL).",
    )
    parser.add_argument(
        "--tenant",
        default=os.getenv("PANTHEON_TENANT_ID") or None,
        help="Optional X-Tenant-Id header value.",
    )
    parser.add_argument(
        "--token-env",
        default=None,
        help="Explicit environment variable name holding the operator token (also checks <NAME>_FILE).",
    )
    parser.add_argument("--page-size", type=int, default=200, help="Page size for GET requests (1..200).")
    parser.add_argument("--timeout", type=float, default=15.0, help="Per-request HTTP timeout in seconds.")
    parser.add_argument(
        "--expect-excluded-ids",
        default="",
        help="Optional comma-separated connector IDs that must appear marked in the full list and be absent from summary.",
    )
    args = parser.parse_args(argv)
    if not args.base_url.strip():
        parser.error("--base-url is required (or set PANTHEON_BFF_BASE_URL / BFF_BASE_URL)")
    if not (1 <= args.page_size <= 200):
        parser.error("--page-size must be between 1 and 200")

    try:
        auth_header = resolve_operator_auth_header(token_env=args.token_env)
        expected_ids = [s.strip() for s in args.expect_excluded_ids.split(",") if s.strip()] or None
        report = run_probe(
            base_url=args.base_url,
            auth_header=auth_header,
            tenant=args.tenant,
            page_size=args.page_size,
            timeout=args.timeout,
            expect_excluded_ids=expected_ids,
        )
    except Exception as exc:
        print(json.dumps({"read_only": True, "passed": False, "errors": [str(exc)]}, sort_keys=True))
        return 1

    print(json.dumps(report, sort_keys=True, ensure_ascii=False))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
