#!/usr/bin/env python3
"""Read-only keyed survivorship inventory. Never upgrades a manifest or decodes rows."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.source_ingestion import daily_bars_store as bars


def _classify(path: Path, dataset: str) -> str:
    manifest = json.loads(path.read_bytes())
    if (not isinstance(manifest, dict) or manifest.get("dataset") != dataset
            or manifest.get("partition") != path.stem[5:]):
        return "manifest_identity"
    summary = manifest.get("survivorship_summary")
    if not isinstance(summary, dict):
        return "missing_summary"
    base = path.parent.parent
    if not manifest.get("files"):
        return "missing_file_list"
    for entry in manifest["files"]:
        part = base / entry["path"]
        if not part.is_file() or part.stat().st_size != entry["bytes"]:
            return "part_missing_or_size_changed"
    old = summary.get("schema_version") == bars.LEGACY_KEYED_SUMMARY
    if bars.valid_keyed_survivorship_summary(manifest, base_dir=base, upgrade=False):
        return "valid_old" if old else "valid_content"
    if old and summary.get("binding_digest") != bars.keyed_survivorship_summary_binding(
        manifest, base_dir=base, legacy=True,
    ):
        # v1 combines times and manifest fields in one irreversible digest.
        return "legacy_binding_mismatch_possible_file_times"
    return "invalid_summary_or_content_binding"


def probe(root: Path) -> dict:
    counts: Counter[str] = Counter()
    for dataset in sorted(bars.SURVIVORSHIP_AUX_KEYED_DATASETS):
        directory = bars.keyed_dataset_dir(root, dataset) / "_manifest"
        for path in sorted(directory.glob("date=*.json")):
            try:
                counts[_classify(path, dataset)] += 1
            except (OSError, ValueError, TypeError, KeyError) as exc:
                counts[f"unreadable_{type(exc).__name__}"] += 1
    content, old = counts.pop("valid_content", 0), counts.pop("valid_old", 0)
    return {"valid_content": content, "valid_old": old, "valid_total": content + old,
            "invalid": sum(counts.values()), "invalid_reasons": dict(counts)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="market data store root containing keyed/")
    args = parser.parse_args()
    if not (args.root / "keyed").is_dir():
        parser.error("store root has no keyed directory")
    result = probe(args.root)
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["invalid"] or not result["valid_total"]))


if __name__ == "__main__":
    raise SystemExit(main())
