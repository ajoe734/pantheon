"""Read only pin source: which ingest runs and trade dates do gate proofs and paper evidence still reference?

SOURCE-HOSTED-LISTING-STATE-AND-PIN-SOURCE-20261118. Design of record: SD_MARKET_DATA_ONE_WRITE_PER_DAY_2026-11-16
section 4.3 and 7. It adds no store: it reads the evidence documents that already exist (JSON or JSONL files under
the configured evidence paths) and returns

* the pinned ingest run ids  -> ``JsonlIngestScheduleStore(pinned_run_ids=PinSource(...).run_ids)`` keeps those
  receipts past retention, and the retention sweeper takes the same set;
* the pinned trade dates     -> ``scripts/cleanup_market_run_files.py --pinned-dates`` (see ``main``).

What the evidence actually references (reproduced on recorded data, see the task evidence):

=====================================  ==========================================================  ==========
field                                  written by                                                  gives
=====================================  ==========================================================  ==========
``audit.ingest_run_id``                gate proof, services/governance/research_activation/         run id
                                       production_data_proof.py:268 (AuditProof), activation
                                       packet services/research/qlib/adapter/production_activation.py:171
``ingest_run_id`` (dataset manifest)   services/learning/qlib/activation/dataset_manifest.py:246   run id
``lineage.ingest_run_ids``             market snapshot / paper session lineage,                     run ids
                                       services/source_ingestion/requirement_state.py:732,
                                       checked in services/trade_journey/hosted_lifecycle_probe.py:997
``source_ingest_run_id``               source record provenance,                                    run id
                                       services/training-session/source_dataset_authority.py:359
``ingest_run_id`` (signal metadata)    paper signal context, services/execution/lean_runtime/        run id
                                       executor.py:390
``points[].event_time``                snapshot points (requirement_state.py:562, the trade day)    date
``normalized_row.date``                the normalized row a source record carries (recorded paper    date
                                       job evidence: S5-LOOPS-001 source readbacks)
``trade_date`` / ``trade_dates``       source records and proofs that name a session               date(s)
=====================================  ==========================================================  ==========

Recorded paper job evidence (S5-LOOPS-001) names run ids and storage refs, and no trade date field; so the date
partitions that hold a pinned run's run files (``--run-files-root``) are pinned dates as well.

Paper evidence also names sessions under its own keys: member virtual books (``observations[].event_time``), the
account ledger (``turnover_by_session`` keys, ``last_futures_mark_session_date``, ``performance_window.values[].as_of``).

Governed dataset ids (SOURCE-RETENTION-PINS-WIRED-20261224): gate receipts name daily bars only as
``gmd-<end day>-<40 hex>`` (services/research/governed_market_dataset.py), with no run id and no trade date. Such a
reference pins the newest ``GOVERNED_WINDOW_DAYS`` stored trade days up to and including its end day, which is the
window the id was derived from. It needs the market data store: without it, or when the end day is not stored, the
reference is unresolved. A dated reference (``daily_bars:<day>:<source_id>``, ``daily_bars://<symbol>/<day>``) pins
that day. A logical id (``LOGICAL_DATASET_IDS``) selects "the current data" and names no day, so it
pins nothing. Any other string that claims to name governed daily bars (``daily_bars:``, ``gmd-``,
``governed-market:``) is unresolved: it raises and never counts as unpinned. Other dataset families (for example the
``dataset-...`` research fixtures of recorded paper jobs) do not name daily bars days; only the run ids and dates
their documents carry are read.

Dataset digests (``storage.checksum``) are not read: no file under the run tree is named by a digest alone.

A configured entry is a file, a directory, a file name pattern in one directory (``/dir/rb-*.json``; the directory
must exist, no match is allowed) or ``!<file name pattern>``, which leaves matching names out of directories and
patterns. A file that changes or vanishes while it is scanned restarts the scan; after ``SCAN_ATTEMPTS`` the scan fails.

Fail closed: when the evidence cannot be read (path missing, file unreadable or not JSON, over the bounds) or
nothing is configured, ``read`` raises ``PinSourceUnavailable`` with a readable reason. A caller that cannot
resolve the pins must drop nothing; ``JsonlIngestScheduleStore`` does exactly that and reports the reason.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .daily_bars_store import DAILY_BARS

PIN_PATHS_ENV = "SOURCE_INGEST_PIN_EVIDENCE_PATHS"  # os.pathsep separated files or directories
MAX_FILES = 20000
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 40
SCAN_ATTEMPTS = 3
GOVERNED_WINDOW_DAYS = 800  # MarketPolicy().window_days of the governed market dataset (asserted by a test)
LOGICAL_DATASET_IDS = frozenset({"governed-market:tw-daily", "tw_price_daily"})  # card_production_wiring

RUN_ID_KEYS = frozenset({"ingest_run_id", "source_ingest_run_id", "last_ingest_run_id"})
RUN_ID_LIST_KEYS = frozenset({"ingest_run_ids"})
DATE_KEYS = frozenset({"trade_date"})
DATE_LIST_KEYS = frozenset({"trade_dates"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_GMD_RE = re.compile(r"(?<![A-Za-z0-9_])gmd-(\d{4}-\d{2}-\d{2})-[0-9a-f]{40}(?![0-9a-f])")
# Dated daily bars references name their trade day: member books write ``daily_bars:<day>:<source_id>``
# (member_virtual_book.governed_official_open_source) and universe seeds ``daily_bars://<symbol>/<day>``.
_DATED_REF_RE = re.compile(r"^daily_bars:(?:(\d{4}-\d{2}-\d{2})(?::.*)?|//[^/\s]+/(\d{4}-\d{2}-\d{2}))$")
_TAIPEI = timezone(timedelta(hours=8))


class PinSourceUnavailable(RuntimeError):
    """The pin references cannot be resolved; the message says why."""


class _FileChanged(Exception):
    """An evidence file changed or vanished during the scan."""


@dataclass
class _Refs:
    runs: set[str] = field(default_factory=set)
    dates: set[str] = field(default_factory=set)
    datasets: dict[str, str] = field(default_factory=dict)  # gmd id -> end day
    unresolved: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class PinSet:
    run_ids: frozenset[str]
    trade_dates: frozenset[str]
    files_read: int
    paths: tuple[str, ...]
    dataset_ids: frozenset[str] = frozenset()

    def to_dict(self) -> dict[str, Any]:
        return {"pinned_run_ids": sorted(self.run_ids), "pinned_trade_dates": sorted(self.trade_dates),
                "pinned_dataset_ids": sorted(self.dataset_ids), "files_read": self.files_read, "paths": list(self.paths)}


def _session(value: Any) -> str | None:
    """Taipei session day of a paper mark time."""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        return None
    try:
        at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return value.strip()[:10]
    return (at.astimezone(_TAIPEI) if at.tzinfo else at).date().isoformat()


def _unresolved_daily_bars_ref(text: str) -> bool:
    """A string that claims to name governed daily bars and is neither a gmd id nor a logical id."""
    if not text.startswith(("daily_bars:", "gmd-", "governed-market:")) or " " in text:
        return False
    name = text.removeprefix("daily_bars:")
    return name not in LOGICAL_DATASET_IDS and not _GMD_RE.fullmatch(name)


def _walk(node: Any, refs: _Refs, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise PinSourceUnavailable(f"pin evidence exceeds depth {MAX_DEPTH}")
    if isinstance(node, str):
        for match in _GMD_RE.finditer(node):
            refs.datasets[match.group(0)] = match.group(1)
        dated = _DATED_REF_RE.match(node.strip())
        if dated:
            refs.dates.add(dated.group(1) or dated.group(2))
        elif _unresolved_daily_bars_ref(node.strip()):
            refs.unresolved.add(node.strip()[:100])
    elif isinstance(node, list):
        for item in node:
            _walk(item, refs, depth + 1)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in RUN_ID_KEYS and isinstance(value, str) and value.strip():
                refs.runs.add(value.strip())
            elif key in RUN_ID_LIST_KEYS and isinstance(value, list):
                refs.runs.update(v.strip() for v in value if isinstance(v, str) and v.strip())
            elif key in DATE_KEYS and isinstance(value, str) and _DATE_RE.match(value.strip()):
                refs.dates.add(value.strip()[:10])
            elif key in DATE_LIST_KEYS and isinstance(value, list):
                refs.dates.update(v.strip()[:10] for v in value if isinstance(v, str) and _DATE_RE.match(v.strip()))
            elif key == "normalized_row" and isinstance(value, dict):
                d = value.get("trade_date") or value.get("date")
                if isinstance(d, str) and _DATE_RE.match(d.strip()):
                    refs.dates.add(d.strip()[:10])
            elif key == "points" and isinstance(value, list):
                for point in value:
                    ev = point.get("event_time") if isinstance(point, dict) else None
                    if isinstance(ev, str) and _DATE_RE.match(ev.strip()):
                        refs.dates.add(ev.strip()[:10])
            elif key == "observations" and isinstance(value, list):
                refs.dates.update(filter(None, (_session(r.get("event_time")) for r in value if isinstance(r, dict))))
            elif key == "turnover_by_session" and isinstance(value, dict):
                refs.dates.update(filter(None, map(_session, value)))
            elif key == "last_futures_mark_session_date":
                refs.dates.update(filter(None, [_session(value)]))
            elif key == "performance_window" and isinstance(value, dict):
                refs.dates.update(filter(None, (_session(r.get("as_of")) for r in value.get("values") or []
                                                if isinstance(r, dict))))
            _walk(value, refs, depth + 1)


def _identity(st: os.stat_result) -> tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _documents(path: Path) -> Iterator[Any]:
    """The JSON documents of one file, read from one handle that must still be the file at ``path`` afterwards."""
    try:
        with open(path, "rb") as handle:
            before = os.fstat(handle.fileno())
            raw = handle.read(MAX_FILE_BYTES + 1)
        after = os.stat(path)
    except FileNotFoundError as exc:
        raise _FileChanged(f"pin evidence file vanished: {path}") from exc
    except OSError as exc:
        raise PinSourceUnavailable(f"pin evidence file unreadable: {path}: {exc}") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise PinSourceUnavailable(f"pin evidence file over {MAX_FILE_BYTES} bytes: {path}")
    if _identity(before) != _identity(after):
        raise _FileChanged(f"pin evidence file changed while it was read: {path}")
    try:
        text = raw.decode("utf-8")
        if path.suffix == ".jsonl":
            for line in text.split("\n"):
                if line.strip():
                    yield json.loads(line)
        else:
            yield json.loads(text)
    except ValueError as exc:
        raise PinSourceUnavailable(f"pin evidence file is not readable JSON: {path}: {exc}") from exc


class PinSource:
    """Read only. One call = one scan; nothing is cached or written."""

    def __init__(self, paths: Iterable[str | Path], *, run_files_root: str | Path | None = None) -> None:
        entries = [str(p).strip() for p in paths if str(p).strip()]
        self.paths = tuple(Path(p) for p in entries if not p.startswith("!"))
        self.excluded = tuple(p[1:] for p in entries if p.startswith("!"))
        # Market data store root: the date partitions that hold a pinned run's ``tw_price_daily`` run files are
        # pinned dates too (the recorded evidence names runs, rarely dates).
        self.run_files_root = Path(run_files_root) if run_files_root else None

    @classmethod
    def from_env(cls, environ: Any = None, *, run_files_root: str | Path | None = None) -> "PinSource":
        raw = str((environ if environ is not None else os.environ).get(PIN_PATHS_ENV, "") or "")
        return cls((p for p in raw.split(os.pathsep) if p.strip()), run_files_root=run_files_root)

    def _run_file_dates(self, run_ids: frozenset[str]) -> set[str]:
        root = self.run_files_root
        if root is None or not run_ids:
            return set()
        dirs: list[Path] = []
        norm = root / "normalized" / "tw_price_daily"
        if norm.is_dir():
            dirs += [d for d in norm.glob("date=*") if d.is_dir()]
        raw = root / "raw"
        if raw.is_dir():
            dirs += [d for d in raw.glob("*/tw_price_daily/date=*") if d.is_dir()]
        out: set[str] = set()
        for d in dirs:
            day = d.name[len("date="):]
            if not _DATE_RE.match(day):
                continue
            try:
                names = {n.split(".", 1)[0] for n in os.listdir(d)}
            except OSError as exc:
                raise PinSourceUnavailable(f"run file partition unreadable: {d}: {exc}") from exc
            if names & run_ids:
                out.add(day[:10])
        return out

    def _matches(self, directory: Path, pattern: str) -> list[Path]:
        if not directory.is_dir():
            raise PinSourceUnavailable(f"pin evidence path not found: {directory}")
        try:
            with os.scandir(directory) as entries:
                return sorted(directory / e.name for e in entries if fnmatch.fnmatchcase(e.name, pattern) and e.is_file())
        except OSError as exc:
            raise PinSourceUnavailable(f"pin evidence directory unreadable: {directory}: {exc}") from exc

    def _files(self) -> list[Path]:
        files: list[Path] = []
        for root in self.paths:
            if any(c in root.name for c in "*?["):
                found = self._matches(root.parent, root.name)
            elif root.is_file():
                found = [root]
            elif root.is_dir():
                found = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl"))
            else:
                raise PinSourceUnavailable(f"pin evidence path not found: {root}")
            files.extend(p for p in found if not any(fnmatch.fnmatchcase(p.name, x) for x in self.excluded))
            if len(files) > MAX_FILES:
                raise PinSourceUnavailable(f"pin evidence has more than {MAX_FILES} files")
        return list(dict.fromkeys(files))

    def _scan(self) -> tuple[_Refs, int]:
        for attempt in range(1, SCAN_ATTEMPTS + 1):
            refs = _Refs()
            try:
                files = self._files()
                for f in files:
                    for doc in _documents(f):
                        _walk(doc, refs)
                return refs, len(files)
            except _FileChanged as exc:
                if attempt == SCAN_ATTEMPTS:
                    raise PinSourceUnavailable(f"{exc} ({SCAN_ATTEMPTS} attempts)") from exc
        raise AssertionError("unreachable")

    def _dataset_dates(self, datasets: dict[str, str]) -> set[str]:
        if not datasets:
            return set()
        first = sorted(datasets)[0]
        if self.run_files_root is None:
            raise PinSourceUnavailable(f"unresolved dataset reference {first}: no market data store root")
        manifests = self.run_files_root / DAILY_BARS.dataset / "_manifest"
        stored = sorted(p.name[len("date="):-len(".json")] for p in manifests.glob("date=*.json"))
        out: set[str] = set()
        for dataset_id, end in sorted(datasets.items()):
            if end not in stored:
                raise PinSourceUnavailable(
                    f"unresolved dataset reference {dataset_id}: trade day {end} is not in the daily bars store")
            out.update(stored[:stored.index(end) + 1][-GOVERNED_WINDOW_DAYS:])
        return out

    def read(self, *, with_dates: bool = True) -> PinSet:
        if not self.paths:
            raise PinSourceUnavailable(f"pin_source_not_configured: set {PIN_PATHS_ENV} to the gate proof and paper evidence paths")
        refs, count = self._scan()
        if refs.unresolved:
            raise PinSourceUnavailable(f"unresolved dataset reference ({len(refs.unresolved)}): {sorted(refs.unresolved)[0]}")
        runs = frozenset(refs.runs)
        dates = set(refs.dates)
        # Receipt retention may skip run-file discovery, but must reject unresolved dataset pins too.
        dataset_dates = self._dataset_dates(refs.datasets)
        if with_dates:
            dates |= self._run_file_dates(runs) | dataset_dates
        return PinSet(runs, frozenset(dates), count, tuple(str(p) for p in self.paths), frozenset(refs.datasets))

    # The callable ``JsonlIngestScheduleStore(pinned_run_ids=...)`` takes; it raises when unresolved.
    def run_ids(self) -> frozenset[str]:
        return self.read(with_dates=False).run_ids

    def trade_dates(self) -> frozenset[str]:
        return self.read().trade_dates

    def health(self) -> dict[str, Any]:
        try:
            pins = self.read()
        except PinSourceUnavailable as exc:
            return {"resolved": False, "reason": str(exc)}
        return {"resolved": True, "pinned_run_id_count": len(pins.run_ids),
                "pinned_trade_date_count": len(pins.trade_dates), "pinned_dataset_count": len(pins.dataset_ids),
                "files_read": pins.files_read}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Print the pinned ingest run ids and trade dates (read only).")
    ap.add_argument("--path", action="append", default=[], help="evidence file or directory (default: $%s)" % PIN_PATHS_ENV)
    ap.add_argument("--run-files-root", help="market data store root: date partitions of pinned runs' run files are pinned dates")
    ap.add_argument("--dates-out", help="write the JSON list of pinned trade dates (input of cleanup_market_run_files --pinned-dates)")
    ap.add_argument("--run-ids-out", help="write the JSON list of pinned ingest run ids")
    args = ap.parse_args(argv)
    source = (PinSource(args.path, run_files_root=args.run_files_root) if args.path
              else PinSource.from_env(run_files_root=args.run_files_root))
    try:
        pins = source.read()
    except PinSourceUnavailable as exc:
        print(json.dumps({"resolved": False, "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    if args.dates_out:
        Path(args.dates_out).write_text(json.dumps(sorted(pins.trade_dates)), encoding="utf-8")
    if args.run_ids_out:
        Path(args.run_ids_out).write_text(json.dumps(sorted(pins.run_ids)), encoding="utf-8")
    print(json.dumps(pins.to_dict(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
