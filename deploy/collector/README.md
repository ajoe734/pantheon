# Third-Location Collector Stack (`deploy/collector/`)

This directory contains the self-contained configuration, container stack, systemd schedules, and Python implementation for Pantheon's third-location external knowledge collector host (`SD-STRATEGY-DISCOVERY-SOURCES-20261110` §6, `DEV_PLAN_STRATEGY_DISCOVERY_2026-11-10` §1–§2).

---

## 1. Security & Operational Boundary

1. **Isolated Provider & Billing**: Provision the host on a non-GCP provider (e.g., DigitalOcean Singapore 2 vCPU / 4 GB droplet or Hetzner Singapore CPX22) under the operator's separate account and payment method, never linked to GCP billing.
2. **Zero GCP / Pantheon Credentials**: Never place any GCP service account key, Pantheon database credential, or Pantheon control-plane secret on this host.
3. **Pull-Only Interface**: This host never calls Pantheon. It writes raw files and verifiable manifests under `/var/lib/pantheon-collector/bundles/` and serves them read-only over HTTPS (`443/tcp`) behind a bearer token (`COLLECTOR_BUNDLE_TOKEN`).
4. **Hard Start-Up Safety Gate**: Start-up (`validate-config`) fails closed if stealth fetching, Cloudflare/Turnstile bypass, proxy rotation, CAPTCHA solving, or logged-in sessions/cookies are enabled anywhere in `fetch-policy.json` or the environment.
5. **Personal Data Protection (Taiwan PDPA Art. 19)**:
   - Collection purpose is fixed to `"aggregate market attention and sentiment research"`.
   - Author handles are replaced on the collector host by `HMAC-SHA256(salt, platform + "+" + handle)` using a host-local salt (`/etc/pantheon-collector/author_hmac.salt`) that never leaves the host.
   - Display names, avatars, follower lists, and profile pages are stripped and never written to disk.
   - Raw bundles older than 90 days are automatically pruned (`pantheon-collector-prune.timer`). Only the market and
     macro sources in `archive_sources` differ, none of which holds personal data: see "Packing old market bundles".
6. **Automatic Source Pause**: HTTP `429` pauses immediately for at least 24 hours (or a longer provider `Retry-After`), with `retry_at` in host status; the next timer after that boundary retries automatically. HTTP `403`, login redirects and other repeated blocks still pause after two runs and require a policy change. Legacy pauses caused solely by missing GDELT export files recover automatically; a missing quarter-hour export now emits `partial` with `missing_export_404:<file>` and is skipped without an access-block counter. Independent paper containers serialize arXiv requests and wait three seconds before releasing the shared request lock.

---

## 2. Step-by-Step Installation on a Fresh Linux Host (Ubuntu 24.04 / Debian 12)

### Step 2.1 — Install Docker Engine, Compose Plugin, and UFW Firewall

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg ufw openssl git

# Install Docker Engine and docker-compose-plugin
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# Restrict inbound traffic to SSH (22/tcp) and HTTPS bundle server (443/tcp) ONLY
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
```

### Step 2.2 — Create Data Directories and Host-Local Secrets

```bash
# Data directories for bundles, per-source state, and operator-owned book library
sudo mkdir -p /var/lib/pantheon-collector/{bundles,state,library/books}
# The data root itself must be owned by uid 10001 too: the worker writes status.json at its top level
sudo chown -R 10001:10001 /var/lib/pantheon-collector
sudo chmod 0755 /var/lib/pantheon-collector /var/lib/pantheon-collector/bundles

# Secret directory (root-owned; salt never leaves this host)
sudo install -d -m 0700 /etc/pantheon-collector

# Generate the host-local 32-byte HMAC salt for author handle hashing
openssl rand -hex 32 | sudo tee /etc/pantheon-collector/author_hmac.salt > /dev/null
sudo chown 10001:10001 /etc/pantheon-collector/author_hmac.salt
sudo chmod 0400 /etc/pantheon-collector/author_hmac.salt

# Optional: place non-GCP YouTube Data API v3 and Gemini API keys
sudo touch /etc/pantheon-collector/youtube_data_api_key /etc/pantheon-collector/gemini_api_key
sudo chown 10001:10001 /etc/pantheon-collector/youtube_data_api_key /etc/pantheon-collector/gemini_api_key
sudo chmod 0400 /etc/pantheon-collector/youtube_data_api_key /etc/pantheon-collector/gemini_api_key
```

### Step 2.3 — Copy `deploy/collector/` and Configure `.env`

```bash
sudo mkdir -p /opt/pantheon-collector
# Run from the repo root; the dot-copy carries vendor/security_listing.py (the shared listing module) with the rest
sudo cp -a deploy/collector/. /opt/pantheon-collector/
cd /opt/pantheon-collector
sudo cp .env.example .env
sudo chmod 0600 .env

# Generate the read-only bundle bearer token (copy this value to Pantheon's PANTHEON_COLLECTOR_BUNDLE_TOKEN secret)
BUNDLE_TOKEN="$(openssl rand -hex 32)"
sudo sed -i "s/REPLACE_WITH_OPENSSL_RAND_HEX_32_ON_HOST/${BUNDLE_TOKEN}/" /opt/pantheon-collector/.env
# Edit COLLECTOR_DOMAIN and COLLECTOR_CONTACT_EMAIL in /opt/pantheon-collector/.env
```

### Step 2.4 — Validate Policy and Launch the Container Stack

```bash
cd /opt/pantheon-collector

# Build the worker image (installs from the committed requirements.lock: CPU-only torch, no resolver run)
# and verify start-up policy checks
sudo docker compose build collector-worker
sudo docker compose run --rm collector-worker --policy-file /app/fetch-policy.json validate-config

# Start the unmodified RSSHub container, the reader of packed raw files and the HTTPS Caddy bundle server
sudo docker compose up -d rsshub bundle-reader bundle-server
```

> **Changing the Caddyfile:** `bundle-server` bind-mounts `Caddyfile` as a single file, which pins the old inode.
> After any edit (including `git pull`), run `sudo docker compose up -d --force-recreate bundle-server`; a plain
> `restart` or `caddy reload` keeps serving the old file. The token check must stay inside `route { }` because Caddy
> otherwise orders `handle` (file_server) before `respond`, which once served files without a token.

The data root is mounted whole at `/data` in the worker (`docker-compose.yml`) and read-only at `/srv/collector`
in Caddy, so `status.json` and `bundles/` written by the worker are what the bundle server serves. Set
`COLLECTOR_GEMINI_MODEL` in `.env` to a model your key can list (default `gemini-2.5-flash`). Source runs are
rate-limited for real (GDELT waits 5 s between requests).

### Step 2.5 — Install and Enable Systemd Timers

Sources enabled in `fetch-policy.json` with `cadence_seconds < 21600` use
`pantheon-collector-hourly@.timer`: currently `collector-gdelt` and
`collector-news-rss` (both 3600 seconds). It fires every hour at `:15`, with
one-second accuracy and no randomized delay. Both timer templates invoke the
existing `pantheon-collector@<source>.service`.

All other enabled sources retain the unchanged six-hour
`pantheon-collector@.timer` (`00/6:15:00`, up to 300 seconds of randomized delay).
When changing the policy, update these source lists and ensure the chosen timer
is at least as frequent as each source's cadence; a cadence below one hour
requires a faster timer. The commands below also migrate an existing installation:
stop and disable the alternate timer before enabling the chosen timer, so each
source has exactly one active source timer.

GDELT still fetches only the single latest 15-minute export per run; hourly
scheduling does not provide backfill or full coverage of all 15-minute exports.

The copy below also installs `pantheon-collector-pack.timer`. Do not enable it here: follow
"Packing old market bundles", which checks the reader first.

```bash
sudo cp /opt/pantheon-collector/systemd/pantheon-collector*.service /etc/systemd/system/
sudo cp /opt/pantheon-collector/systemd/pantheon-collector*.timer /etc/systemd/system/
sudo systemctl daemon-reload

# Enable the daily 90-day bundle pruner
sudo systemctl enable --now pantheon-collector-prune.timer

# Hourly sources: stop their old six-hour timers before enabling the faster ones.
for src in \
  collector-gdelt \
  collector-news-rss; do
  sudo systemctl disable --now "pantheon-collector@${src}.timer"
  sudo systemctl enable --now "pantheon-collector-hourly@${src}.timer"
done

# Six-hour timers for the remaining enabled sources (PTT mirrors stay disabled per O-11; collector-tw-macro-dgbas is disabled
# because www.stat.gov.tw serves a Cloudflare challenge, see `disabled_reason` in fetch-policy.json)
for src in \
  collector-tw-macro-cbc \
  collector-tw-macro-ndc \
  collector-tw-twse-t86 \
  collector-tw-twse-price-history \
  collector-tw-twse-index-breadth \
  collector-tw-twse-taiex-history \
  collector-tw-taifex-vix \
  collector-tw-tpex-price-history \
  collector-macro-dbnomics \
  collector-papers \
  collector-paper-arxiv \
  collector-paper-openalex \
  collector-paper-nber-rss \
  collector-tw-threads \
  collector-tw-instagram-popular \
  collector-tw-cmoney-forum \
  collector-tw-ptt-stock \
  collector-youtube-finance \
  collector-youtube-gemini-notes \
  collector-library-books; do
  sudo systemctl disable --now "pantheon-collector-hourly@${src}.timer"
  sudo systemctl enable --now "pantheon-collector@${src}.timer"
done
```

### Step 2.6 — Supply Operator Books and Verify HTTPS Output

1. Place owned or licensed `.pdf` or `.epub` files in `/var/lib/pantheon-collector/library/books/`.
2. Trigger a one-shot run and verify the bundle server over HTTPS:

```bash
sudo systemctl start pantheon-collector@collector-tw-macro-cbc.service

curl -fsSL \
  -H "Authorization: Bearer ${BUNDLE_TOKEN}" \
  "https://${COLLECTOR_DOMAIN}/status.json"

curl -fsSL \
  -H "Authorization: Bearer ${BUNDLE_TOKEN}" \
  "https://${COLLECTOR_DOMAIN}/bundles/index.json"
