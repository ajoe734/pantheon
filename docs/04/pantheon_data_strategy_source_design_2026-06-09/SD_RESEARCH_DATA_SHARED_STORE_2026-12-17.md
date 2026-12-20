# Research data: one shared, immutable copy in GCS

Design for RC3 ("Nobody owns data volume"), written 2026-12-17 by the coordinator session `2dc972b7`
at the operator's request. Facts are from `origin/dev` `582a677dd` and read-only hosted measurements of
2026-12-17 11:2xZ (`~/claude-evidence/inventory/research-store-shape-20261217.txt` on the development host).
This design creates no bucket, changes no IAM, uploads nothing and deletes nothing.

## 1. Operator decisions

| When | Decision |
|---|---|
| 2026-12-15 (conversation `d10d818c`) | The archive bucket lives in the production project `pantheon-prod-20260902`, "because that is the future production area". |
| 2026-12-16 02:11Z (conversation `2dc972b7`) | Research data is stored in GCS. Test, production and the development host share the same copy, and the data must not be modified. Copies scattered across machines are not acceptable. |
| 2026-12-17 (conversation `2dc972b7`, approved as proposed) | (1) Raw files and derived research data go to GCS, create-only, never overwritten. (2) An error is fixed by publishing a new version; every research run records the version it read. (3) Each machine keeps only a cache that can be deleted and fetched again. (4) Ledgers, orders, persona records and other runtime state stay per environment. (5) Social posts are kept at most 90 days and deleted at expiry; whether news full text, papers and 1-minute bars are included is an open operator decision (section 9). |

Billing: `pantheon-prod-20260902` bills again since 2026-12-17 01:22Z (billing session `5c5c27d5`). Its
billing account differs from the dev project's, so storage and operations of this bucket are billed to the
production project even when dev reads them. Hosted dev and the development host are both in `asia-east1-b`;
a bucket in `asia-east1` costs them no network egress.

This design implements two existing decisions instead of adding a new mechanism:

- `DATASET_VERSION_AND_REPLAY_POLICY.md` (repository root) section 2: a `DatasetVersion` is an immutable, checksummed manifest
  of raw, normalized and feature datasets; any change needs a new version id; `retired` versions stay
  readable; replay of a frozen version gives identical results. The code never implemented it.
- `docs/plans/system-simplification-20260906/storage-topology-decision.md` (OSS-INFRA-CHOICE-001): GCS is
  the one object-store backend; objects carry the custom metadata `pantheon_sha256` and are checked
  against it on read.
- `MARKET_DATA_COMPLETION_PLAN_2026-06-11.md` L85 and L111: raw payloads land in object storage.

## 2. What is wrong today

1. **The store is rewritten in place.**
   - `DailyBarsStore` writes a new generation per day, replaces the manifest with `os.replace` and unlinks
     the old parts (`services/source_ingestion/daily_bars_store.py:1206-1213`). `restamp_available_time`
     (:1127-1164), `complete_day_values`, `repair_venue_captures`, `remove_rows`, `delete_day` and
     `_upgrade_manifest` (:1312-1326) also change existing days.
   - `KeyedDatasetStore` lets a newer row win on key collision and unlinks the old part (:2472-2536).
   - `scripts/delete_expired_warrants.py` rewrites run files.
   - Consequence: a past dataset id cannot be re-derived. `governed_market_dataset.py:1044-1050` raises
     `snapshot_not_reproducible`, and the 2026-12-11 restamp changed every affected id
     (`docs/deployment/evidence/SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210/evidence.json`).
2. **Each environment keeps its own copy.** Hosted dev, staging and prod each mount their own disk
   (`docker-compose.yml`, `deploy/staging/docker-compose.staging.yml:579/607`, `deploy/production/docker-compose.prod-control.yml:531/559`). The collector host keeps a
   third set of raw bundles. People copy the hosted store to other machines for measurements.