```

---

## 3. Local Offline Test Suite

All spiders, pollers, manifest hashers, HMAC scrubbers, start-up safety checks, and auto-pause state transitions run offline against captured fixtures in `deploy/collector/tests/fixtures/` with socket connections blocked:

```bash
# requirements.lock is regenerated with the `uv pip compile` command in its header
PANTHEON_PY="$(python3 scripts/dev/provision_python_distribution.py --print-python)"
"$PANTHEON_PY" -m pytest -q deploy/collector
```

## Packing old market bundles (operator decision 2026-12-22)

Bundles of the 15 market and macro sources in `archive_sources` (`fetch-policy.json`) that are older than 30 days get
their `raw/` files moved into one `raw.zip`, verified file by file against the manifest before any loose file is
removed. `manifest.json` and `items.jsonl` stay as they are. Every symbol is kept, expired warrants included. Packed
bundles are kept 730 days. All other sources keep the 90-day rule.

- **Reading.** URLs do not change. Caddy serves the loose file when there is one, otherwise it asks `bundle-reader`
  (the worker image running `serve-bundles`, internal network only, read-only) after its own method and token checks.
  Body, `Content-Type` and `Content-Length` are the same; `ETag`, `Last-Modified` and range requests exist only for
  loose files (the dev intake uses none of them). If `bundle-reader` is down, packed raw files answer 502.
- **Job.** `pantheon-collector-pack.timer`, daily 04:30 host time, one hour after the pruner: at most 200 bundles and
  3600 seconds per run, nice 19 and idle IO. It stops itself on weekdays 14:40-23:05 Taipei and while a close capture
  runs, and does not start while `bundle-reader` is not running.
- **Failures.** A bundle that does not verify stays loose, is listed in the job output and makes the unit fail (exit 2).
  The pruner never deletes an unpacked bundle of a listed source; it reports it as `unpacked_retained_paths`.

**Install on the host (needs its own operator approval; the timer is the switch).** Run from a checkout of the merged
commit, outside weekdays 14:40-23:05 Taipei. Compare host-local changes to `fetch-policy.json` before copying over them.

```bash
# 1. Keep the current files and image for rollback, then copy the new files and build
sudo docker tag pantheon-collector-worker:1.0.0 pantheon-collector-worker:previous
sudo cp -a /opt/pantheon-collector "/opt/pantheon-collector.before-pack-$(date -u +%Y%m%dT%H%M%SZ)"
sudo cp -a deploy/collector/. /opt/pantheon-collector/
cd /opt/pantheon-collector
sudo docker compose build collector-worker
sudo docker compose run --rm collector-worker --policy-file /app/fetch-policy.json validate-config

# 2. Start the reader first, then recreate Caddy so that it loads the new Caddyfile
sudo docker compose up -d bundle-reader
sudo docker compose up -d --no-deps --force-recreate bundle-server

# 3. Pack one bundle by hand, then read one of its raw files over HTTPS (needs jq). The last command must print OK.
df -m /var/lib/pantheon-collector
sudo docker compose run --rm collector-worker --policy-file /app/fetch-policy.json --root-dir /data \
  pack-bundles --max-bundles 1
cd /var/lib/pantheon-collector
PACKED="$(dirname "$(find bundles -name raw.zip | head -n 1)")"
RAW="$(jq -r '.items[0].raw_path' "$PACKED/manifest.json")"
SUM="$(jq -r '.items[0].content_sha256' "$PACKED/manifest.json")"
curl -fsS -H "Authorization: Bearer ${BUNDLE_TOKEN}" "https://${COLLECTOR_DOMAIN}/$PACKED/$RAW" -o /tmp/packed-raw
echo "$SUM  /tmp/packed-raw" | sha256sum -c -

# 4. Only after OK: install the units, do one full run, then enable the daily timer
sudo cp /opt/pantheon-collector/systemd/pantheon-collector-pack.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start pantheon-collector-pack.service
sudo journalctl -u pantheon-collector-pack.service -n 60 --no-pager
sudo systemctl enable --now pantheon-collector-pack.timer
```

If step 3 does not print `OK`, stop: do not enable the timer. The one packed bundle is intact in its `raw.zip`. Record
from the first run: `packed_count`, `freed_disk_bytes`, `failed_count` with `failures`, and `df -m` before and after.
`status: stopped` with `bundle_limit` or `time_limit` is normal while the backlog is worked off over several days.

After every later image build also run `sudo docker compose up -d --force-recreate bundle-reader`.

**Turning it off.** `sudo systemctl disable --now pantheon-collector-pack.timer` stops packing. Once anything is packed,
keep `bundle-reader`, the Caddyfile and `archive_sources` in place: without the first two, packed raw files cannot be
read, and a pruner without `archive_sources` (also one from an older image) deletes packed bundles after 90 days.

**Runtime budget** (offline measurement on full-size bundles plus the 2026-12-22 host figures; not a host measurement).
About 55 market bundles and 206 MB of content a day. About 65% of that content is `manifest.json` and `items.jsonl`,
which stay uncompressed (134 MB a day). The raw part compresses 5.6 to 10.9 times, to about 10 MB of `raw.zip` a day.
A packed day therefore keeps about 143 MB instead of about 481 MB on disk, and the first catch-up frees about 16 GB.
**730 days of this is about 115 GB, more than the 78 GB disk**: packing postpones the full disk from February 2027 to
roughly late summer 2027, it does not remove it. Compressing the two metadata files as well would bring it to about
30 GB; that changes the bundle layout and needs its own decision.

## Unchanged trade days are stored once

Applies to every run whose items all carry `trade_date` (no source list, no setting).

- A trade date is unchanged when its `(item id, content_sha256)` set equals the one in the newest complete bundle
  that stored it (`kept_bundles` in `state/collector-state.json`, at most 1,000 dates per source).
- When every date of a complete run is unchanged, no bundle is written. The check is recorded (`checked_at`,
  `checked_run_count`), and `status.json` keeps naming the newest published bundle so hosted can still verify it.
- Once that bundle is 3/4 of a cadence old (18 hours for daily data) a bundle is published again so hosted does
  not judge the source stale: on a trading day this is usually the next morning's 06:15Z run, over a weekend about
  every 18 hours. Its unchanged raw files are hard links; `manifest.json` and `items.jsonl` are new (about 22 MB
  for one TPEx price day, measured on 2026-12-29).
- A changed date writes a bundle. Rows identical to the kept copy of that date are hard links too.
- A kept bundle that is already packed (`raw.zip`) cannot be linked, so its raw files are written again.
- Requests, schedules, spacing and retention are unchanged. Copying the data directory needs `cp -a` or
  `rsync -H`, otherwise the hard links become separate files.

## Warrants: collected while listed, skipped and deleted at expiry

Design of record: `SD_MARKET_DATA_ONE_WRITE_PER_DAY_2026-11-16` section 4.3 (decision B: 抓，到期就刪).
`fetch-policy.json` records `warrants.mode = listed_only` and the allowlist date.

- **Rule.** The exchange listing decides, never a symbol pattern (`WARRANT_SYMBOL_RE` is retired; it missed every
  TPEx warrant `7xxxxx`). A symbol is a warrant if and only if its ISIN-page row is under a warrant category
  header and its CFI starts with `RW`. Listed warrants are collected like any listed security. A code in no
  current listing (an expired warrant, an unknown code) is skipped and counted as `skipped_not_listed_count`.
  The T86, both price-history spiders and the suspension spider take the listing as `symbols_filter`.
- **Where the listing is fetched.** `CollectorRunner.refresh_security_listing(fetch_page, listing_date=...)` fetches
  `https://isin.twse.com.tw/isin/C_public.jsp?strMode=2` and `strMode=4` once per trading day with the same
  `services/source_ingestion/security_listing.py` that hosted uses (stdlib only; the runner imports it, or loads it
  from `PANTHEON_SECURITY_LISTING_MODULE`). The collector image must ship that file (see deployment note below).
  The state file is `<root>/state/security-listing.json`.
- **Fail closed.** If the listing cannot be fetched or parsed the previous allowlist is kept for at most 3 trading
  days; after that price collection raises `listing_unavailable` and fetches nothing. A host whose listing was never initialised collects unfiltered with a logged warning (rollout shadow) until the first `refresh_security_listing` succeeds. While the listing is
  unreadable no symbol is treated as expired and nothing is deleted.
- **Expiry and deletion.** `ListingState.expired_warrants()` is the expired set (warrant whose `last_seen` is older
  than the last successful listing day). `scripts/delete_expired_warrants.py` removes already expired warrants:
  dry run by default, report with digest first, real run only with `--execute --confirm-digest <digest>`.
  Four-digit (ordinary share shaped) symbols go to a review list; daily bars of delisted ordinary shares are kept.
- **Rollback.** `COLLECTOR_WARRANTS_MODE=off` (or `CollectorRunner(warrants_mode="off")`) removes the filter and
  restores the previous behaviour; nothing already stored becomes unreadable (the filter only decides what is
  newly written). Deleted warrant rows are not recoverable by design (nothing is archived).
- **Hosted reads the same listing.** After a successful refresh the runner publishes the state file as
  `<root>/bundles/security-listing.jsonl` (`CollectorRunner.publish_security_listing`, same bytes, replaced in one step,
  at most 20 MB; the live shape of 57,531 rows is about 3.2 MB). The read only bundle server already serves
  `bundles/*`, so hosted reads it through the bundle transport it already uses and never fetches the exchange pages.
  Hosted keeps it as one file replaced per listing day and runs it in `SOURCE_INGEST_SECURITY_LISTING_MODE`
  `off` | `shadow` (default, counts only) | `enforce`.
- **Daily refresh command and timer (COLLECTOR-LISTING-DAILY-REFRESH-20261118).**
  `collector_stack --root-dir /data refresh-listing [--date YYYY-MM-DD]` (default: today, Asia/Taipei) fetches both ISIN
  pages through `PolicyEnforcedFetcher` (collector contact User-Agent, URLs limited to the two `warrants.listing_sources`,
  one connection, >= 5 s apart, no cookies), parses them, replaces `state/security-listing.json`, publishes
  `bundles/security-listing.jsonl` and records `collector-tw-security-listing` in `status.json`. Exit 0 = refreshed,
  already refreshed (same day: no fetch, republishes only if the published copy is missing or differs), or not a trading
  day; exit 2 = failed, previous allowlist kept (fail closed, max 3 trading days). `pantheon-collector-listing.timer`
  runs Mon-Fri 08:30 Asia/Taipei with an idempotent retry at 10:30, both before 13:30 Taipei (05:30Z) and so before that
  day's T86 and price-history collections.
  Enable: `sudo cp systemd/pantheon-collector-listing.* /etc/systemd/system/ && sudo systemctl daemon-reload &&
  sudo systemctl enable --now pantheon-collector-listing.timer`; first run on demand:
  `sudo systemctl start pantheon-collector-listing.service`.
  Rollback: `sudo systemctl disable --now pantheon-collector-listing.timer` stops refreshing (an existing listing then
  goes stale and filtered sources fail closed after 3 trading days); to stop filtering set `COLLECTOR_WARRANTS_MODE=off`
  in the worker environment (immediate, nothing stored becomes unreadable).
  **First filter day.** Until the first successful refresh the host collects unfiltered. From the first collection
  after it succeeds, T86 (`collector-tw-twse-t86`), both price-history spiders and the suspension spider run in
  `listed_only` mode; with the 08:30 timer that is the same trading day. Hosted needs three dated listing days of
  shadow counts after that.
  **Runtime budget.** One file: live shape about 57,531 rows, about 3.2 MB; hard cap 20 MB (`MAX_STATE_BYTES`, refuses
  to publish above). Growth is the net of new warrants (tens of KB per day); expired rows are removed by
  `scripts/delete_expired_warrants.py`. `security-listing.jsonl` is replaced in place each day (temp file + rename), no
  dated copies are kept, so there is nothing to clean up beyond the sweeper.
- **Deployment note.** The build context is the collector directory itself, so the documented host layout
  (`/opt/pantheon-collector`, the systemd `WorkingDirectory`) builds with `docker compose build collector-worker` and
  no context outside it. The image ships `vendor/security_listing.py` at `/app/services/source_ingestion/`; that file
  is a byte-identical copy of `services/source_ingestion/security_listing.py` at the same commit (a test fails on
  drift; refresh with `cp services/source_ingestion/security_listing.py deploy/collector/vendor/`). No host-local
  Dockerfile edit is needed (remove any left from the 2026-11-17 live repair). If the module is missing the loader
  raises a `CollectorConfigError` naming the paths it looked for. The remaining step is scheduling the daily
  `refresh_security_listing` call (Human/Ops).
- **Upgrade and rollback.** From a checkout of the new commit, run the packaging command, which carries the module
  with the collector files, then rebuild:
  `sudo cp -a deploy/collector/. /opt/pantheon-collector/ && cd /opt/pantheon-collector && sudo docker compose build collector-worker`
  (`cp -a deploy/collector/.` is required: `deploy/collector/*` skips dotfiles). Before
  upgrading, keep the current image: `sudo docker tag pantheon-collector-worker:1.0.0 pantheon-collector-worker:previous`.
  Rollback: `sudo docker tag pantheon-collector-worker:previous pantheon-collector-worker:1.0.0`, re-copy the previous
  commit's `deploy/collector/.` into `/opt/pantheon-collector/`, and run `sudo docker compose run --rm collector-worker validate-config`
  (never `build` on rollback, so the retagged image is used).

## Price-history backfill (TWSE / TPEx / T86)

Daily timers fetch only the newest published trading day. History is loaded once with the
`backfill` command: one request per trading day (per-date all-stock page, one connection,
>= `min_interval_seconds` = 5 s apart), one bundle per date (`run_id=backfill-<date>`), each row's
`published_at` is its own trade date so the bundle connector ingests it as point-in-time history.

```
docker compose run --rm collector-worker --policy-file /app/fetch-policy.json --root-dir /data \
  backfill --source collector-tw-twse-price-history --two-years --dry-run   # request count + wall-clock
docker compose run --rm collector-worker ... backfill --source collector-tw-twse-price-history --two-years
# also: collector-tw-tpex-price-history, collector-tw-twse-t86
# ranges: --start-date YYYY-MM-DD [--end-date YYYY-MM-DD] | --trading-days N
```

- Known closures (`collector_stack/tw_exchange_holidays.json`, extend with `--holidays-file`) are never requested.
  An unlisted closure costs one request; the exchange's "no data" answer is recorded as a holiday.
- Resume: completed dates are recorded in `/data/state/backfill/<source>.json`; re-running the same command
  skips them. A block (429/403) or fetch failure stops the run (exit 2) and the date is retried next time.
- `run --source ... --start-date/--end-date/--trading-days` passes the same dates to one ordinary run bundle.
- Two years ≈ 487 requests per source ≈ 41 minutes; all three sources ≈ 123 minutes (run sequentially).

### TPEx institutional-flow history (run by the coordinator)

`collector-tw-tpex-institutional-flow` is the TPEx counterpart of T86: the official 三大法人買賣明細資訊 page, one
request per trading day, every security except warrants and CBBCs. It is `"enabled": false`, has no timer and is not
part of the close capture, so installing it fetches nothing. The backfill reads a separate policy file in which it is
switched on; the installed policy stays unchanged. The coordinator runs these steps on the collector host. Workers and
deployments do not.

The security listing filter is not applied. The listing only knows shares seen since its first refresh, so for past
dates it would drop shares delisted before that and delisted ETFs. Every code on the official page is kept.

1. **Install** from a checkout of the merged commit, outside weekdays 14:40-23:05 Taipei. First compare host-local
   changes to `fetch-policy.json`, and check that `https://www.tpex.org.tw/robots.txt` still allows
   `/www/zh-tw/insti/dailyTrade`. An older image refuses the new policy file, so build right after the copy.

   ```bash
   sudo docker tag pantheon-collector-worker:1.0.0 pantheon-collector-worker:previous
   sudo cp -a /opt/pantheon-collector "/opt/pantheon-collector.before-tpex-flow-$(date -u +%Y%m%dT%H%M%SZ)"
   sudo cp -a deploy/collector/. /opt/pantheon-collector/
   cd /opt/pantheon-collector
   sudo docker compose build collector-worker
   sudo docker compose run --rm collector-worker --policy-file /app/fetch-policy.json validate-config
   # Only if bundle-reader is already in use on this host:
   sudo docker compose up -d --force-recreate bundle-reader
   ```

2. **Plan and trial.** The dry run makes no request and must print 490 requests, 2024-11-11 to 2026-11-13. The trial
   fetches one day.

   ```bash
   df -m /var/lib/pantheon-collector; df -i /var/lib/pantheon-collector
   jq '.sources["collector-tw-tpex-institutional-flow"].enabled = true' fetch-policy.json \
     | sudo tee tpex-flow-policy.json >/dev/null
   flow() {
     sudo docker compose run --rm -v "$PWD/tpex-flow-policy.json:/app/tpex-flow-policy.json:ro" collector-worker \
       --policy-file /app/tpex-flow-policy.json --root-dir /data \
       backfill --source collector-tw-tpex-institutional-flow "$@"
   }
   flow --start-date 2024-11-11 --end-date 2026-11-13 --dry-run
   flow --start-date 2024-11-11 --end-date 2024-11-11
   sudo sh -c 'wc -l /var/lib/pantheon-collector/bundles/collector-tw-tpex-institutional-flow/*/backfill-2024-11-11/items.jsonl'
   ```

   The official page of 2024-11-11 had 843 rows when it was read on 2026-12-22. Stop if the count differs.

3. **Full run and resume.** Run `flow --start-date 2024-11-11 --end-date 2026-11-13`. Exit 0 means every date is done.
   Exit 2 means it stopped: read `stopped_at` and `stopped_reason`, then run the same command again. Finished dates are
   in `/data/state/backfill/collector-tw-tpex-institutional-flow.json` and are not requested again. After repeated
   blocks (403/429) the source pauses itself; do not work around that. Always give `--end-date`: the page of a day that
   is not published yet looks like a holiday and would be recorded as one.
4. **Afterwards** check each date in `holidays_confirmed` against the official calendar, then
   `sudo rm tpex-flow-policy.json`. Keep the bundles for the hosted intake.

One run may span at most 800 days. The full range fits that limit whatever the date; a run that starts at 2024-11-11
and ends after 2027-01-19 is refused and has to be split. The ledger resumes across parts.

**Hosted intake (run by the coordinator after step 4).** The intake reads the bundles as `tw_institutional_flow` rows with
`market` TPEX, `available_time` 20:15 Taipei of the trade date and the fetch time in `collector_capture_time`. There is no
hosted definition, schedule or desired-state entry for this source, so nothing starts by itself. Before the run:

- Read the flow-read finding in `docs/deployment/evidence/TPEX-INSTITUTIONAL-FLOW-HISTORY-20261222/evidence.json`. The
  new rows make a 60-symbol flow read slower than the 30-second timeout of its client.
- Check that the source-ingest data volume has 6 GB and 450,000 inodes free.
- Run it outside weekdays 14:40-23:05 Taipei. Each job holds the source-ingest reconcile lock while it reads.

Run this inside the source-ingest container. `TOKEN` is a runtime token of the tenant that owns `collector-tw-twse-t86`, with
a role that may write connectors. It registers a one-time connector and posts jobs of at most 1,000 rows until every
bundle is stored. Run it again after a failure: it continues from the stored cursor, and rows already stored are not
written twice. The connector has no schedule, so it stays idle afterwards.

```bash
python3 - <<'PY'
import json, os, time, urllib.request
from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter

API, SOURCE = os.environ.get("API", "http://127.0.0.1:8097") + "/api/source-ingest", "collector-tw-tpex-institutional-flow"

def call(method, path, body=None):
    request = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + os.environ["TOKEN"], "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)

config = {"source_type": "market", "dataset": "tw_institutional_flow", "attribution_required": True, "max_records": 1000}
adapter = CollectorBundleAdapter(connector_id=SOURCE, source_id=SOURCE, **config)
full, fetch = adapter.connector().to_dict(), dict(adapter.fetch_config())
connector = {key: full[key] for key in ("connector_id", "source_type", "provider", "license_scope", "auth_type",
    "supported_modes", "auth_policy", "rate_limit_policy", "license_policy", "source_metadata", "metadata")}
connector["metadata"]["tenant_id"] = call("GET", "/connectors/collector-tw-twse-t86")["connector"]["metadata"]["tenant_id"]
fetch["adapter_config"] = {**fetch["adapter_config"], **config}
call("POST", "/connectors", {"connector": connector, "fetch": fetch})
for number in range(2000):
    run = call("POST", "/jobs", {"connector_id": SOURCE, "trace_id": f"tpex-flow-history-{number}"})["run"]
    outcome = call("GET", f"/connectors/{SOURCE}")["state"]["collector_outcome"]
    print(number, run["status"], outcome["next_cursor"], flush=True)
    if run["status"] != "completed":
        raise SystemExit(f"stopped: {run}")
    if outcome["complete"]:
        break
    time.sleep(1)
else:
    raise SystemExit("not finished after 2000 jobs")
PY
```

Then compare the rows of each stored day with the row count of its bundle. Days whose old keyed partition is kept (480 of
the 490 by the hosted count of 2026-12-22) are complete in `normalized/` only.

**Budget** (offline estimate from a full-size page of 882 rows, not a host measurement): 490 requests of about 0.2 MB,
about 41 minutes of waiting at 5 seconds per request. About 5.0 MB and 884 files per day on disk, 2.5 GB and 433,000
files in total, or about 0.7 GB once packed. Nothing is added per day afterwards. The packer takes the bundles 30 days after
collection and needs three daily runs for them. While its timer is off they stay loose and are not pruned.

## Same-day close capture (14:40-23:00 Taipei)