3. **Copies behave differently from the original.** Persisted digests bind file `size`, `mtime_ns` and
   `ctime_ns` (keyed survivorship `binding_digest`, `daily_bars_store.py:2028-2055`; survivorship
   `evidence_digest`, `survivorship_attestation.py:82-87`; `instrument_authority_summary.json`
   (binds name, inode, `mtime_ns` and size, not `ctime_ns`), `runtime.py:494-505`; in
   `services/execution/lean_runtime/instrument_candidates.py` the date-directory mtimes in a cache key (:440) and
   the manifest directory mtime as `store_version` (:496)). A copy invalidates all 705 keyed
   survivorship summaries and the load needs about 240 MiB more. `snapshot_universe.py:423-436` uses a file
   mtime as the observed time, and `daily_bars_completion.py:169` orders files by mtime, so a copy can also
   change results.
4. **Duplicates.** `normalized/tw_price_daily` (14.6 GB) and `normalized/tw_institutional_flow` (2.6 GB)
   repeat rows held in `daily_bars` (251 MB) and `keyed/tw_institutional_flow` (90 MB). Retiring them is
   blocked because readers still read them.
5. **No storage abstraction.** About 40 non-test modules build paths into the store directly and rely on
   POSIX (`fcntl.flock`, `os.replace`, glob, stat). There is no backend interface.

## 3. Model: working store plus published versions

The existing POSIX store on hosted dev stays the **working store**: ingest, completion and repairs keep
running there. It is a build area, like a Git working tree. The authoritative record is the set of
**published versions** in GCS, like Git commits.

- A **publish** reads the working store, uploads every file whose content is not yet in the bucket, and
  then writes one version manifest. Nothing already in the bucket is overwritten or deleted.
- A **reader** names a version. A materializer fetches that version's files into a local cache and exposes
  them as a read-only directory with the same layout as today. Existing readers keep their POSIX code; only
  the root path they are given changes.
- A **correction** (restamp, completion, repair, removal) changes the working store and ends with a new
  published version whose reason names the task. The previous version stays readable, so every old run can
  be replayed against the exact data it saw.

This keeps the 40 modules unchanged and still gives one immutable shared copy. A full object-store backend
for every reader is not needed and is not part of this design.

## 4. Bucket