OpenAPI publishes a day's rows only the next morning. `pantheon-collector-close.timer` runs
`capture-close` every 10 minutes Mon-Fri from 14:40 through 17:00 Asia/Taipei, then every
20 minutes from 17:20 through the final 23:00 tick. Weekends and known holidays are skipped.
TWSE and TPEx are independent: each missing venue requests today's date once per tick;
`/data/state/same-day-close/<source>.json` records success and all later ticks skip that venue.
A normal day still makes one request per venue. A refusal or unpublished page exits 2
(accepted by the unit). Late retries admit at most one attempt per Taipei calendar slot
(`HH:00`, `HH:20`, `HH:40`), so uneven systemd/startup delays do not skip the next tick.
The final 23:00 slot accepts starts before 23:05 to tolerate timer/startup delays and
publishes `gave_up` if still missing; duplicate calls in that slot make no request.
23:05 onwards is outside the window. This grace adds no scheduled ticks or attempts.
Bundles remain `close-<date>-<HHMM>`.
The existing six-hourly source timers are unchanged. HTTP 429 still observes its rolling
24-hour cooldown; connection reset/disconnect/parse errors do not become 429 pauses.

All collector requests to configured TWSE/TPEx hosts, including listing and suspension
units, share the policy fetcher's `/data/state/request-gates/<sha256(lowercase-host)>.gate`.
Standalone and composite arXiv use that same mechanism for `export.arxiv.org`. A flock
covers the request and a fixed-size record reserves the cooldown for the next container:
exchange website requests wait at least 5 seconds after the previous request completes,
arXiv waits 3 seconds; OpenAPI keeps its own host's policy interval (1 second).
Other hosts retain their existing per-fetcher policy spacing. Request journal lines are
emitted after admission and include `gate_host` and `interval` for read-only installation proof.
The old `state/arxiv-api.lock` is unused; it may be removed only while collectors are stopped.
Never unlink an active `.gate` inode, since different containers must flock the same file.

Existing `collector-state.json`, `status.json` and `bundles/status.json` carry a `close_capture`
map keyed by source id. Each venue retains only its latest evaluated trading date, with
`trade_date`, `state` (`captured`, `retrying`, `gave_up`, or `disabled`), `last_reason`,
`attempt_count`, `last_attempt_at` and `first_failure_at`. Attempts count admitted capture
runs including policy/availability failures; cooldown skips and already-captured skips do not
increment. Capturing later preserves the first failure time. Ordinary source publications
preserve this view; the shared existing collector-state lock serializes status publication.
No extra status file or history writer is introduced.

Runtime budget: at most 18 extra late attempts per venue per trading day (36 total),
33 total close ticks instead of 15. A continuously missing venue creates at most 18 extra
empty partial bundles/day; offline fixture measurement is 753 B/TWSE and 787 B/TPEx per
empty run (13,554 / 14,166 B extra/day, excluding the existing shared index). These are
measurements, not byte caps. A successful capture adds no further requests that day.
Existing daily 90-day bundle pruning bounds the close lane to at most 2,970 runs/venue
(1,620 extra) before pruning; the existing shared index/aggregate byte cap remains an RC3
residual. Gates are one 50-byte file per configured gated host (five hosts, <=250 B total),
rewritten in place, zero net growth/day; locks are never rotated during operation.
Each of the two ledgers adds one entry per captured trading day (67 B measured with the close run-id shape), keeps the
newest 400 dates on write (26,824 B/venue at the measured shape), and atomically replaces the file, removing
temporary files on failure. Snapshot state is two current venue entries (about 1 KB/copy),
replaced on ticks with zero history growth/day. See `docs/operations/storage-manifest.json`.

Read-only acceptance after release-owner installation: on the first trading day, quote
`journalctl -u 'pantheon-collector@*' -u pantheon-collector-close.service` request lines
showing same-host admissions at least the policy interval apart during the six-hourly
burst, the close tick results and per-venue status readback. Check both ledgers remain
<=400 dates and gate sizes remain 50 B. On the next natural miss, quote the late capture
request/time and its status; otherwise record that this conditional observation is pending.
Installation and hosted probes belong to release owner `4d1476a3` with operator consent.

### Hosted intake continuation and offered sources

Hosted market bundle intake retains one Collector pull per controller scheduler
request and the 15-second operation read budget. A successful, persisted market
prefix capped by rows or time now requests a continuation after one second,
until its ordered sweep completes. Newest price-session rows still precede the
history sweep; held symbols retain their existing ordering. Producer partial or
paused bundles and failed pulls retain normal cadence. At most four guarded raw
reads overlap for newest sessions and sixteen for historical sweeps; bundle order, verification, cursor acknowledgement
and persistence remain ordered. This does not change Collector requests to exchanges.

Each status publication includes **all fetch-policy sources**, including sources
that have never run. Existing `status`, run, cadence and pause fields remain;
`offered`, `offered_reason`, `policy_enabled`, and `timer_enabled` are additive.
Disabled policy or missing required YouTube/Gemini credentials makes a source
not offered. Credentials are checked only for presence and never published.
Provisioning can supply `COLLECTOR_SCHEDULED_SOURCE_IDS` as a comma-separated
inventory of enabled source timers. An omitted source is then not offered with
`no_timer`; without this inventory, `timer_enabled` is `null` (unknown). The
inventory describes installed timers and must not be used to enable any timer.
DGBAS remains disabled for its recorded 403; this change does not enable YouTube.

`docker-compose.yml` passes `COLLECTOR_SCHEDULED_SOURCE_IDS` from the host
environment or `/opt/pantheon-collector/.env` through to `collector-worker`
only (the service every systemd unit runs); it has no default. Unset stays unset
in the container (`timer_enabled: null`, no source disabled). A blank or
whitespace/comma-only value (e.g. `COLLECTOR_SCHEDULED_SOURCE_IDS=`) is passed
through verbatim but is not an authoritative inventory: the worker treats it
exactly like unset (`timer_enabled: null`), never as an empty inventory that
marks every source `no_timer`. A non-empty list is authoritative; ids are
trimmed and empty entries ignored. Setting it does not create, enable or
disable a timer. Read-only verification of the rendered
value (prints only that one variable, no secrets, no containers started):

```bash
cd /opt/pantheon-collector
sudo docker compose config --format json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["collector-worker"]["environment"].get("COLLECTOR_SCHEDULED_SOURCE_IDS"))'
```

`None` or a blank string means no inventory (legacy `timer_enabled: null`).

Hosted readback exposes `collector_offering`. An explicit `offered: false`
prevents enqueue/claim and controller selection, without creating a failed run
or DLQ entry. Polling a later `offered: true` automatically restores selection.
One status read per host per readback/scheduler snapshot is bounded to two seconds.
Legacy status files without this flag retain their previous scheduling behaviour;
missing/unverified offering metadata does not fabricate a disabled source.

DBnomics and the individual arXiv/OpenAlex/NBER bundle sources have independent
hosted definitions and desired admission. `strategy-seed-paper-corpus` reads
`collector-papers` composite bundles only; it does not consume separately written
child-source bundles. Gemini video notes have an explicit ingestion exclusion: their native generated
summary has no hashed author and needs a generated-note attribution contract.
Books retain their existing operator hold. Actual hosted throughput/availability
is accepted separately by `COLLECTOR-HOSTED-INTAKE-ACCEPTANCE-20261113`; synthetic
rate evidence is in the throughput task's deployment evidence manifest.

Ingest also reuses a thread-local distillation ledger connection for one native
batch. Each record still uses the queue's existing FULL-synchronous transaction,
identity validation, commit and rollback. Connection setup/teardown is amortized;
no queued work or per-record durability is removed, and other threads/processes
continue using independent connections to the same ledger.

A verified market row replay reuses an existing normalized partition only when
its tenant/item/hash/event/availability identity is present in that partition
and the producing ingest receipt completed. New and changed rows still use the
normal writer. Receipt storage summaries add `new_normalized_row_count` and
`reused_record_count`; the existing reference counts describe all referenced
objects, including reused objects. A raw cache or cursor alone cannot suppress a write.

## Regime inputs: TWSE price indices, breadth and TAIEX history

Two independent sources use the six-hour timer template listed in Step 2.5.
Each timer run makes one request, with one connection and a minimum five-second
request interval. They do not change `collector-tw-twse-price-history`, its
`tw_price_daily` rows, or the latest stock-close projection.

- `collector-tw-twse-index-breadth` requests the latest published session's
  MI_INDEX `type=ALLBUT0999` page. It emits `tw_index_daily` for **all rows in
  價格指數(臺灣證券交易所)**, including 發行量加權股價指數 and every 類指數,
  with `index_name`, `close`, signed `change_points` and `change_percent`.
  Cross-market, Taiwan Index Company and total-return tables are separate
  upstream tables and are outside this source's output. It also emits one
  `tw_market_breadth_daily` row with `whole_market` and `stocks`, each containing
  `advancers`, `limit_up`, `decliners`, `limit_down`, `unchanged`, `untraded`,
  and `no_comparison`. Limit counts are included in their advancing/declining
  totals, not additional securities.
- `collector-tw-twse-taiex-history` requests one MI_5MINS_HIST calendar-month
  page per run and emits `tw_index_ohlc_daily`: `index_name`, `trade_date`,
  `open`, `high`, `low`, `close`. The default month is that of the latest
  published session. ROC dates are converted to Gregorian dates; only dates
  returned by TWSE are emitted. There is no holiday synthesis or price filling.

All rows include `exchange=TWSE`, `source_dataset`, `trade_date`, request `url`
and `fetched_at`. `published_at` uses the existing collector session-close
convention (06:30 UTC), not a claim about the upstream publication timestamp.
Original field names, row strings (including commas and HTML change signs),
and table title are retained both in `raw_values` and the raw JSON file.
Signed change points apply TWSE's explicit +/- sign and percent keeps its
source sign, except when TWSE prints `--` or `---` for an unchanged index
(blank sign cell and `--` or `---` in both change cells) or for a small move
whose percentage rounds to 0.00% (explicit `+`/`-` sign and points present,
`--` or `---` in `change_percent`): the row keeps its `close`, sets the
unprinted change field(s) to `null` (never `0`), and retains the original `--`
or `---` cell in `raw_values` and the raw JSON file. A `--` or `---` in
`close`, a sign with `--` or `---` in points, any other non-numeric text, a
missing table, changed fields, mismatched date, or inconsistent row invalidates
the **entire run**: the bundle is partial, contains zero rows, and records
`parse_failed: <specific reason>`. No failed month is marked completed.

For the initial 2012-01 to present TAIEX backfill, run from the collector install
with the existing compose configuration (see the price-history section above):

```bash
docker compose run --rm collector-worker \
  --root-dir /data backfill --source collector-tw-twse-taiex-history \
  --start-month 2012-01 --dry-run
docker compose run --rm collector-worker \
  --root-dir /data backfill --source collector-tw-twse-taiex-history \
  --start-month 2012-01
# Pin an inclusive end month for a bounded batch:
docker compose run --rm collector-worker \
  --root-dir /data backfill --source collector-tw-twse-taiex-history \
  --start-month 2012-01 --end-month 2012-03
```

`--end-month` defaults to the current UTC month. At 2026-11 this range is 179
requests, one per month, sequentially at least five seconds apart. There is one
bundle per month (`backfill-YYYY-MM`), while every row retains its own session
date. The existing `/data/state/backfill/<source>.json` ledger skips completed
months on rerun. The current month stays refreshable until a later invocation
fetches it after month-end. Month options cannot be combined with daily range,
trading-day-count or `--two-years` options. MI_INDEX index/breadth backfills use
the existing daily `--start-date` / `--end-date` options and a separate ledger.

Recorded development-host endpoint checks, fixture hashes and row counts are in
`docs/deployment/evidence/REGIME-DATA-COLLECTOR-INDEX-BREADTH-20261114/evidence.json`.
These checks do not claim collector-host deployment or Pantheon intake behavior;
those are owned by the separate deployment and intake tasks.

## Taiwan VIX (TAIFEX)

`collector-tw-taifex-vix` archives the 臺指選擇權波動率指數 from the official
TAIFEX pages (no browser needed; confirmed live 2026-11-14). TAIFEX only serves the
current month plus the prior three, so the first run takes all of it and later
runs are incremental:

| series | listing page | file |
| --- | --- | --- |
| daily close (+ 收盤前1分鐘平均) | `/cht/7/vixDaily3MNew` | `/file/taifex/Dailydownload/vix/log2data/YYYYMMnew.txt` |
| intraday, current month | `/cht/7/vixMinNew` | `/cht/7/getVixData?filesname=YYYYMMDD` (one file per day) |
| intraday, prior 3 months | `/cht/7/vixMin3MNew` | `/file/taifex/Dailydownload/vix/logdata/YYYYMM歷史紀錄波動率指數_新VIX.zip` (members `tvix_YYYYMMDD`) |

Files are Big5 tab-separated text; the raw file (or zip) is archived byte-for-byte
and the items carry parsed `rows` (`trade_date`, `time` HH:MM:SS.ff plus `time_raw`, value).
Datasets: `tw_vix_daily` (one item per month file), `tw_vix_intraday` (one per
session day) and `tw_vix_intraday_archive` (the monthly zip). Intraday sessions
end with a `Last 1 min AVG` line, kept as `last_1min_avg`, not as a time row.
`getVixData` answers 200 with an HTML page for an unknown date, so only dates listed
on the pages are requested and HTML is treated as a format change. A changed header,
bad row, missing link, bad zip or unexpected member invalidates the **whole run**
(partial bundle, zero rows, `parse_failed: <reason>`). Finished files (past-month
daily files, complete sessions, zips) are recorded in
`/data/state/taifex-vix/ledger.json` only after the bundle is published, so reruns
are idempotent and request just the new/changing files. A first run is about 30
requests at least five seconds apart. Run once with
`python -m collector_stack.cli --root-dir /data run --source collector-tw-taifex-vix`.

## Survivorship Completeness: Non-Traded/Suspended Rows, Official Holiday Schedule, and Trading Suspensions

### 1. Preserving Non-Traded and Suspended Securities in Price-History Bundles

Both `collector-tw-twse-price-history` (`TwseDailyPriceHistorySpider`) and
`collector-tw-tpex-price-history` (`TpexDailyPriceHistorySpider`) retain every listed
security row present in the dated all-market quote table even when its session close
price is `"--"` (TWSE `MI_INDEX`) or `" ---"` / `"---"` (TPEx `dailyQuotes`):

- Such rows are emitted as explicit `tw_price_daily` items with `open=null`,
  `high=null`, `low=null`, `close=null`, `change=null` (no price is invented or
  interpolated), `not_traded=true`, `suspended_or_not_traded=true`,
  `trading_status="not_traded"`, and `raw_close` preserving the original upstream
  close string (`"--"` or `"---"`).
- Normal traded securities carry `not_traded=false`,
  `suspended_or_not_traded=false`, and `trading_status="traded"`.
- Existing downstream consumers that require a numeric price (`candidate_pool_market_feed._bar`,
  `LatestMarketSnapshotStore._point_from_record`, `feature_catalogue.observations_from_row`,
  and `TaiwanOfficialMarketDatasetAdapter.records_from_price_history_payload`) skip
  `close=null` / `not_traded=true` rows and leave their outputs unchanged.

### 2. Official Holiday Schedule and Trading Suspension Sources (Disabled by Default)

Two sources in `fetch-policy.json` collect official TWSE and TPEx governance records
covering `2024` through `2026` with single-connection (`max_connections=1`) and
`min_interval_seconds=5.0` spacing:

| Source ID | Dataset | Official Endpoints | Official Publication References | Default Policy State |
| --- | --- | --- | --- | --- |
| `collector-tw-trading-holidays` | `tw_trading_holidays` | TWSE: `https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date={yyyy}0101&response=json`<br>TPEx: `https://www.tpex.org.tw/www/zh-tw/bulletin/tradingDate?date={yyyy}&response=json` | TWSE: `https://www.twse.com.tw/zh/trading/holiday.html`<br>TPEx: `https://www.tpex.org.tw/zh-tw/announce/market/holiday.html` | `"enabled": false` (6 requests/run across 2024–2026) |
| `collector-tw-trading-suspension` | `tw_trading_suspension` | TWSE: `https://www.twse.com.tw/rwd/zh/afterTrading/TWTAWU?startDate={start_yyyymmdd}&endDate={end_yyyymmdd}&response=json`<br>TPEx: `https://www.tpex.org.tw/www/zh-tw/bulletin/sprcHis?date={yyyy}&cate=1&response=json` | TWSE: `https://www.twse.com.tw/zh/trading/historical/twtawu.html`<br>TPEx: `https://www.tpex.org.tw/zh-tw/announce/market/halt/historical.html` | `"enabled": false` (4 requests/run across 2024–2026) |

Both sources retain the raw upstream values (`raw_values` and `raw/*.json`) and the
official publication reference (`official_publication_ref`), and fail closed (`partial`
bundle with `0` items and `parse_failed: <reason>`) if a table is missing or any header
or field format changes. They do not alter the pinned 2026 TWSE schedule
(`twse-2026-schedule-v1`) used by market admission.

### 3. Operator Deployment, Timer Enablement, and Rollback Step

Both sources are disabled by default (`"enabled": false` in `deploy/collector/fetch-policy.json`)
until the operator deploys them on the collector host:

```bash
# Deploy / enable after setting "enabled": true for both sources in /opt/pantheon-collector/fetch-policy.json:
for src in \
  collector-tw-trading-holidays \
  collector-tw-trading-suspension; do
  sudo systemctl disable --now "pantheon-collector-hourly@${src}.timer"
  sudo systemctl enable --now "pantheon-collector@${src}.timer"
done

# One-shot verification run:
sudo systemctl start pantheon-collector@collector-tw-trading-holidays.service
sudo systemctl start pantheon-collector@collector-tw-trading-suspension.service
```

**Rollback step** (disable timers, set `"enabled": false` in `fetch-policy.json`, and
verify config):

```bash
for src in \
  collector-tw-trading-holidays \
  collector-tw-trading-suspension; do
  sudo systemctl disable --now "pantheon-collector@${src}.timer"
  sudo systemctl disable --now "pantheon-collector-hourly@${src}.timer"
  sudo systemctl stop "pantheon-collector@${src}.service" || true
done
# Restore "enabled": false in /opt/pantheon-collector/fetch-policy.json and validate:
docker compose run --rm collector-worker --policy-file /app/fetch-policy.json validate-config
```

### 3b. Same-Day Suspension Coverage After the 15:00 Taipei Publish Rule

The generic `pantheon-collector@collector-tw-trading-suspension` timer (00/06/12/18:15Z) asks TWTAWU only
through `latest_published_trading_date`, which is the previous weekday before 15:00 Taipei (07:00Z). The
first bundle that named session D was therefore D's 12:15Z run, and hosted only pulled it the next UTC day.

`capture-close` (the existing `pantheon-collector-close.timer`, Mon-Fri 14:40-23:00 Taipei) now also runs
`capture_post_close_suspension` after the price close in the same process:

- From 15:00 Taipei, on a trading day, once the publish rule names D: one TWSE TWTAWU request with
  `startDate=20240101&endDate=<D>` and one TPEx `sprcHis?date=<D's year>` request, each its own bundle
  (`postclose-twse-<D>-HHMM`, `postclose-tpex-<D>-HHMM`). Each request goes through the source's fetcher: allowed
  hosts only, one connection, the shared per-host gate and `min_interval_seconds` (5 s) spacing.
- Hard cap: at most 2 post-close requests per trading day in total, failures included (each venue run is one
  request, counted before it is made). A venue that failed is retried on a later tick only while the daily total is
  below 2; otherwise the 6-hourly runs remain the fallback. State lives in the existing close-capture state entry
  (`close_capture["collector-tw-trading-suspension"]` in the collector state store, published to `status.json` by the
  existing close-capture status writer); there is no separate ledger file.
- Disabled while `collector-tw-trading-suspension` is `"enabled": false`; no request is made before 15:00 Taipei,
  on weekends or on listed closures. The 6-hourly runs and the 15:00 publish rule are unchanged.
- Extra requests per day: at most 2, also on a degraded day (about 181 KB TWSE + about 2.4 KB TPEx, the sizes of the recorded responses).

Hosted: `collector-tw-trading-suspension` keeps its persisted `interval_seconds` 86400 (due at
`last_success + 86400`, about 00:16Z each UTC day, then continuations while the bundle cursor is behind) and is
additionally due at 15:30 Taipei (07:30Z) on session days, defined in
`services/source_ingestion/chip_publication_schedule.py` (`COLLECTOR_PUBLICATION_DUE_SCHEDULES`) and applied in the
runtime freshness readback. No hosted state edit is needed. No operator step beyond deploying this directory to
`/opt/pantheon-collector` and `systemctl daemon-reload` is required; the timer file is unchanged.

### 4. Two-Year History Recovery Analysis and Bounded Re-Collection Plan

Nothing is re-collected by `COLLECTOR-TW-SUSPENSION-HOLIDAYS-20261115`:

1. **What can be recovered from retained raw captures without new requests**:
   - Existing per-item price-history bundle raw files
     (`/data/bundles/collector-tw-{twse,tpex}-price-history/<date>/<run_id>/raw/*.json`)
     cannot recover previously dropped non-traded/suspended securities (`0` dates
     recoverable from per-item raw files), because the prior spiders skipped
     `close_price is None` rows at `spiders.py` lines `993–994` (TWSE) and
     `1447–1448` (TPEx) before building `CollectedItem` or writing `raw/<item_id>.json`,
     and each `raw/<item_id>.json` contains only that single security's row rather than
     the full upstream quote table.
   - Where full-page upstream `MI_INDEX` / `dailyQuotes` JSON captures are retained on
     disk within the 90-day retention window (`raw_retention_days = 90`), those
     retained dates can be re-parsed offline with `0` new HTTP requests.