| Setting | Value |
|---|---|
| Project and location | `pantheon-prod-20260902`, `asia-east1`, Standard class |
| Access | Uniform bucket-level access; public access prevention enforced |
| Writer | One identity per writing environment (today the hosted dev VM's attached service account) with `roles/storage.objectCreator` on this bucket only: it can create but cannot overwrite or delete. No key files. |
| Readers | `roles/storage.objectViewer` on this bucket for hosted dev, staging, prod and the development host identities. |
| Retention | A bucket retention policy of 2,555 days (the daily-bar retention) set **unlocked** first. Locking it is irreversible and is a separate operator decision. |
| Not in this bucket | Personal data with a deletion deadline (social posts, 90 days), ledgers, orders, persona and runtime state. |

Layout:

```
objects/sha256/<first two hex>/<sha256>          file content, create-only, metadata pantheon_sha256
versions/<family>/<version_id>.json              DatasetVersion manifest, create-only
verified/<family>/<version_id>.json              verification record, create-only
raw/collector/v1/<source>/<date>/<batch>.tar.gz  raw collector batches (section 7)
```

- Every upload uses the precondition `if_generation_match=0`. A precondition failure means the name already
  exists; for `objects/` that is success only if the existing object's `pantheon_sha256` equals the
  expected value, otherwise it is a hard error.
- There is no mutable "latest" pointer. Version ids sort by time; "latest verified" is the greatest id that
  has a `verified/` record.

## 5. DatasetVersion manifest

One family to start, `tw-market` (the market data store). Fields follow `DATASET_VERSION_AND_REPLAY_POLICY.md`
section 2.1 where they apply:

- `dataset_version_id`: `dv-<YYYYMMDDTHHMMSSZ>-tw-market-<first 12 hex of the manifest checksum>`.
- `state`: always `frozen` when written. Retirement is a separate create-only record, never an edit.
- `parent_version_id`, `created_at`, `writer` (service, image git sha, host), `reason`
  (`initial_import` | `scheduled` | `correction:<task id>`), `known_defects` (free text list).
- `datasets`: one entry per dataset (for example `daily_bars`, `keyed/tw_institutional_flow`,
  `normalized/tw_index_daily`): the `sha256` of that dataset's file list, its file count and bytes, and for
  duplicated datasets `duplicate_of`. A dataset file list is stored as an ordinary content-addressed object
  (`path` relative to the store root, `sha256`, `size` per file, sorted by path, gzip-compressed). An
  unchanged dataset keeps the same list hash, so a new version re-uploads nothing for it. This is the
  manifest-list pattern of Apache Iceberg; with about 45 datasets a version manifest is a few KB.
- `dataset_digests`: the content digests the store already computes (daily-bar per-day `content_digest`), so
  a `gmd-` id can be re-derived from the manifest alone.
- `checksum`: SHA-256 of the canonical manifest body without this field.

Contents of `tw-market`: everything under the store root except `raw/` (section 7), operational state
(`state/`, `progress/`, `receipts/`, `*_stage/`, `*.on`, lock and `.tmp` files), and the social and news
datasets (`keyed/collector_social_posts`, `normalized/collector_social_posts`,
`normalized/collector_news_articles`) pending section 9. The duplicated normalized datasets are included
while readers still read them and marked `duplicate_of`; a later version stops listing them once readers
moved, and old versions keep them.

A version must be internally consistent: for each date of a dataset with a per-date manifest, the manifest
and the parts it names are read as one set (under the store's existing lock, or re-read until stable), so a
version never mixes two generations of one day.

## 6. Readers and the cache

- `materialize(version, backend, cache_root, datasets, cap_bytes=None)` fetches only the named datasets of one version into
  `<cache>/objects/sha256/...` (verified against `sha256` after download, mode 0444) and builds
  `<cache>/versions/<version_id>/<path>` from hard links, directories 0555, with a `.complete` marker
  written last and a `.research_store_version.json` file at its root.
- The cache has a size cap (default 10 GiB, configurable). Eviction removes the least recently used version
  directories that no process holds open (shared lock), then objects with no remaining links. Deleting the
  whole cache is always safe.
- Readers are given the materialized directory as their store root (`GOVERNED_MARKET_STORE_ROOT` and the
  other root variables). Research runs record `store_version_id` next to the `gmd-` id they already record.
  A run that reads the working store records `working:<host>` instead.
- The development host, tests and measurements use the materializer. Copying a hosted store by hand is no
  longer done.

### 6.1 Getting data for a test or measurement

Tests and measurements must obtain real data only through the materializer. Keep synthetic fixtures
local. Record the resolved version even when requesting `latest-verified`, then use that exact id for
replays. Set `PUBLISHED` to an authorized local publisher backend
and `VERSION` to its exact `dataset_version_id`. Use a dedicated, disposable POSIX cache outside the
backend, with hard links and directory locks on one filesystem. This command prepares two datasets.

```sh
CACHE=$(mktemp -d)
python3 -m services.source_ingestion.research_store.materialize \
  --backend "local:$PUBLISHED" --cache "$CACHE" --version "$VERSION" \
  --dataset daily_bars --dataset keyed/tw_institutional_flow
```

The command prints the directory. Repeat `--dataset` for each dataset. Omitting it selects the entire
version, which can exceed the default cap. A warm call still fetches the version manifest and selected
lists, then hashes the cached payloads. It needs access to the backend. `gcs:<bucket>` uses the same
backend interface when provisioned. P0 tests use only local publications.

A CLI process releases its lock on exit. For a concurrent reader, keep the Python context open through
the last read, including any subprocess. This example uses the same shell variables.

```sh
python3 - "$PUBLISHED" "$CACHE" "$VERSION" <<'PY'
import subprocess
import sys
from services.source_ingestion.research_store.backends import LocalDirBackend
from services.source_ingestion.research_store.materialize import materialize

source, cache, version = sys.argv[1:]
with materialize(version, LocalDirBackend(source), cache, ["daily_bars"]) as root:
    subprocess.run(["cat", root / ".research_store_version.json"], check=True)
PY
```

The marker gives `store_version_id`, the sorted selection and the manifest checksum. Only one selection
occupies a version directory. A different selection replaces it under the writer lock after all payload
checks and links succeed. While the old selection is pinned the caller gets `BlockingIOError` and can
retry after release. Never point a writer or a summary rebuild at this directory.

Both the API and `--version latest-verified` select the greatest published id with a usable record in
`verified/tw-market/`. The reader requires a nonblank verifier and a nonnegative integer
`counts.objects_checked`. It accepts older records with just these fields. All supplied counts must be
nonnegative integers and any repeated family and id must match the name. Selection fails if no candidate
qualifies. An explicit id checks the selected content and makes no claim of whole-version verification.

To verify a concrete publication, pass a stable verifier identity to the Python API.

```python
from services.source_ingestion.research_store.verify import verify

created = verify(backend, "tw-market", version_id, cache_root, verifier="offline-ci")
```

Every call runs `check_version`. It validates the version manifest and dataset lists, and checks the
backend's SHA-256 for each list and distinct payload across all datasets. This uses `pantheon_sha256`
metadata for GCS and hashes local files for the directory backend. Only `daily_bars` needs a materialized
view to recompute each daily digest and compare it with both the day manifest and `dataset_digests`.
Only after success does `verify` call `Backend.put_if_absent` for `verified/<family>/<version_id>.json`.
The canonical JSON plus one newline contains `dataset_version_id`, `family`, `verifier` and `counts`
(`datasets`, logical `files` and `bytes`, distinct `objects_checked`). Creation returns `True`, a byte-identical
retry returns `False` and different content raises `BackendConflict`. Corrections require a new version.

For survivorship checks, select `daily_bars`, `lineage`, `keyed/tw_trading_holidays`,
`keyed/tw_trading_suspension` and `keyed/tw_market_status_capture` together. The reader validates
the published summaries against the linked parts. It can reuse them without scanning legacy
`normalized/` files or rebuilding partitions.

The `gmd-` snapshot depends on the selected window of daily digests and the market policy. The
`store_version_id` identifies the publication read for this run, including on reused template search
attempts. A card's `compiled_dataset_ref` can refer to an earlier snapshot. Only a missing marker
yields `working:<hostname>`. An unreadable or malformed marker stops the read.

Run the two offline replay checks from the repository root with the research test dependencies installed.

```sh
python3 -m pytest -q \
  services/source_ingestion/tests/test_research_store_materialize.py::test_verified_pin_reuses_published_keyed_survivorship \
  services/research/tests/test_research_store_pinned_reads.py
```

### 6.2 Local cache budget

Only an explicit invocation writes to the cache. There is no scheduled fetch. Each distinct uncached
payload costs its file size once, plus one hard link per path and two small metadata files per version.
For scale, the two datasets above total roughly 341 MB on hosted dev. Section 8 estimates 1 to 3 MB of
new content per trading day across all datasets. Storing another version adds directory entries even
for unchanged files. Repeating the same selection adds no payloads. Each call temporarily stages one
manifest or compressed list at a time and updates the version directory mtime for LRU.

`RESEARCH_STORE_CACHE_MAX_BYTES` sets the limit in bytes (default 10 GiB). The API's `cap_bytes`
overrides it. The limit counts unique payload bytes, excluding filesystem metadata, version descriptors
and temporary files. Leave room for the incoming selection until eviction. An oversized selection fails
before cache writes. If pins prevent eviction, release them and retry. To trim, call
`evict_cache(cache_root, 0)` and inspect `locked` and `bytes_used`. A later materialization clears abandoned
staging trees. Remove the dedicated cache only once all readers and writers have exited.

### 6.3 Verification record budget

Verification runs on demand and has no scheduled writes. Each verified version adds one record. Three
local synthetic publications with verifier `offline-ci` measured 180, 181 and 181 bytes. At the scale in
section 8, encoding 45 datasets, 59,747 files, 18,870,000,000 bytes and 59,747 distinct objects with the
same identity gives 196 bytes. At one changed publication per hour that is 24 records and 4,704 bytes
per day. Size varies with the identity and count widths. The planned 2,555-day retention in section 4
sets a minimum. There is no automatic deletion or total size cap. Temporary record files are removed
on exit and verification reuses the cache in section 6.2.

## 7. Raw files

The raw part follows the existing design `~/claude-evidence/market-raw-gcs-design-20261215/DESIGN.md`
(market-data owner `cb4f6795`, 2026-12-15): verified collector batches packed per batch with their file list
and hashes, uploaded under `raw/collector/v1/...` by an append-only identity on dev, a second copy packed in
place on the collector host because billing has been stopped four times, and local deletion only when GCS
has the batch, the collector host has it and a read-back of the day succeeded. That design's line
"derived data, ledgers and databases stay per environment" is replaced by this document for derived research
data. Its open operator questions (expired warrants, start, collector build cache) stay with its owner.

## 8. Cost and runtime budget (estimates; each task measures its own)

| Item | Now | Growth |
|---|---|---|
| `tw-market` first import | 18.87 GB, 59,747 files (of which `normalized/tw_price_daily` 14.6 GB in 9,867 files, `normalized/tw_institutional_flow` 2.6 GB) | |
| New content per trading day | | about 1 to 3 MB of new day partitions (daily_bars about 0.5 MB, keyed and features about 0.5 MB, normalized run files the rest; to be measured) |
| Manifests | first import: about 45 dataset file lists, about 9 MB before compression in total | per publish: a few KB plus the lists of the datasets that changed (the daily_bars list is about 0.2 MB); at most one publish per hour and only when content changed |
| Raw collector batches (DESIGN.md) | 2.1 GiB compressed | about 24 MB a day |

At US$0.02 per GiB-month (asia-east1 Standard), about 21 GiB costs about US$0.42 a month; the first import is
about 60,000 create operations (about US$0.30 once). Measured on hosted 2026-12-17: 59,747 files and
18.87 GB in the `tw-market` scope of section 5.

## 9. Open operator decisions

1. News full text and papers (copyright concern), and 1-minute bars (own two-year retention): include in the
   bucket or not.
2. Social posts: not in this bucket. Either a separate bucket with a 90-day lifecycle deletion, or kept only
   on the hosts as today.
3. Locking the retention policy (irreversible).
4. From DESIGN.md: expired warrants in the raw archive; starting the raw steps; clearing the collector's
   Docker build cache.

## 10. Phases

| Phase | Content | Needs |
|---|---|---|
| P0 | `RESEARCH-STORE-CONTENT-DIGESTS-20261217`: persisted digests and observed times stop depending on file times. `RESEARCH-STORE-PUBLISH-VERSIONS-20261217`: this document in the repo, the create-only backends and the publisher, flag off. `RESEARCH-STORE-PINNED-READ-CACHE-20261217`: materializer, cache cap, verification records, version recorded in research runs, flag off. | nothing in the cloud |
| P1 | Create the bucket and IAM; publish the current hosted store as `initial_import` with its known defects (fetch-day `available_time` of `tw_index_daily` and `tw_institutional_flow`, missing TPEx flow history, revenue and statements for 2 of 55 filers); verify it; then publish hourly. | operator approval of bucket, IAM and first upload |
| P2 | The development host and tests read pinned versions; list and remove local hand copies. | deletion list shown to the operator first |
| P3 | Hosted dev readers read materialized versions; data repairs publish corrections instead of rewriting; the two read-write mounts of the store (strategy-distillation-worker `docker-compose.yml:593`, alpha-replication-worker :675) become read-only or move to the cache. | |
| P4 | Staging and prod readers use the same bucket; their own market-data disks become caches; raw steps of DESIGN.md. | prod VM running (stopped since 2026-12-11) |

## 11. Residual findings recorded here

- `PANTHEON_FEATURE_FILES` defaults to on in code (`market_data_storage.py:95-98`) while the comment at :55
  says off.
- The training `DatasetVersion` id includes absolute local URIs
  (`services/training-session/source_dataset_authority.py`, about :386-421), so the same data gets a
  different id on another host.