2. **Bounded re-collection plan where full-page raw captures do not exist**:
   - Published rate limits (`fetch-policy.json`): `max_connections = 1`,
     `min_interval_seconds = 5.0` (at most 1 request every 5 seconds per exchange).
   - `collector-tw-twse-price-history`: `488` per-date all-stock `MI_INDEX` requests
     for 2 years (`244` trading days/year × 2) = `2,440` seconds (~`40.7` minutes).
   - `collector-tw-tpex-price-history`: `488` per-date all-stock `dailyQuotes` requests
     for 2 years (`244` trading days/year × 2) = `2,440` seconds (~`40.7` minutes).
   - `collector-tw-trading-holidays` (2024–2026): `6` requests (`3` TWSE + `3` TPEx) =
     `30` seconds.
   - `collector-tw-trading-suspension` (2024–2026): `4` requests (`1` TWSE `TWTAWU` +
     `3` TPEx `sprcHis`) = `20` seconds.
   - Total bounded re-collection budget: `986` requests (`4,930` seconds ≈ `82.2`
     minutes sequential wall-clock time).

### 5. Historical status-only recollection (2026-11-29; execution held)

`SURVIVORSHIP-NO-CLOSE-HISTORY-RECOLLECTION-20261129` supplies an opt-in
`recollect-status` command. A merge/deploy starts no recollection and adds no
schedule. The operator must first accept the 2026-11-30 full trading day and
separately authorize the collector run and hosted bulk intake. The existing
`SURVIVORSHIP-DATA-COLLECTOR-DEPLOY-20261115` records that execution and its proof.
Do not run the old section 4 price backfill as a substitute: that would emit
another complete set of price rows.

The 2026-11-29 read-only baseline has 498 run-file sessions
(2024-11-11..2026-11-27), 489 without status (through 2026-11-16), nine with
status on both venues, and six unexplained weekdays: 2025-01-23, 2025-01-24,
2026-02-12, 2026-02-13, 2026-07-10, 2026-10-23. The prior estimate of 976 price
requests was a planning estimate. This inventory needs **495 requests per venue,
990 total**, including the six absent weekdays for each venue. Generate the
actual inventory after the venue-capture repair; do not hard-code these counts.

The new dataset `tw_market_status_capture` contains one record per date/venue:
page row count, the codes without a close, `status_known` / `no_data`, official
dated URL, upstream endpoint, response SHA256, collector source and bundle hash.
The raw file is the original response, stored once per page. The adapter verifies
its hash and the dated all-market URL before normal intake. No price, volume or
available-time values in existing price stores are changed. The market feed and
source window attestation overlay these observations on existing price captures;
a status observation cannot create missing price coverage. Thus extra bytes in
`normalized/tw_price_daily`, price Parquet, daily manifests and lineage are **0**.
Evidence-only full-window and inventory reads keep known/unknown status and
references without retaining all historical non-traded code sets in memory;
the regular market feed still reads those codes. Auxiliary normalized/raw
summary files and the adapter's existing raw bundle cache do grow; the budget below includes them.

A closed weekday needs either both official holiday schedules or both venues'
HTTP-200 dated no-data observations. One empty venue is insufficient, including
when the other venue has a schedule row. Weekends, future dates and responses
fetched on the requested Taiwan date never establish a new closure. Each
response hash is retained in its closure evidence reference. A nonempty
observation on either venue prevents contradictory empty observations from
establishing a closure. The 2025/2026 TPEx holiday rows do not justify a parser
change: on 2025-01-24 and 2026-02-13 their name is
`農曆春節前債券處所議價最後交易日` (bond-market last trading day), recorded open;
on 2025-01-23 and 2026-02-12 there is no row. TWSE explicitly says
`市場無交易，僅辦理結算交割作業` on all four. Verify these dates with dated quote
responses rather than interpreting the bond marker as an equities closure.

After the separate approval, from the deployed source image with the data volume
mounted **read-only**, CPU/memory limited and network disabled, export to stdout:

```bash
python -m services.source_ingestion.survivorship_attestation \
  /data/source-ingest/market_data_store --recollection-inventory
```

Save that JSON outside the volume and transfer it to the collector as
`/data/status-recollection-inventory.json`. It contains `sessions` (ascending,
unique), `status_known` (`TWSE` and `TPEx` date lists) and `closed_days` (both
venues' evidence only). The planner requests weekdays between the first/last
session minus known statuses and evidenced closures. It does not use the built-in
holiday skip list, so settlement-only and typhoon weekdays remain in the plan.
Inspect the plan without creating a runner, salt access, network request or state:

```bash
python -m collector_stack.cli --root-dir /data recollect-status \
  --source collector-tw-twse-price-history \
  --inventory-file /data/status-recollection-inventory.json --dry-run
```

Repeat for `collector-tw-tpex-price-history`. For the authorized execution, omit
`--dry-run`. Each foreground invocation fetches at most ten unfinished dates
(`--max-dates` accepts 1..50). Invoke bounded batches until the plan has zero
pending dates. A shared nonblocking file lock prevents overlapping recollection
batches. Requests are serial, at least five seconds apart, including a five-second
wait before each batch's first request. Run batches outside the existing exchange
collection/close-capture windows and do not run an ordinary exchange backfill in
parallel; existing daily timers remain enabled. The separate per-source
`state/status-recollect/<source>.json` ledger cannot inherit completion from
`state/backfill/`. Resume skips completed dates and recovers a verified bundle
published before a crashed ledger acknowledgement. Each ledger caps at 600 dates.

New summaries use `status-recollect-YYYY-MM-DD` run ids. They are excluded from
newest-price candidate selection even if fetched later than the current market
session. The ordered sweep ingests them behind the newest market rows. A
continuation whose `newest_session_pending=false` no longer wins a controller
slot merely because it is due; daily holidays/suspensions retain their normal
least-recent-attempt order, and a genuinely pending newest session still wins.
Do not increase scheduler cadence/concurrency to drain the backlog.

Budget for the observed 990-page plan (one-time, no daily recurring writer):

- Collector: 495 requests × 5 s = 2,475 s / 41.25 min per venue; sequential
  minimum 82.5 min total, plus response latency, batch restarts and pauses for
  daily pulls. One connection at a time. Responses cap at 2 MiB, summaries at
  128 KiB and parsed pages at 60,000 rows; oversize/invalid pages fail closed.
- Collector bundles: at most about 2.3 MiB/page including duplicated summary
  fields, raw page and metadata, about 2.3 GiB for 990 pages. Two ledgers
  (600 entries each maximum) plus one lock, about 0.25 MiB. Default ten-date
  batch adds at most 23 MiB. Existing 90-day collector prune cleans bundles;
  keep the two small ledgers as permanent resume receipts.
- Hosted: plan about 2.6 GiB total ceiling for 990 pages (2 MiB/page raw cache
  plus at most 0.6 MiB/page combined raw/normalized summaries and metadata).
  This is a conservative **bound**, not measured hosted growth. At most 1,200
  observations over both capped ledgers means about 3.1 GiB for the entire
  mode. If all pages arrive/drain in one day, that is the one-time daily growth;
  thereafter this command adds 0 bytes/day. No 13 GB price-file duplicate.
- Ordinary source limits are 1,000 records/pull and 600 s cadence;
  successful incomplete deliveries remain eligible for continuation. The
  recorded hosted observation (`tpex_backfill_16_per_pull_20261119.md` in the
  market-data acceptance directory) measured **16 rows per TPEx pull**, about
  **480 rows/venue/hour**, with the two sources alternating each tick. At that
  row throughput 495 summary records/venue would take about **1.03 h**, but
  each summary now has its own page/metadata reads, so this is a projection,
  not observed status-bundle throughput. Reserve about **16.5 h** at just one
  summary per venue per two-minute turn, plus newest-market and holiday/
  suspension slots. If continuations cannot run, a one-record-per-600-s
  schedule is slower still (82.5 h/venue). Measure actual throughput after
  approval; do not change cadence/concurrency to force this estimate. Stop
  producing further batches if pending intake or disk use exceeds the plan.
- Hosted raw response caches and the finite normalized summaries are retained
  with their historical prices as bounded audit evidence. No automatic raw-cache
  expiry is claimed for this mode; they are not disposable after acceptance.
  The inventory JSON may be removed after counts/hashes are archived. No new
  timer, image retention policy, price rewrite, or cleanup daemon is introduced.

A local two-row TWSE recorded fixture measured 13,512 B collector bundle,
2,457 B adapter cache, 3,685 B raw summary and 3,583 B normalized summary;
price/run-file and daily_bars growth were both 0 B. These small-fixture bytes are
not a hosted-size estimate. Record actual total bytes during the approved run.

After all batches and intake, run the read-only acceptance probe in the actually
deployed source image (read-only volume, no network, one CPU, bounded memory):

```bash
python -m services.source_ingestion.survivorship_attestation \
  /data/source-ingest/market_data_store --require-complete
```

Exit 0 requires both flags true as well as the existing cold/warm read checks.
Archive stdout with image/release identity, session counts and first/last dates
in this task's evidence and the Human/Ops deploy task. Require zero pre-intake
status gaps and zero unexplained weekdays. Source tests or a merge do not satisfy
this hosted proof; it remains held until the separately approved run.

## Paused-source recovery and hosted acceptance (2026-11-28)

The hosted steady intake selector reads one stable availability snapshot per source.
An explicitly offered source whose host status is `paused` or `partial` with a
nonempty `paused_reason` or `reason` is temporarily not offered, with that exact
state and reason in `collector_offering`. This snapshot changes when the host
state changes; it creates no per-tick ingest run, DLQ entry, success receipt or
acknowledgement. A missing/unexplained state retains the existing fail-closed
pull behavior. Direct/manual pulls still enforce the unchanged empty-outcome
rule. For GDELT, standalone arXiv/OpenAlex and composite papers, the adapter
can traverse older empty, reasoned failures only after verifying a later complete
bundle. Threads/PTT retain their separate empty-attempt recovery rules; other
sources (including unknown YouTube holds), nonempty partial bundles and all
unverified evidence retain the existing refusal behavior.

Runtime budget: existing hourly GDELT cadence is unchanged (24 scheduled attempts,
at most 48 HTTP requests/day). A continuing 429 admits at most one retry per source
per rolling 24 hours, including across restarts. arXiv and OpenAlex pollers issue
one request each per run; the composite corpus issues one to each plus its existing
RSS routes. Thus during continuing rate limits the standalone and composite paths
can each contribute at most one provider request/day (two aggregate per provider,
if the composite reaches that provider). Healthy six-hour timers retain their
existing frequency: at most eight arXiv and eight OpenAlex requests/day across the
two paths; no new timer is installed. arXiv uses a shared single-connection lock
and three-second spacing; provider terms checked on 2026-11-28:
[arXiv](https://info.arxiv.org/help/api/tou.html),
[OpenAlex](https://help.openalex.org/api/authentication/).

State adds one nullable timestamp per configured source (27 on this host, under
2 KB per file) in the existing state/status files; these overwrite in place with
zero net history growth/day. The existing `state/collector-state.lock` remains empty. arXiv now uses the
50-byte host gate described above, replacing the former empty `state/arxiv-api.lock`. Block history is capped at two reasons. No availability history writer
is added. Existing bundles retain the daily 90-day pruner: at scheduled scale
GDELT is at most 2,160 retained runs, each paper source at most 360. The last hosted
complete examples measured 11,390 bytes/GDELT run, 47,765/arXiv, 213,628/OpenAlex,
and 474,843/composite (raw plus metadata); at healthy timer frequency these imply
273,360, 191,060, 854,512 and 1,899,372 bytes/day respectively, estimates rather
than a hard byte cap. Existing GDELT ZIP cache/receipt cleanup and index pruning
are residual RC3 obligations, recorded in task evidence. Budget and the two lock
writers are registered in `docs/operations/storage-manifest.json`.

Before: the dispatch audit counted 4,888 failed scheduled runs for the five scoped
sources over 2026-11-21 21:08Z to 11-28 03:51Z (~778/day); total historical DLQ was
about 7,586 across sources. After this change the expected growth for a held,
reasoned availability state is zero runs and zero DLQ entries/day. The actual
post-release rate remains unmeasured until hosted acceptance.

The release/hosted-ops owner deploys this change after merge, using the existing
`RELEASE` procedure: archive the exact merged `deploy/collector/`, retain the old
`/opt/pantheon-collector.<sha>-<time>` directory and rollback image tag, preserve
host secrets and documented policy overrides, validate config, rebuild/switch,
and record the release identity. Do not replace policy or enable YouTube timers
without first resolving their operational intent. No host deployment was made by
this task. YouTube is disabled on the inspected host; retained journal/auth records
did not identify who disabled it or establish intent. Hosted-ops must either
restore its intended timer or publish an intentional pause and retain the actor
and decision evidence.

After at least 24 hours, collect read-only snapshots from collector and hosted dev
and run the standalone probe (no network access or runtime initialization):

```bash
python3 deploy/collector/probe_paused_recovery.py \
  --collector-status /tmp/collector-status.json \
  --ingest-schedule /tmp/ingest_schedule.jsonl \
  --dlq /tmp/dead_letter_queue.jsonl \
  --connector-map /tmp/collector-connector-map.json \
  --since <release-switch-UTC> --observed-at <snapshot-UTC>
```

The connector map is an object mapping the five source ids in the probe to their
actual distinct hosted connector ids. Retain unfiltered schedule/DLQ snapshots
covering the entire observation window. The probe requires fresh complete GDELT
and arXiv host runs and positive persisted hosted receipts, emits their ids, and
rejects any scoped failed run or new dead letter in the window. YouTube needs the
same proof, or a paused host status with disabled timer plus
`--youtube-pause-evidence <file>` containing `intentional: true`, `actor`, and a
nonempty `evidence_ref` to the hosted-ops/operator decision. An unexplained disabled
timer does not pass. Keep exact collector and hosted release identities beside
the probe output. Broader hosted intake acceptance stays with
`COLLECTOR-HOSTED-INTAKE-ACCEPTANCE-20261113`.

## Taiwan corporate actions (disabled pending operator approval)

SOURCE-TW-CORPORATE-ACTION-REFERENCE-PRICES-20261202 adds the disabled source
`collector-tw-corporate-actions`. **Do not activate on collector or hosted
without explicit operator approval obtained by market-data owner `cb4f6795`.**
B1 (official TWSE公文公告 par-value letter resolution for all seven historical
TWTB8U par-reference rows), B2 (bounded raw/normalized run-file and raw bundle
cache caps/cleanup), and B3 (post-commit consumer index publication at the
authoritative committed source receipt in `services/source_ingestion/pipeline.py`)
are implemented and verified offline. Raw verification, run files and delivery
ack alone never publish consumer-visible actions; post-ack
watermark/observed/index failures roll back the watermark/receipt and retry
safely. Exact responses, hashes, query forms, runtime budget and remaining
operator-gated hosted acceptance are in the task's
`docs/deployment/evidence/.../evidence.json`. The worker has not installed
anything on the collector host or hosted.

| Venue | Report endpoints under the official HTTPS origin |
| --- | --- |
| TWSE | `/rwd/zh/split/TWTCAU`, `/rwd/zh/change/TWTB8U` |
| TWSE | `/rwd/zh/reducation/TWTAUU` (official spelling), `/rwd/zh/exRight/TWT49U` |
| TWSE | `/rwd/zh/announcement/announcement`, `/rwd/zh/announcement/announcement_detail` (公文公告, advertised start 2016) |
| TPEx | `/www/zh-tw/bulletin/etfSplitRslt`, `/www/zh-tw/bulletin/etfRvsRslt` |
| TPEx | `/www/zh-tw/bulletin/pvChgRslt`, `/www/zh-tw/bulletin/revivt`, `/www/zh-tw/bulletin/exDailyQ` |

TWSE uses `startDate=YYYYMMDD&endDate=YYYYMMDD&response=json`; TPEx uses
`startDate=YYYY/MM/DD&endDate=YYYY/MM/DD&response=json`. Recorded inventories
cover 2024-11-11..2026-12-02 (TPEx ETF split/reverse-split tables verified
empty for that range). Preview tables `split/TWTC9U` and `change/TWTB7U` are
current/latest schedules; historical date parameters do not replay them. When a
historical TWSE `change/TWTB8U` par-value row lacks `quantity_factor` or
`halt_start` from `TWTB7U`, the spider queries TWSE公文公告
`/rwd/zh/announcement/announcement?startDate=YYYYMMDD&endDate=YYYYMMDD&keyword=<code>&response=json`
(bounded 60-day lookback ending at the TWTB8U resumption date) and fetches at
most 5 matching par-value letter IDs from
`/rwd/zh/announcement/announcement_detail?id=<ID>&response=json`. It derives
`quantity_factor` strictly from disclosed old/new face values (`old / new`),
extracts only the explicit market trading suspension clause (never substituting
shareholder-register closure dates), preserves genuine TWTB8U reference prices
and resumption dates, and fails closed if no matching letter is found.
Measured B1 budget delta across all 7 historical rows: 14 requests (~70 s at
>=5 s spacing) and 14,986 B raw responses (3,868 B search + 11,118 B detail;
worst-case <=6 requests/unresolved row inside the existing 1,024-request /
64-MiB caps; 0 extra daily requests when no new unresolved par-value row
occurs). TWSE dividend details use `exRight/TWT49UDetail?STK_NO=...&T1=YYYYMMDD`;
reduction details use `reducation/TWTAVUDetail?STK_NO=...&FILE_DATE=...`.
ETF archive `/zh/ETFortune/announcementList?type=other&max=10&offset=N` is global:
`fund` is ignored and the page size is capped at ten. The walk stops at the
requested notices/date floor or refuses after 400 pages. Notices are fetched
only from the official `/zh/ETFortune/announcement` route.

The intended cadence is once per day after 18:30 Asia/Taipei, with seven
calendar days of correction lookback. `deploy/collector/systemd/pantheon-collector-daily@.timer`
schedules that single daily slot (`OnCalendar=*-*-* 10:45:00 UTC` = 18:45
Asia/Taipei, `Persistent=true`, `RandomizedDelaySec=300`) and starts the
existing `pantheon-collector@%i.service`. **Never enable the 6-hourly
`pantheon-collector@` timer** (`pantheon-collector@collector-tw-corporate-actions.timer`)
or the hourly timer for this source: `collector_stack` has no cadence gate
(`cadence_seconds` in `fetch-policy.json` is metadata only), so the 6-hourly
timer would run four 7-day lookbacks per day and quadruple exchange requests.
Merging this timer unit does not touch the collector host or hosted; market-data
owner `cb4f6795` installs and enables it after merge under the operator approval
of 2026-12-03:

```bash
sudo cp /opt/pantheon-collector/systemd/pantheon-collector-daily@.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl disable --now pantheon-collector@collector-tw-corporate-actions.timer pantheon-collector-hourly@collector-tw-corporate-actions.timer || true
sudo systemctl enable --now pantheon-collector-daily@collector-tw-corporate-actions.timer
```

Daily timer runtime budget (no new writer): one collector run per day. Each
seven-calendar-day lookback issues 11 base requests (9 date-filtered official
report endpoints + 2 current TWSE previews `TWTC9U`/`TWTB7U`) plus conditional
per-event detail/archive fetches when matching TWSE capital events occur in the
window. Measured across all 746 seven-day windows sliced from the recorded
2024-11-11..2026-12-02 fixtures (`services/source_ingestion/tests/fixtures/tw_corporate_action/`),
one run makes 11–31 requests (median 13, p95 22; 182/746 days at the 11-request
base) and receives 7,141–110,904 B of responses (median 16,835 B, p95 80,617 B;
the full two-year 11 base fixtures total 1,140,102 B), bounded by the existing
1,024 requests/run and 64 MiB (67,108,864 B) responses/run caps. Daily growth
at 1 run/day is 1 collector bundle/day (pruned at 90 days by existing
`pantheon-collector-prune.timer`, <=90 daily runs retained), plus unchanged
hosted targets (~33 KiB/day SQLite, ~0.94 MiB/day hosted JSONL before write-time
pruning). The runner supplies the venue gate; policy enforces one connection and
>=5 seconds between requests, a fixed allowlist and 1024 requests/run. Runs
refuse above 64 MiB of responses or 12,000 event rows. There is no proxy,
stealth, login or refusal retry. Every response, including an empty table, has a
hashed `collector_bundle.v1` observation in companion dataset
`tw_corporate_action_capture`.

TWSE's exact `stat: 很抱歉，沒有符合條件的資料!` answer with only that
field is an explicit empty report, including `TWTAUU` capital reductions,
the other three reference reports, current previews and par-value announcement
search. It still emits a capture with the response SHA-256. If the answer
contains a table, normal shape/column/count validation still applies and rows
contradicting no-data fail closed. Other non-OK statuses remain failures; TPEx
handling is unchanged. An entirely empty daily window makes the same 11 base
requests, emits 11 captures and zero action rows, and completes.

After the market-data owner obtains operator approval and installs/enables the
source, the bounded one-time two-year backfill entry point (unaffected by the
daily timer) is:

```bash
python -m collector_stack.backfill --root <collector-root> --policy <installed-policy> --salt-file <existing-hmac-file> --start-date 2024-11-11 --end-date YYYY-MM-DD
```

The installed policy must enable the source. The range must stay within
2024-11-11..the run date and at most 800 calendar days (the fixed start is already
slightly more than two years before December 2026). The command runs the
requested range as consecutive windows of at most 92 calendar days (configurable
via `--window-days` 1..92, default 92; one `capital-history-<start>-<end>` run
id and bundle per window) so per-window `TWT49U` dividend tables stay well under
the 30 s HTTP read timeout. First refusal, parse failure or exhausted bound
stops immediately at that incomplete window and prints `stopped_window`
(`start_date`, `end_date`, `run_id`) and `stopped_reason` in JSON output so the
operator can resume from `--start-date <stopped_window.start_date>`; partial or
paused runs are never reported as complete. No new resume ledger or writer is
created.

If any existing bundle has the window's `capital-history-<start>-<end>` id
(on the same or an earlier run date), a resumed attempt uses
`capital-history-<start>-<end>-resume-<unique-id>` and writes its own bundle.
The earlier partial bundle is retained byte-for-byte; no automatic retry,
request, ledger or new writer is added. These bundles use the existing
`Official Taiwan corporate-action collector bundles` storage-manifest entry
and its 90-day pruning; the daily 1,024-request / 64 MiB caps and hosted
128 MiB raw cache cleanup remain unchanged. Each explicitly authorized resumed
window adds one bounded bundle, independent of the one-bundle/day daily cadence.

Incident 2026-12-03: window 6 (`2026-02-14..2026-05-16`) stopped on the
stat-only empty `TWTAUU` response after windows 1–5 completed. This repair is
source-only; workers do not access the collector host or hosted. Market-data
owner `cb4f6795` must ask the operator before reinstalling this fix, then resume
with `--start-date 2026-02-14`; the daily timer remains disabled until the
history completes. Recorded provenance and local acceptance are in
`docs/deployment/evidence/SOURCE-TW-CORPORATE-ACTION-TWSE-EMPTY-REPORT-20261203/evidence.json`.

Full two-year windowed history runtime budget (`2024-11-11..2026-12-03`, 9
consecutive windows of `<=92` days; offline measurement from recorded official
reports, all 12 official ETF notices in `services/source_ingestion/tests/fixtures/tw_corporate_action/`,
and 39 live `ETFortune/announcementList` page sizes sampled 2026-12-03, mean
31,455 B):

- **Total requests by report (689 requests total)**:
  - 9 date-filtered official reports × 9 windows = 81 requests (`TWSE:TWTCAU` 9 / 7,331 B,
    `TWSE:TWTB8U` 9 / 5,340 B, `TWSE:TWTAUU` 9 / 16,768 B, `TWSE:TWT49U` 9 / 621,961 B
    with peak window 171,540 B vs 564,041 B single two-year query, `TPEx:etfSplitRslt` 9 / 2,862 B,
    `TPEx:etfRvsRslt` 9 / 3,312 B, `TPEx:pvChgRslt` 9 / 6,111 B, `TPEx:revivt` 9 / 24,518 B,
    `TPEx:exDailyQ` 9 / 595,874 B)
  - 2 current TWSE previews × 9 windows = 18 requests (`TWTC9U` 9 / 1,665 B, `TWTB7U` 9 / 1,980 B)
  - TWSE ETF archive list pages walked per window (`ETFortune/announcementList`,
    newest-to-oldest, stopping once all window ETFs resolve): **259 requests** / 8,146,845 B
    (windows 1–9: 56, 54, 41, 33, 31, 24, 15, 0, 5 pages)
  - TWSE ETF split/reverse-split notices (`ETFortune/announcement`): **12 requests** / 316,844 B
    (all 12 TWTCAU events: 6 reverse splits + 6 splits including blank-type `00631L`)
  - TWSE par-value official letters (`announcement` + `announcement_detail`): **14 requests** / 14,986 B (7 search + 7 detail)
  - TWSE capital-reduction details (`TWTAVUDetail`): **39 requests** / 19,968 B
  - TWSE stock-dividend details (`TWT49UDetail`): **266 requests** / 135,664 B
- **Totals, peak per window, and wall time**: **689 requests**, **9,922,029 B (~9.46 MiB)**
  total responses, **>= 3,445 s (~57.4 min)** lower-bound wall time at `min_interval_seconds = 5.0`
  (plus HTTP RTT). Peak single window is **113 requests** (window 4 `2025-08-14..2025-11-13`,
  well under the `1,024`-request cap) and **1,868,548 B (~1.78 MiB)** responses (window 1
  `2024-11-11..2025-02-10`, well under the `64 MiB` per-run response cap).
- **Unchanged caps, cleanup, and daily 7-day budget**: Existing per-run caps
  (`1,024` requests, `64 MiB` responses, `12,000` rows, `400` ETF archive pages,
  `max_connections=1`, `>=5 s` spacing), existing 90-day collector bundle pruner,
  and hosted `128 MiB` raw bundle cache / JSONL run-file cleanup remain unchanged.
  The daily 7-day run budget from `COLLECTOR-TW-CORPORATE-ACTIONS-DAILY-TIMER-20261203`
  is unchanged (1 run/day at 10:45 UTC / 18:45 Asia/Taipei; 11–31 requests/run,
  median 13, p95 22; 7,141–110,904 B/run, median 16,835 B, p95 80,617 B; 1 bundle/day
  retained <=90 days; hosted SQLite ~33 KiB/day and hosted JSONL ~0.94 MiB/day
  before write-time pruning; 0 new writers).

- **Preferred-share stock-dividend detail** (`SOURCE-TW-CORPORATE-ACTION-PREFERRED-SHARE-DETAIL-20261203`):
  `TWT49UDetail` for preferred shares (e.g. `1312A`, `8112A`) publishes
  `F. 按特別股股東持股比例每千股無償配股`, `G. 按特別股股東持股比例每千股有償認股` and `每股認購金額`
  instead of the common `A.` and `按股東持股比例每千股認購` labels. Both layouts are read by label
  (`parse_twse_stock_dividend_detail`); a non-zero G (or common subscription) makes a `rights_issue` row, and
  a layout with neither label set fails closed naming the symbol, effective date and missing label. No new
  request kinds, detail requests per window unchanged, per-run caps / 128 MiB cache cleanup unchanged, daily
  7-day run budget unchanged (1 run/day, 11-31 requests, 1 bundle/day).

Consumer contract for dataset owner `2dc972b7`
(`GOVERNED-PRICES-SPLIT-ADJUSTED-DATASET-AND-POOL-MARKET-20261202`), paper owner
`77b586b6` (`PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202`), and
non-traded-replay owner `5724fc3b` (`SCREEN-BACKTEST-NON-TRADED-NO-FILL-20261202`):
`services.source_ingestion.corporate_action_reader.read_corporate_actions(root,
symbols, start_session, end_session, *, as_of=None)` returns
`{schema_version: "tw_corporate_action_read.v1", actions, halt_windows, coverage}`.
Each `actions` row carries `action_id`, `venue`, `symbol`, `action_type`,
`effective_date`, `halt_start`, `halt_end_inclusive`, `resume_date`,
`previous_close`, `reference_price`, `ratio_as_published`, `price_factor`,
`quantity_factor` (explicit float when officially published; `null` with
`adjustment_eligible: false` whenever an official ratio is absent so paper
consumers fail closed rather than guess), `old_par_value`, `new_par_value`,
`official_notice_id`, `official_notice_no`, `official_notice_date`,
`cash_dividend`, `capital_return`, `adjustment_eligible`, `revision_id`,
`supersedes_revision`, `available_time`, `response_sha256`, `bundle_run_id`,
and `provenance`. `halt_windows` returns half-open `[halt_start, resume_date)`
entries (`action_id`, `symbol`, `venue`, `halt_start`, `resume_date`). Bare
codes query both venues; canonical codes accept `.TWSE` or `.TPEx`. Cost is
<=4 indexed range probes per bare code (<=2 per qualified code), plus one
indexed revision lookup per matched action. No HTTP or filesystem/store scan.
Limits: 10,000 symbols and 800 calendar days. A missing index raises
`CorporateActionUnavailable`; absence does not prove complete coverage. `as_of`
selects the latest correction already observed at that time; a backfill is
never made available retroactively.

Identity is `(venue,symbol,action_type,effective_date)`. Published prices stay
published prices; share factors require an explicit published ratio/share count.
Never invert a rounded price factor to invent quantities. Cash-only events have
unit factors and are ineligible. Combined stock/cash events neutralize the cash
leg; rights subscriptions and missing details remain ineligible. Corrections
retain their history, and an older replay cannot replace a newer correction.

After installation/backfill and the first serving Root, the market-data owner
runs the read-only known-instance probe:

```bash
python -m services.source_ingestion.corporate_action_reader --root <market-data-store>
```

It checks 0050 (47.16; quantity 4; 2025-06-11..17 halt), 00631L (20.14;
quantity 22; 2026-03-25..30 halt), 6669 (stock dividend; 2614.99; quantity 2.9828)
and no capital adjustment on the ordinary 2317/3665 halt dates. Three trading
days of daily intake without dead letters still need separate hosted evidence.
Local fixtures satisfy neither hosted gate.

Storage is registered in `docs/operations/storage-manifest.json`. Offline base
reference measurement: 5621 rows, median 719 B/row (max 779 B), SQLite 6561792 B
including indexes; raw+normalized JSONL run files 42237946 B across 900 files
(450 raw 21366297 B + 450 normalized 20871649 B; 7514.31 B/row), and a 500-event
collector pull measures 4088422 B across 280 run files plus 2678331 B raw bundle
cache. This excludes per-security detail/provenance expansion and is not a hosted
measurement. Budget 6000 new events/year and 12000/two-year recovery, plus
corrections. The index refuses above 100000 revisions, 16 KiB/row or 128 MiB; its
rollback journal can transiently add another 128 MiB and is removed on transaction
completion. History is never silently evicted: capacity requires an owner-approved
archive/rebuild. Collector bundles reuse the existing 90-day pruner (<=90 daily
runs plus approved recovery at the intended cadence, <=64 MiB raw responses/run).
Hosted JSONL run files (`tw_corporate_action`, `tw_corporate_action_capture`) are
capped at 128 MiB / 4096 files / 90 days with write-time oldest-first pruning in
`MarketDataStorageWriter` (never touching `actions.sqlite3`, other datasets, or
pending unpublished committed run files); hosted raw bundle caches are capped at
128 MiB / 120 bundles / 90 days in `CollectorBundleAdapter`. Consumer index
publication runs only after the authoritative committed source receipt, delivery
ack, watermark, and observed-state write succeed in
`services/source_ingestion/pipeline.py`, with idempotent durable crash recovery
of pending committed receipts on restart and subsequent verified runs (including
`no_new_data`).
Keep this source disabled until explicit operator approval for collector
installation/backfill and three-trading-day hosted proof are completed under
market-data owner `cb4f6795`.
